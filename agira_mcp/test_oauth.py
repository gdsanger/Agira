"""OAuth on the MCP server (agira_mcp/oauth.py) next to the personal token.

Plain unittest (no Django needed): the FastMCP app is replaced by a probe that
records what reached it, so only the credential handling is under test.
"""
import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from agira_mcp import oauth, server

ENV = {
    "AGIRA_OAUTH_ISSUER": "https://agira.example.de/",
    "AGIRA_MCP_PUBLIC_URL": "https://agiramcp.example.de",
    "AGIRA_BASE_URL": "http://agira.internal",
    "AGIRA_API_SECRET": "s3cret",
}


class Probe:
    """Stands in for the FastMCP app and records path and credentials."""

    def __init__(self):
        self.calls = []

    async def __call__(self, scope, receive, send):
        self.calls.append({
            "path": scope["path"],
            "user_token": server._current_user_token.get(),
            "oauth_token": server._current_oauth_token.get(),
            "client_oauth": server._client().oauth_token,
            "client_resource": server._client().oauth_resource,
        })
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def call(app, path, headers=None, query=b"", method="POST"):
    scope = {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(),
        "query_string": query,
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = messages[0]
    body = b"".join(m.get("body", b"") for m in messages[1:])
    return start["status"], dict(start.get("headers", [])), body


class HttpAppTests(unittest.TestCase):
    def setUp(self):
        self.probe = Probe()
        patcher = patch.object(server.mcp, "streamable_http_app", return_value=self.probe)
        patcher.start()
        self.addCleanup(patcher.stop)
        oauth.clear_cache()

    def app(self, **env):
        values = {**ENV, **env}
        patcher = patch.dict(os.environ, values, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in [k for k, v in values.items() if v is None]:
            os.environ.pop(key, None)
        return server._build_http_app()

    # -- unchanged behaviour ------------------------------------------------
    def test_personal_token_in_query_still_works(self):
        status, _, _ = call(self.app(), "/mcp/", query=b"token=abc")
        self.assertEqual(status, 200)
        self.assertEqual(self.probe.calls[0]["user_token"], "abc")
        self.assertIsNone(self.probe.calls[0]["oauth_token"])

    def test_personal_token_header_still_works(self):
        call(self.app(), "/mcp", headers={"x-agira-user-token": "abc"})
        self.assertEqual(self.probe.calls[0]["user_token"], "abc")

    def test_tokenless_mcp_stays_anonymous_by_default(self):
        status, _, _ = call(self.app(), "/mcp")
        self.assertEqual(status, 200)
        self.assertIsNone(self.probe.calls[0]["user_token"])

    def test_without_issuer_nothing_changes(self):
        app = self.app(AGIRA_OAUTH_ISSUER="")
        status, _, _ = call(app, "/mcp", headers={"authorization": "Bearer x"})
        self.assertEqual(status, 200)  # bearer ignored, anonymous as before
        self.assertIsNone(self.probe.calls[0]["oauth_token"])
        status, _, _ = call(app, "/.well-known/oauth-protected-resource/oauth/mcp", method="GET")
        self.assertEqual(status, 200)  # passed through to the MCP app

    # -- OAuth ---------------------------------------------------------------
    def test_oauth_path_without_credentials_challenges(self):
        status, headers, _ = call(self.app(), "/oauth/mcp")
        self.assertEqual(status, 401)
        self.assertEqual(
            headers[b"www-authenticate"].decode(),
            'Bearer resource_metadata="https://agiramcp.example.de'
            '/.well-known/oauth-protected-resource/oauth/mcp"',
        )
        self.assertEqual(self.probe.calls, [])

    def test_anonymous_deny_challenges_on_mcp_too(self):
        status, headers, _ = call(self.app(AGIRA_MCP_ANONYMOUS="deny"), "/mcp")
        self.assertEqual(status, 401)
        self.assertIn(b"/.well-known/oauth-protected-resource/mcp", headers[b"www-authenticate"])
        # ... but the personal token keeps working.
        status, _, _ = call(self.app(AGIRA_MCP_ANONYMOUS="deny"), "/mcp", query=b"token=abc")
        self.assertEqual(status, 200)

    def test_valid_bearer_is_forwarded_and_path_rewritten(self):
        with patch.object(oauth, "token_is_valid", AsyncMock(return_value=True)):
            status, _, _ = call(self.app(), "/oauth/mcp", headers={"authorization": "Bearer tok"})
        self.assertEqual(status, 200)
        self.assertEqual(self.probe.calls[0]["path"], "/mcp")
        self.assertEqual(self.probe.calls[0]["oauth_token"], "tok")
        self.assertEqual(self.probe.calls[0]["client_oauth"], "tok")
        self.assertEqual(self.probe.calls[0]["client_resource"], "https://agiramcp.example.de/oauth/mcp")
        self.assertIsNone(self.probe.calls[0]["user_token"])

    def test_valid_bearer_also_works_on_mcp(self):
        with patch.object(oauth, "token_is_valid", AsyncMock(return_value=True)):
            status, _, _ = call(self.app(), "/mcp", headers={"authorization": "Bearer tok"})
        self.assertEqual(status, 200)
        self.assertEqual(self.probe.calls[0]["oauth_token"], "tok")

    def test_invalid_bearer_gets_invalid_token(self):
        with patch.object(oauth, "token_is_valid", AsyncMock(return_value=False)):
            status, headers, _ = call(
                self.app(), "/oauth/mcp", headers={"authorization": "Bearer bad"}, query=b"token=abc"
            )
        self.assertEqual(status, 401)
        self.assertIn(b'error="invalid_token"', headers[b"www-authenticate"])
        self.assertEqual(self.probe.calls, [])

    def test_protected_resource_metadata(self):
        app = self.app()
        for path, resource in (
            ("/.well-known/oauth-protected-resource/oauth/mcp", "https://agiramcp.example.de/oauth/mcp"),
            ("/.well-known/oauth-protected-resource/mcp", "https://agiramcp.example.de/mcp"),
            ("/.well-known/oauth-protected-resource", "https://agiramcp.example.de/oauth/mcp"),
        ):
            status, _, body = call(app, path, method="GET")
            self.assertEqual(status, 200, path)
            self.assertEqual(json.loads(body), {
                "resource": resource,
                "authorization_servers": ["https://agira.example.de"],
                "scopes_supported": ["mcp"],
                "bearer_methods_supported": ["header"],
            })
        status, _, _ = call(app, "/.well-known/oauth-protected-resource/other", method="GET")
        self.assertEqual(status, 404)


class TokenCheckTests(unittest.TestCase):
    def setUp(self):
        oauth.clear_cache()
        patcher = patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.requests = []

    def run_check(self, answer, token="tok"):
        def handler(request):
            self.requests.append(request)
            return answer

        real = httpx.AsyncClient
        with patch.object(oauth.httpx, "AsyncClient",
                          lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
            return asyncio.run(oauth.token_is_valid(token, "https://agiramcp.example.de/oauth/mcp"))

    def test_asks_agira_with_secret_and_token(self):
        ok = self.run_check(httpx.Response(200, json={"active": True, "expires_in": 3600}))
        self.assertTrue(ok)
        request = self.requests[0]
        self.assertEqual(str(request.url), "http://agira.internal/api/customgpt/oauth/token-info")
        self.assertEqual(request.headers["x-api-secret"], "s3cret")
        self.assertEqual(request.headers["x-agira-oauth-token"], "tok")
        self.assertEqual(request.headers["x-agira-oauth-resource"], "https://agiramcp.example.de/oauth/mcp")

    def test_positive_answer_is_cached(self):
        answer = httpx.Response(200, json={"active": True, "expires_in": 3600})
        self.assertTrue(self.run_check(answer))
        self.assertTrue(self.run_check(answer))
        self.assertEqual(len(self.requests), 1)

    def test_inactive_and_errors_are_not_cached(self):
        self.assertFalse(self.run_check(httpx.Response(200, json={"active": False})))
        self.assertFalse(self.run_check(httpx.Response(500)))
        self.assertEqual(len(self.requests), 2)

    def test_token_near_expiry_is_not_cached(self):
        answer = httpx.Response(200, json={"active": True, "expires_in": 0})
        self.assertTrue(self.run_check(answer))
        self.assertTrue(self.run_check(answer))
        self.assertEqual(len(self.requests), 2)


class ClientHeaderTests(unittest.TestCase):
    def test_oauth_token_is_sent_next_to_secret(self):
        from agira_mcp.client import AgiraClient

        headers = AgiraClient("http://a", "s", oauth_token="tok", oauth_resource="https://m/x")._headers("legacy")
        self.assertEqual(headers["x-agira-oauth-resource"], "https://m/x")
        self.assertEqual(headers["x-api-secret"], "s")
        self.assertEqual(headers["x-agira-oauth-token"], "tok")
        self.assertEqual(headers["x-agira-user-token"], "legacy")
        self.assertNotIn("x-agira-oauth-token", AgiraClient("http://a", "s")._headers(None))


if __name__ == "__main__":
    unittest.main()
