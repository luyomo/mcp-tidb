#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Keycloak OAuth 2.0 Device Authorization Grant (RFC 8628) helper.

Obtains a Keycloak access token for the yomo MCP SSE server without a browser on
this machine: you approve the short user code on any other device (phone/laptop),
which is what makes it work from a remote/headless host where a localhost
redirect (PKCE authorization-code flow) cannot be reached.

PKCE is sent on the device request because this realm's client enforces it.

Examples:
    # First login (or re-login): prints the approval URL + code, then the token.
    uv run scripts/device_code_login.py --client-id tidb-mcp-trae

    # Cache the tokens so they can be refreshed later without a browser.
    uv run scripts/device_code_login.py --output ~/.yomo-mcp/tokens.json

    # New access token from a cached refresh token (no browser).
    uv run scripts/device_code_login.py --refresh ~/.yomo-mcp/tokens.json

    # Pipe the access token straight into an env var:
    TOKEN=$(uv run scripts/device_code_login.py --client-id tidb-mcp-trae)

Only the Python standard library is used, so it runs anywhere the MCP client runs.
The access token is printed on stdout; all human-facing messages go to stderr so
the token can be captured with a simple shell substitution.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ISSUER = "https://auth.tidbkit.com/realms/mcp"
DEFAULT_CLIENT_ID = "tidb-mcp-trae"
DEFAULT_SCOPE = "openid tidb-mcp:read"

#: Some deployments (e.g. behind Cloudflare's WAF) reject the default
#: Python-urllib agent with HTTP 403.
_USER_AGENT = "yomo-mcp-device-login/1.0"


def _post_form(url: str, data: dict[str, str], timeout: float = 30.0) -> dict:
    """POST an application/x-www-form-urlencoded request and return JSON.

    Keycloak reports OAuth errors (authorization_pending, slow_down, ...) as a
    JSON body with an HTTP 4xx status, so error bodies are returned too.
    """
    body = urllib.parse.urlencode(data).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            raise


def _get_json(url: str, timeout: float = 30.0) -> dict:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _discover_endpoints(issuer: str) -> tuple[str, str]:
    """Return (device_authorization_endpoint, token_endpoint) from OIDC discovery."""
    issuer = issuer.rstrip("/")
    document = _get_json(f"{issuer}/.well-known/openid-configuration")
    device = document.get("device_authorization_endpoint") or (
        f"{issuer}/protocol/openid-connect/auth/device"
    )
    token = document.get("token_endpoint") or (
        f"{issuer}/protocol/openid-connect/token"
    )
    return device, token


def _pkce_pair() -> tuple[str, str]:
    """Create a PKCE (code_verifier, code_challenge) pair using S256."""
    verifier = secrets.token_urlsafe(48)  # 64 chars, within RFC 7636's 43..128
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _request_device_code(
    device_endpoint: str,
    client_id: str,
    scope: str,
    client_secret: str | None,
) -> tuple[dict, str]:
    verifier, challenge = _pkce_pair()
    data = {
        "client_id": client_id,
        "scope": scope,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if client_secret:
        data["client_secret"] = client_secret
    response = _post_form(device_endpoint, data)
    if "device_code" not in response:
        raise SystemExit(f"Device authorization failed: {json.dumps(response)}")
    return response, verifier


def _poll_token(
    token_endpoint: str,
    client_id: str,
    device_code: str,
    verifier: str,
    interval: float,
    expires_in: float,
    client_secret: str | None,
) -> dict:
    deadline = time.monotonic() + expires_in
    while time.monotonic() < deadline:
        time.sleep(interval)
        data = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        if client_secret:
            data["client_secret"] = client_secret
        response = _post_form(token_endpoint, data)
        error = response.get("error")
        if not error:
            return response
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        raise SystemExit(
            f"Token request failed: {error}: {response.get('error_description')}"
        )
    raise SystemExit("Device code expired before approval. Re-run to get a new code.")


def _refresh(
    token_endpoint: str,
    client_id: str,
    refresh_token: str,
    client_secret: str | None,
) -> dict:
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        data["client_secret"] = client_secret
    response = _post_form(token_endpoint, data)
    if response.get("error"):
        raise SystemExit(
            f"Refresh failed: {response['error']}: {response.get('error_description')}"
        )
    return response


def _save(path: str, tokens: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(tokens, fh, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Keycloak device-code login helper")
    parser.add_argument(
        "--issuer", default=DEFAULT_ISSUER, help="Keycloak realm issuer URL"
    )
    parser.add_argument(
        "--client-id", default=DEFAULT_CLIENT_ID, help="public client id"
    )
    parser.add_argument("--scope", default=DEFAULT_SCOPE, help="space-separated scopes")
    parser.add_argument(
        "--client-secret", default=None, help="only for confidential clients"
    )
    parser.add_argument(
        "--output", default=None, help="write tokens JSON here (chmod 600)"
    )
    parser.add_argument(
        "--refresh",
        metavar="TOKENS_JSON",
        default=None,
        help="refresh using a cached tokens file instead of a new device login",
    )
    args = parser.parse_args()

    device_endpoint, token_endpoint = _discover_endpoints(args.issuer)

    if args.refresh:
        with open(args.refresh, encoding="utf-8") as fh:
            cached = json.load(fh)
        tokens = _refresh(
            token_endpoint, args.client_id, cached["refresh_token"], args.client_secret
        )
        # Keycloak may omit a new refresh_token; keep the old one then.
        tokens.setdefault("refresh_token", cached["refresh_token"])
    else:
        response, verifier = _request_device_code(
            device_endpoint, args.client_id, args.scope, args.client_secret
        )
        url = response.get("verification_uri_complete") or response["verification_uri"]
        print("To approve this login, open this URL on any device:", file=sys.stderr)
        print(f"  {url}", file=sys.stderr)
        print(f"  user code: {response['user_code']}", file=sys.stderr)
        print(f"  (expires in {response.get('expires_in')}s)", file=sys.stderr)
        tokens = _poll_token(
            token_endpoint,
            args.client_id,
            response["device_code"],
            verifier,
            float(response.get("interval", 5)),
            float(response.get("expires_in", 600)),
            args.client_secret,
        )

    if args.output:
        _save(args.output, tokens)
        print(f"tokens saved to {args.output}", file=sys.stderr)

    # Access token on stdout so it can be piped into an env var / config.
    print(tokens["access_token"])


if __name__ == "__main__":
    main()
