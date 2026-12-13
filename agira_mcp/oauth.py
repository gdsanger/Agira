"""
OAuth 2.1 resource-server side of the Agira MCP server.

Agira itself is the Authorization Server (``core/mcp_oauth.py``). This module
lets the MCP server accept ``Authorization: Bearer <access token>`` *in
addition to* the personal token (``?token=`` / ``x-agira-user-token``):

* ``/.well-known/oauth-protected-resource[/<path>]`` (RFC 9728) names Agira as
  the authorization server, so a client can start the OAuth flow by itself.
* A bearer token is checked against Agira (``/api/customgpt/oauth/token-info``,
  shared x-api-secret); an invalid one gets 401 with a ``WWW-Authenticate``
  challenge so the client refreshes or logs in again. Valid answers are cached
  briefly (never longer than the token lives).
* The token is forwarded to Agira as ``x-agira-oauth-token`` together with the
  public URL it was presented to (``x-agira-oauth-resource``): Claude and Jeeves
  bind their tokens to that URL (RFC 8707), and Agira checks the audience.
  Agira resolves the acting user from it, like it does for the personal token.

Nothing changes for existing connections: OAuth is off unless
``AGIRA_OAUTH_ISSUER`` is set, and even then the personal token and (by default)
tokenless connections on ``/mcp`` work as before. Clients that should use OAuth
connect to ``/oauth/mcp``: without credentials that path answers 401 with the
challenge, which is what makes Claude/Jeeves start the login. Setting
``AGIRA_MCP_ANONYMOUS=deny`` makes ``/mcp`` behave the same way (enforcement).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time

import httpx

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
OAUTH_MCP_PATH = "/oauth/mcp"
PRM_PREFIX = "/.well-known/oauth-protected-resource"
SCOPE = "mcp"
# Upper bound for caching a positive token check (seconds).
CACHE_SECONDS = 60


def issuer() -> str:
    """Public URL of the Agira instance acting as Authorization Server, or ''."""
    return os.environ.get("AGIRA_OAUTH_ISSUER", "").strip().rstrip("/")


def oauth_enabled() -> bool:
    return bool(issuer())


def anonymous_allowed() -> bool:
    """Tokenless connections on /mcp stay anonymous unless AGIRA_MCP_ANONYMOUS=deny."""
    return os.environ.get("AGIRA_MCP_ANONYMOUS", "allow").strip().lower() != "deny"


def public_base_url() -> str:
    """Public base URL of this MCP server (for the resource identifier)."""
    explicit = os.environ.get("AGIRA_MCP_PUBLIC_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    hosts = [h.strip() for h in os.environ.get("AGIRA_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return f"https://{hosts[0]}" if hosts else ""


def resource_url(path: str) -> str:
    return public_base_url() + path


def resource_metadata_url(path: str) -> str:
    return public_base_url() + PRM_PREFIX + path


def protected_resource_metadata(path: str) -> dict:
    return {
        "resource": resource_url(path),
        "authorization_servers": [issuer()],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }


def challenge(path: str, error: str | None = None) -> str:
    value = f'Bearer resource_metadata="{resource_metadata_url(path)}"'
    if error:
        value += f', error="{error}"'
    return value


def bearer_token(scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            header = value.decode("latin-1")
            if header.lower().startswith("bearer "):
                return header[len("bearer "):].strip() or None
    return None


# --------------------------------------------------------------------------
# Token check against Agira (cached)
# --------------------------------------------------------------------------
_cache: dict[str, float] = {}


def _cache_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def clear_cache() -> None:
    _cache.clear()


async def token_is_valid(token: str, resource: str) -> bool:
    """Ask Agira whether ``token`` is a valid MCP access token of an active user
    for ``resource`` (the public URL of the MCP endpoint it was presented to)."""
    key = _cache_key(resource + "\n" + token)
    now = time.monotonic()
    expires_at = _cache.get(key)
    if expires_at is not None:
        if expires_at > now:
            return True
        _cache.pop(key, None)

    base_url = os.environ.get("AGIRA_BASE_URL", "http://localhost:8000").rstrip("/")
    api_secret = os.environ.get("AGIRA_API_SECRET", "")
    url = f"{base_url}/api/customgpt/oauth/token-info"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                url, headers={
                    "x-api-secret": api_secret,
                    "x-agira-oauth-token": token,
                    "x-agira-oauth-resource": resource,
                },
            )
    except httpx.RequestError as exc:
        logger.error("OAuth token check: Agira not reachable at %s: %s", url, exc)
        return False
    if resp.status_code != 200:
        logger.error("OAuth token check: Agira answered %s", resp.status_code)
        return False
    try:
        data = resp.json()
    except ValueError:
        return False
    if not data.get("active"):
        return False
    try:
        lifetime = int(data.get("expires_in") or 0)
    except (TypeError, ValueError):
        lifetime = 0
    ttl = min(CACHE_SECONDS, lifetime)
    if ttl > 0:
        _cache[key] = now + ttl
    return True


# --------------------------------------------------------------------------
# ASGI helpers
# --------------------------------------------------------------------------
async def send_json(send, status: int, body: dict, extra_headers=None) -> None:
    headers = [
        (b"content-type", b"application/json"),
        (b"cache-control", b"no-store"),
    ]
    for name, value in extra_headers or []:
        headers.append((name, value))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": json.dumps(body).encode()})


async def send_unauthorized(send, path: str, message: str, error: str | None = None) -> None:
    await send_json(
        send, 401, {"error": message},
        [(b"www-authenticate", challenge(path, error).encode("latin-1"))],
    )
