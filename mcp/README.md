# chompass-mcp: a remote MCP server for chompass-meal

`chompass_mcp.py` puts the `chompass-meal` CLI behind a remote [MCP](https://modelcontextprotocol.io) server, so
any chat app that supports remote MCP servers can log meals into Chompass and read or fix your diary: Claude,
ChatGPT, Gemini CLI, Antigravity and others.

Each tool call runs `chompass-meal` as a subprocess, so the CLI's env file stays the only place that holds your
WebDAV and Gemini settings, and estimates, food memory, backups and the journal work as they do from a shell.

## Tools

| Tool | CLI command | What it's for |
| --- | --- | --- |
| `log_meal(description, date?, dry_run?)` | `log` | The main one: the user's words, nearly verbatim |
| `log_items(items, date?)` | `add-json` | Exact numbers the chatbot already has, e.g. from a label |
| `get_day(date="today")` | `day` | Entries and totals for a day |
| `update_entry(entry_id, changes, scale_to_grams?)` | `update` | Fix numbers, meal, time, portion |
| `delete_entries(entry_ids)` | `delete` | Tombstone entries (marked destructive) |
| `remember_food_fact(fact)` | `remember` | Save a lasting food fact |
| `get_food_memory()` | `memory` | Show saved facts |

There is no image upload. For a photo, the chatbot describes what it sees in the `log_meal` text, or uses
`log_items` for a nutrition label. The server's instructions tell it to do that, to log straight away, and to
reply briefly with kcal, protein and the day's total.

Each entry's note says which app logged it, e.g. `Logged via Claude (MCP)`. That uses the client's
`clientInfo` name. Clients on the 2026-07-28 MCP protocol send it with every request. Older clients send it
only once, in `initialize`, which this stateless server never links to later calls, so their entries say
`Logged via an AI chat (MCP)`.

## Install

The server must run as the user whose `chompass-meal` config it should use (`~/.config/chompass-meal/env`, or
`CHOMPASS_MEAL_ENV`). Set up and check the CLI first, as in the [main README](../README.md#install).

```bash
python3.12 -m venv /opt/chompass-mcp/venv
/opt/chompass-mcp/venv/bin/pip install -r mcp/requirements.txt
install -m 755 mcp/chompass_mcp.py /opt/chompass-mcp/chompass_mcp.py

# the shared access token: long, random, no '/' or spaces
umask 077 && openssl rand -hex 32 > /opt/chompass-mcp/token
```

Run it:

```bash
CHOMPASS_MCP_TOKEN_FILE=/opt/chompass-mcp/token \
CHOMPASS_MCP_ALLOWED_HOSTS=chompass.example.com \
/opt/chompass-mcp/venv/bin/python /opt/chompass-mcp/chompass_mcp.py
curl -s http://127.0.0.1:8811/healthz        # {"ok": true, ...}
```

Tests (from the repo root): `.venv/bin/python -m unittest discover tests`, with the requirements installed in
`.venv`. They use a fake `chompass-meal`, so they need no WebDAV or Gemini.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `CHOMPASS_MCP_TOKEN_FILE` | (required) | File holding the shared token. The server refuses to start without it. Read once at startup: restart after changing it. |
| `CHOMPASS_MCP_HOST` | `127.0.0.1` | Listen address. Keep it on loopback behind a reverse proxy. |
| `CHOMPASS_MCP_PORT` | `8811` | Listen port. |
| `CHOMPASS_MCP_ALLOWED_HOSTS` | (none) | Comma-separated public hostnames. The MCP SDK rejects any other `Host` header (DNS-rebinding protection); localhost is always allowed. |
| `CHOMPASS_MEAL_BIN` | `chompass-meal` | The CLI. Split like a shell command, so `python3 /opt/chompass-meal/chompass_meal.py` works. |
| `CHOMPASS_MCP_TOOL_TIMEOUT` | `120` | Seconds per CLI call. |

Everything else in the environment (e.g. `CHOMPASS_MEAL_ENV`, `CHOMPASS_TZ`) is passed to the CLI, except the
`CHOMPASS_MCP_*` variables. The server sets `CHOMPASS_NOTE` for each call; real environment variables win over
the CLI's env file, so a `CHOMPASS_NOTE` there doesn't override it.

## Endpoints and auth

- `POST /mcp` with `Authorization: Bearer <token>`.
- `POST /mcp/<token>`: the token as a path segment, for chat apps whose connector form only takes a URL.
- `GET /healthz`: 200, no auth.
- Anything else, or a wrong or missing token: `401 {"error": "unauthorized"}`.

Tokens are compared in constant time. The server logs one line per request with the path shown as
`/mcp/[redacted]`, and turns uvicorn's access log off. Treat a URL with the token in it like a password.

Transport is Streamable HTTP in stateless JSON mode: no sessions and no SSE streams, so any proxy works and
the server can restart at any time.

## systemd

```ini
# /etc/systemd/system/chompass-mcp.service
[Unit]
Description=chompass-meal MCP server
After=network-online.target
Wants=network-online.target

[Service]
User=chompass
Group=chompass
Environment=CHOMPASS_MCP_TOKEN_FILE=/opt/chompass-mcp/token
Environment=CHOMPASS_MCP_ALLOWED_HOSTS=chompass.example.com
Environment=CHOMPASS_MEAL_BIN=/usr/local/bin/chompass-meal
ExecStart=/opt/chompass-mcp/venv/bin/python /opt/chompass-mcp/chompass_mcp.py
Restart=on-failure
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
# the CLI writes its state (memory, journal, backups) here
ReadWritePaths=/home/chompass/.local/state/chompass-meal

[Install]
WantedBy=multi-user.target
```

`User` must own the `chompass-meal` env file and state directory.

## Reverse proxy (nginx)

```nginx
location /mcp {
    proxy_pass http://127.0.0.1:8811;
    proxy_set_header Host $host;                # must be in CHOMPASS_MCP_ALLOWED_HOSTS
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 180s;                    # a log takes ~20 s; the tool timeout is 120 s
    access_log off;                             # the default log format would record /mcp/<token>
}
location = /healthz { proxy_pass http://127.0.0.1:8811; }
```

## Connecting chat apps

Replace `chompass.example.com` and `<token>` with your own.

- **Claude** (web, desktop and mobile): Settings → Connectors → Add custom connector, URL
  `https://chompass.example.com/mcp/<token>`, no OAuth. Turn it on in the chat's tools menu.
- **Claude Code**:
  `claude mcp add --transport http chompass https://chompass.example.com/mcp --header "Authorization: Bearer <token>"`
- **ChatGPT**: with developer mode on, add a connector (app) with the MCP server URL
  `https://chompass.example.com/mcp/<token>` and no authentication.
- **Gemini CLI**: in `~/.gemini/settings.json`:
  ```json
  {"mcpServers": {"chompass": {"httpUrl": "https://chompass.example.com/mcp",
                               "headers": {"Authorization": "Bearer <token>"}}}}
  ```
- **Antigravity** and other editors: add a remote (HTTP) MCP server in their MCP settings or raw MCP config,
  with the URL `https://chompass.example.com/mcp/<token>`, or `/mcp` with an `Authorization: Bearer` header if
  the app supports headers.

Then try "I had two eggs on toast and a flat white for breakfast". Entries reach the phone on the Chompass app's
next sync.

## Privacy

Everything in the main README's privacy section applies. Also: whoever has the token can read and change your
food diary, and the chat app you connect sees what the tools return.
