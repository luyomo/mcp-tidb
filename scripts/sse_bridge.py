#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "httpx>=0.27",
#     "httpx-sse>=0.4",
# ]
# ///
"""stdio <-> SSE bridge for the yomo MCP server.

Lets a client that can only launch a local process (stdio transport) talk to the
remote, OAuth-protected SSE server.  The bridge:

  1. loads (and, if needed, refreshes) a Keycloak access token from a cached
     tokens file,
  2. opens the SSE stream to the server with a ``Bearer`` token,
  3. transparently forwards MCP JSON-RPC messages in both directions.

stdout carries *only* JSON-RPC (one message per line); every human-facing message
goes to stderr, so the client can treat the child process as a normal MCP server.

The access token is short-lived (minutes), so the bearer is re-derived for every
upstream POST; the SSE stream itself stays open across token rotations.  If the
cached refresh token can no longer be used, a fresh device-code login is started
and its approval URL is printed to stderr.

Usage (as an MCP stdio server):
    uv run scripts/sse_bridge.py

Standalone debug:
    uv run scripts/sse_bridge.py --tokens ~/.yomo-mcp/tokens.json

``uv`` provisions httpx/httpx-sse from the inline metadata above, so no virtualenv
or ``pip install`` is needed.  This file and its sibling ``device_code_login.py``
must sit in the same directory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
import urllib.parse

import httpx
from httpx_sse import aconnect_sse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import device_code_login as dcl  # noqa: E402  (same directory)

DEFAULT_URL = "https://mcp.tidbkit.com/sse"
DEFAULT_TOKENS = "~/.yomo-mcp/tokens.json"
#: Refresh the access token this many seconds before it actually expires.
DEFAULT_REFRESH_SKEW = 30.0
#: Where the pending device-login approval URL is written, so the approval
#: link is always one ``cat`` away regardless of how the client captures stderr.
DEFAULT_LOGIN_FILE = "~/.yomo-mcp/login-url.txt"

_log_lock = threading.Lock()


def _log(message: str) -> None:
    """Write a diagnostic line to stderr (never to stdout)."""
    with _log_lock:
        print(f"[sse-bridge] {message}", file=sys.stderr, flush=True)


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


def _write_stdout(data: str) -> None:
    """Forward one upstream JSON-RPC message to the client (stdout).

    The payload is re-serialised so a message can never span multiple lines.
    """
    try:
        message = json.loads(data)
    except ValueError:
        _log("dropping non-JSON message from upstream")
        return
    sys.stdout.write(json.dumps(message, separators=(",", ":"), ensure_ascii=False))
    sys.stdout.write("\n")
    sys.stdout.flush()


def _stdin_reader(
    queue: "asyncio.Queue[str | None]", loop: asyncio.AbstractEventLoop
) -> None:
    """Blocking stdin pump (runs in a thread): push lines, then a sentinel on EOF."""
    try:
        for line in sys.stdin:
            line = line.strip()
            if line:
                loop.call_soon_threadsafe(queue.put_nowait, line)
    except Exception as exc:  # pragma: no cover - defensive
        _log(f"stdin reader stopped: {exc}")
    finally:
        loop.call_soon_threadsafe(queue.put_nowait, None)


async def _run(tokens: TokenManager, url: str, sse_read_timeout: float | None) -> None:
    loop = asyncio.get_running_loop()
    stdin_queue: asyncio.Queue[str | None] = asyncio.Queue()
    threading.Thread(
        target=_stdin_reader, args=(stdin_queue, loop), daemon=True
    ).start()

    connect_timeout = httpx.Timeout(
        connect=15.0, read=sse_read_timeout, write=30.0, pool=15.0
    )
    headers = {"Accept": "text/event-stream"}

    async with httpx.AsyncClient(timeout=connect_timeout) as client:
        for attempt in (1, 2):
            # On the retry, force a token refresh in case the server rejected a
            # still-unexpired (but revoked/rotated) token with a 401.
            token = await asyncio.to_thread(tokens.access_token, attempt == 2)
            stream_headers = dict(headers, Authorization=f"Bearer {token}")
            try:
                async with aconnect_sse(
                    client, "GET", url, headers=stream_headers
                ) as event_source:
                    event_source.response.raise_for_status()
                    _log(f"connected to {url}")
                    await _pump(client, url, event_source, stdin_queue, tokens)
                    return
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status == 401 and attempt == 1:
                    _log("upstream rejected the token; re-authenticating")
                    continue
                raise


async def _pump(
    client: "httpx.AsyncClient",
    url: str,
    event_source,
    stdin_queue: "asyncio.Queue[str | None]",
    tokens: TokenManager,
) -> None:
    endpoint: dict[str, str | None] = {"url": None}
    endpoint_ready = asyncio.Event()

    async def upstream_reader() -> None:
        async for event in event_source.aiter_sse():
            if event.event == "endpoint":
                endpoint["url"] = urllib.parse.urljoin(url, event.data)
                _log(f"message endpoint: {endpoint['url']}")
                endpoint_ready.set()
            elif event.event == "message":
                _write_stdout(event.data)

    async def downstream_writer() -> None:
        await endpoint_ready.wait()
        assert endpoint["url"]
        while True:
            line = await stdin_queue.get()
            if line is None:  # client closed stdin
                return
            token = await asyncio.to_thread(tokens.access_token)
            response = await client.post(
                endpoint["url"],
                content=line.encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            if response.status_code >= 400:
                _log(f"upstream POST failed: HTTP {response.status_code}")

    tasks = [
        asyncio.create_task(upstream_reader()),
        asyncio.create_task(downstream_writer()),
    ]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        exc = task.exception()
        if exc is not None:
            raise exc


def main() -> None:
    parser = argparse.ArgumentParser(description="stdio <-> SSE bridge (yomo MCP)")
    parser.add_argument("--url", default=DEFAULT_URL, help="MCP SSE endpoint URL")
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
    parser.add_argument(
        "--sse-timeout",
        type=float,
        default=0.0,
        help="idle read timeout for the SSE stream in seconds (0 = never time out)",
    )
    args = parser.parse_args()

    # The MCP stdio protocol is UTF-8, newline-delimited JSON.
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    tokens = TokenManager(
        tokens_path=args.tokens,
        issuer=args.issuer,
        client_id=args.client_id,
        client_secret=args.client_secret,
        refresh_skew=args.refresh_skew,
        login_file=args.login_file,
    )
    read_timeout = args.sse_timeout if args.sse_timeout > 0 else None

    try:
        asyncio.run(_run(tokens, args.url, read_timeout))
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # surface a readable reason on the client side
        _log(f"fatal: {exc.__class__.__name__}: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
