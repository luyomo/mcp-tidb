#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "mcp>=2.0.0,<3",
# ]
# ///
"""stdio <-> Streamable HTTP bridge for the yomo MCP server.

Lets a client that can only launch a local process (stdio transport) talk to the
remote, OAuth-protected Streamable HTTP MCP server. The bridge:

  1. loads (and, if needed, refreshes) a Keycloak access token from a cached
     tokens file,
  2. opens a Streamable HTTP session to the server, injecting a *fresh* ``Bearer``
     token on every HTTP request,
  3. transparently forwards MCP JSON-RPC messages in both directions.

stdout carries *only* JSON-RPC (one message per line); every human-facing message
goes to stderr, so the client can treat the child process as a normal MCP server.

Unlike the legacy SSE transport there is no long-lived server stream pinned to a
single token: the Streamable HTTP transport issues one HTTP request per JSON-RPC
message, so the short-lived access token is re-derived per request and rotations
(the ~5-minute access token) stay invisible to the session.

Usage (as an MCP stdio server):
    uv run scripts/http_bridge.py

Standalone debug:
    uv run scripts/http_bridge.py --tokens ~/.yomo-mcp/tokens.json

``uv`` provisions the MCP SDK from the inline metadata above, so no virtualenv or
``pip install`` is needed.  This file and its sibling ``device_code_login.py``
must sit in the same directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

import anyio
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import device_code_login as dcl  # noqa: E402  (same directory)

DEFAULT_URL = "https://mcp.tidbkit.com/mcp"
DEFAULT_TOKENS = "~/.yomo-mcp/tokens.json"
#: Refresh the access token this many seconds before it actually expires.
DEFAULT_REFRESH_SKEW = 30.0
#: Where the pending device-login approval URL is written, so the approval
#: link is always one ``cat`` away regardless of how the client captures stderr.
DEFAULT_LOGIN_FILE = "~/.yomo-mcp/login-url.txt"
#: The transport may hold a response stream open, so keep the read timeout long.
DEFAULT_READ_TIMEOUT = 300.0

_log_lock = threading.Lock()


def _log(message: str) -> None:
    """Write a diagnostic line to stderr (never to stdout)."""
    with _log_lock:
        print(f"[http-bridge] {message}", file=sys.stderr, flush=True)


class TokenManager:
    """Loads, refreshes and (re)issues Keycloak tokens for the bridge.

    Everything is blocking (urllib under the hood); callers run it in a worker
    thread so the asyncio event loop is never blocked.
    """

    def __init__(
        self,
        tokens_path: str,
        issuer: str,
        client_id: str,
        client_secret: str | None,
        refresh_skew: float,
        login_file: str,
    ) -> None:
        self.tokens_path = os.path.expanduser(tokens_path)
        self.login_file = os.path.expanduser(login_file)
        self.issuer = issuer
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_skew = refresh_skew
        self._device_endpoint: str | None = None
        self._token_endpoint: str | None = None
        self._lock = threading.Lock()

    # -- endpoints -----------------------------------------------------------
    def _endpoints(self) -> tuple[str, str]:
        if self._token_endpoint is None:
            device, token = dcl._discover_endpoints(self.issuer)
            self._device_endpoint, self._token_endpoint = device, token
        assert self._device_endpoint and self._token_endpoint
        return self._device_endpoint, self._token_endpoint

    # -- cached tokens -------------------------------------------------------
    def _load(self) -> dict | None:
        if not os.path.exists(self.tokens_path):
            return None
        try:
            with open(self.tokens_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError) as exc:
            _log(f"ignoring unreadable tokens file {self.tokens_path}: {exc}")
            return None

    def _is_valid(self, tokens: dict) -> bool:
        if not tokens.get("access_token"):
            return False
        expires_in = tokens.get("expires_in")
        if not isinstance(expires_in, (int, float)):
            return False
        # The file is rewritten on every save, so its mtime approximates the
        # issue time.  ``_expires_at`` (written by this bridge) wins if present.
        issued_at = tokens.get("_expires_at")
        if isinstance(issued_at, (int, float)):
            expires_at = issued_at
        else:
            try:
                issued = os.path.getmtime(self.tokens_path)
            except OSError:
                return False
            expires_at = issued + float(expires_in)
        return expires_at - self.refresh_skew > time.time()

    def _save(self, tokens: dict) -> None:
        tokens = dict(tokens)
        expires_in = tokens.get("expires_in")
        if isinstance(expires_in, (int, float)):
            tokens["_expires_at"] = time.time() + float(expires_in)
        dcl._save(self.tokens_path, tokens)

    # -- pending-approval file ----------------------------------------------
    def _write_login_file(self, url: str, user_code: str, expires_in) -> None:
        """Persist the pending approval URL so it is trivial to find."""
        try:
            directory = os.path.dirname(self.login_file)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.login_file, "w", encoding="utf-8") as fh:
                fh.write("yomo MCP login — approval required\n")
                fh.write(f"open this URL: {url}\n")
                fh.write(f"user code: {user_code}\n")
                fh.write(f"expires in: {expires_in}s\n")
                fh.write(
                    f"issued: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                )
            os.chmod(self.login_file, 0o600)
        except OSError as exc:
            _log(f"could not write login file {self.login_file}: {exc}")

    def _clear_login_file(self) -> None:
        try:
            os.remove(self.login_file)
        except OSError:
            pass

    # -- public --------------------------------------------------------------
    def access_token(self, force: bool = False) -> str:
        """Return a usable access token, refreshing/device-logging-in as needed.

        ``force`` skips the cached token even if it still looks valid, which is
        how a server-side ``401`` (revoked/rotated token) is recovered from.
        """
        with self._lock:
            cached = self._load()
            if not force and cached and self._is_valid(cached):
                return cached["access_token"]

            _, token_endpoint = self._endpoints()

            if cached and cached.get("refresh_token"):
                try:
                    refreshed = dcl._refresh(
                        token_endpoint,
                        self.client_id,
                        cached["refresh_token"],
                        self.client_secret,
                    )
                    refreshed.setdefault("refresh_token", cached["refresh_token"])
                    self._save(refreshed)
                    _log("refreshed access token")
                    return refreshed["access_token"]
                except SystemExit as exc:
                    _log(f"token refresh failed ({exc}); starting a new login")

            return self._device_login()

    def _device_login(self) -> str:
        device_endpoint, token_endpoint = self._endpoints()
        response, verifier = dcl._request_device_code(
            device_endpoint, self.client_id, dcl.DEFAULT_SCOPE, self.client_secret
        )
        url = response.get("verification_uri_complete") or response["verification_uri"]
        user_code = response["user_code"]
        expires_in = response.get("expires_in")
        self._write_login_file(url, user_code, expires_in)
        _log("Approve this login to continue:")
        _log(f"  open: {url}")
        _log(f"  user code: {user_code}")
        _log(f"  expires in {expires_in}s")
        _log(f"  (also saved to {self.login_file})")
        tokens = dcl._poll_token(
            token_endpoint,
            self.client_id,
            response["device_code"],
            verifier,
            float(response.get("interval", 5)),
            float(response.get("expires_in", 600)),
            self.client_secret,
        )
        self._save(tokens)
        self._clear_login_file()
        _log("login complete; tokens cached")
        return tokens["access_token"]


class BearerAuth(httpx2.Auth):
    """Attach a fresh Keycloak access token to every outbound HTTP request.

    The Streamable HTTP transport issues one HTTP request per JSON-RPC message,
    so deriving the bearer in the auth flow (rather than passing a static header
    captured at connect time) keeps the session alive across the short-lived
    access token's rotations.  A ``401`` triggers exactly one forced refresh and
    retry.
    """

    def __init__(self, tokens: TokenManager) -> None:
        self._tokens = tokens

    async def async_auth_flow(self, request: httpx2.Request):  # type: ignore[override]
        token = await anyio.to_thread.run_sync(self._tokens.access_token)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            _log("upstream rejected the token; refreshing and retrying")
            await response.aread()
            token = await anyio.to_thread.run_sync(self._tokens.access_token, True)
            request.headers["Authorization"] = f"Bearer {token}"
            yield request


async def _bridge(url: str, tokens: TokenManager) -> None:
    """Run the bidirectional pump between local stdio and the remote endpoint."""
    client = httpx2.AsyncClient(
        timeout=httpx2.Timeout(30.0, read=DEFAULT_READ_TIMEOUT),
        auth=BearerAuth(tokens),
    )
    async with client:
        async with streamable_http_client(url, http_client=client) as (
            remote_read,
            remote_write,
        ):
            _log(f"connected to {url}")
            async with stdio_server() as (local_read, local_write):

                async def pump_local() -> None:
                    # stdin (the client's JSON-RPC) -> upstream.  On EOF the
                    # client has closed us: shut the whole bridge down.
                    async for message in local_read:
                        if isinstance(message, Exception):
                            _log(f"client stream error: {message!r}")
                            continue
                        await remote_write.send(message)
                    _log("client closed stdin; shutting down")

                async def pump_remote() -> None:
                    # upstream (JSON-RPC responses/notifications) -> stdout.
                    async for message in remote_read:
                        if isinstance(message, Exception):
                            _log(f"server stream error: {message!r}")
                            continue
                        await local_write.send(message)

                async with anyio.create_task_group() as tg:
                    tg.start_soon(pump_local)
                    tg.start_soon(pump_remote)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="stdio <-> Streamable HTTP bridge (yomo MCP)"
    )
    parser.add_argument(
        "--url", default=DEFAULT_URL, help="MCP Streamable HTTP endpoint URL"
    )
    parser.add_argument("--tokens", default=DEFAULT_TOKENS, help="cached tokens JSON")
    parser.add_argument(
        "--login-file",
        default=DEFAULT_LOGIN_FILE,
        help="write the pending device-login approval URL here",
    )
    parser.add_argument(
        "--issuer", default=dcl.DEFAULT_ISSUER, help="Keycloak realm issuer"
    )
    parser.add_argument(
        "--client-id", default=dcl.DEFAULT_CLIENT_ID, help="public client id"
    )
    parser.add_argument(
        "--client-secret", default=None, help="only for confidential clients"
    )
    parser.add_argument(
        "--refresh-skew",
        type=float,
        default=DEFAULT_REFRESH_SKEW,
        help="refresh the token this many seconds before expiry",
    )
    args = parser.parse_args()

    tokens = TokenManager(
        tokens_path=args.tokens,
        issuer=args.issuer,
        client_id=args.client_id,
        client_secret=args.client_secret,
        refresh_skew=args.refresh_skew,
        login_file=args.login_file,
    )

    try:
        anyio.run(_bridge, args.url, tokens)
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # surface a readable reason on the client side
        _log(f"fatal: {exc.__class__.__name__}: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
