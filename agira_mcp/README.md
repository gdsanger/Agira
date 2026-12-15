# Agira MCP Server

Makes Agira **projects** and **items** available to Claude (Desktop, Web, Code)
as MCP tools — reading and creating/updating issues directly from a chat.

It is a thin wrapper around Agira's existing `/api/customgpt/*` REST API. No
business logic is duplicated; every tool calls one endpoint.

## How auth works (Option B)

```
Claude  --(per-user token)-->  MCP server  --(x-api-secret + x-agira-user-token)-->  Agira
```

- The **shared API secret** (`AGIRA_API_SECRET`) lives only in the MCP server.
  Claude never sees it.
- Each user connects with a **personal token** = their Agira `User.mcp_token`.
  Every user gets one automatically and copies their ready-made connector URL
  from **profile settings → "Claude MCP Integration"**, where they can also
  rotate it (the old token dies immediately).
- Agira maps the token to the user and records created items'
  **`responsible`** field. The user must have the Agira **"Agent"** role.
- **Soft phase:** requests without a valid personal token are not rejected —
  they act anonymously and are logged with a warning. A follow-up issue turns
  this into a hard 401.
- **OAuth 2.1 (optional, additional):** with `AGIRA_OAUTH_ISSUER` set, clients
  connect to `…/oauth/mcp` without a token, log in to Agira and approve
  (DCR + PKCE S256, Agira is the authorization server). The bearer token is
  checked against Agira and forwarded as `x-agira-oauth-token`. The personal
  token keeps working. Setup: [SETUP.md §7a](SETUP.md).

## Tools

| Tool | Endpoint | |
|------|----------|--|
| `list_projects` | `GET /projects` | read |
| `get_project` | `GET /projects/{id}` | read |
| `list_item_types` | `GET /item-types` (active types, `id` = `type_id` for `create_item`) | read |
| `list_open_items` | `GET /items` or `/projects/{id}/open-items` | read |
| `get_item` | `GET /items/{id}` | read |
| `get_item_context` | `GET /items/{id}/context` (RAG) | read |
| `list_items_overview` | `GET /items/overview?state=open\|closed&days=&limit=` (compact, for dashboards) | read |
| `list_agent_queue_active` | `GET /agent-queue/active` (Queued/Running) | read |
| `create_item` | `POST /projects/{id}/items` | write |
| `update_item` | `PATCH /items/{id}` | write |

> Creating **projects** and **deleting** anything is intentionally not exposed
> (mirrors the API). Add later if needed.

## Setup

```bash
cd agira_mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in AGIRA_BASE_URL + AGIRA_API_SECRET
```

### Local test (stdio, acts as one user)

```bash
export $(grep -v '^#' .env | xargs)
export AGIRA_USER_TOKEN=<an-agira-users-mcp_token>
python -m agira_mcp.server --transport stdio
```

In Claude Code, add to `.mcp.json`:

```json
{
  "mcpServers": {
    "agira": {
      "command": "python",
      "args": ["-m", "agira_mcp.server", "--transport", "stdio"],
      "env": {
        "AGIRA_BASE_URL": "http://localhost:8000",
        "AGIRA_API_SECRET": "dev-secret",
        "AGIRA_USER_TOKEN": "<your-mcp_token>"
      }
    }
  }
}
```

### Remote (HTTP, for Claude Desktop custom connector)

```bash
export $(grep -v '^#' .env | xargs)
python -m agira_mcp.server --transport http --host 0.0.0.0 --port 8765
```

Put it behind TLS (e.g. nginx) at `https://agira.example.com/mcp`, then in
**Claude Desktop → Settings → Connectors → Add custom connector**, each user
enters their personal URL:

```
https://agira.example.com/mcp?token=<their-mcp_token>
```

> ⚠️ With the shared-secret model the MCP endpoint itself is the trust boundary.
> Keep it behind VPN / IP-allowlist, and only hand out per-user `?token=` URLs.
> User attribution comes from that token; users rotate it in their profile,
> admins revoke access via the admin action *"Clear MCP token"*.
