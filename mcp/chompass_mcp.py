#!/usr/bin/env python3
"""chompass-mcp: a remote MCP server that wraps the chompass-meal CLI.

Any MCP client (Claude, ChatGPT, Gemini CLI, ...) can log meals into Chompass and read or fix the
food diary through it. Every tool runs `chompass-meal` as a subprocess, so the CLI and its env file
stay the single source of truth for WebDAV, Gemini and the food memory.

Transport: Streamable HTTP, stateless, JSON responses, so it runs behind a reverse proxy with no
sticky sessions. Auth: one shared token, either as `Authorization: Bearer <token>` on /mcp or as a
path segment /mcp/<token> (for chat apps that only take a URL). GET /healthz needs no auth.

Configuration (environment):
  CHOMPASS_MCP_TOKEN_FILE     file holding the shared token (required)
  CHOMPASS_MCP_HOST           listen address (default 127.0.0.1)
  CHOMPASS_MCP_PORT           listen port (default 8811)
  CHOMPASS_MCP_ALLOWED_HOSTS  comma-separated public hostnames for the Host/Origin check
  CHOMPASS_MEAL_BIN           the CLI to run (default chompass-meal; may be "python3 /path/chompass_meal.py")
  CHOMPASS_MCP_TOOL_TIMEOUT   seconds per CLI call (default 120)

Not affiliated with the Chompass project.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shlex
import sys
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

__version__ = "0.1.0"

log = logging.getLogger("chompass_mcp")

DATE_RE = re.compile(r"^(today|yesterday|\d{4}-\d{2}-\d{2})$")
ID_PREFIX_RE = re.compile(r"^[0-9a-fA-F-]{4,36}$")
FALLBACK_CLIENT = "an AI chat"
MAX_CONCURRENT_CLI = 4

# ---------------------------------------------------------------- CLI runner


def cli_command() -> list[str]:
    """CHOMPASS_MEAL_BIN split like a shell would (so "python3 /opt/chompass_meal.py" works)."""
    return shlex.split(os.environ.get("CHOMPASS_MEAL_BIN", "chompass-meal")) or ["chompass-meal"]


def client_name(ctx: Context | None) -> str:
    """The MCP client's clientInfo.name, cleaned up for a note; a generic name when unknown.

    Clients on the 2026-07-28 protocol send clientInfo with every request. Older clients send it
    only in `initialize`, which a stateless server never sees again, so they get the fallback."""
    name = None
    try:
        params = ctx.session.client_params if ctx is not None else None
        name = params.client_info.name if params is not None else None
    except Exception:
        name = None
    name = re.sub(r"[^\w .@()+-]", "", str(name or "")).strip()[:60]
    return name or FALLBACK_CLIENT


_cli_slots: asyncio.Semaphore | None = None


async def run_cli(args: list[str], ctx: Context | None = None) -> dict[str, Any]:
    """Run chompass-meal with an argv list (never a shell) and return its JSON output."""
    global _cli_slots
    if _cli_slots is None:
        _cli_slots = asyncio.Semaphore(MAX_CONCURRENT_CLI)
    timeout = float(os.environ.get("CHOMPASS_MCP_TOOL_TIMEOUT", "120"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHOMPASS_MCP_")}
    env["CHOMPASS_NOTE"] = f"Logged via {client_name(ctx)} (MCP)"
    argv = cli_command() + args
    started = time.monotonic()
    async with _cli_slots:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as ex:
            log.error("cannot start chompass-meal (%s): %s", argv[0], type(ex).__name__)
            raise ToolError("The chompass-meal command is not installed on the server") from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("chompass-meal %s timed out after %.0f s", args[0], timeout)
            raise ToolError(f"chompass-meal timed out after {timeout:.0f} s. Check get_day before retrying, "
                            "in case the change was saved anyway.") from None
    log.info("chompass-meal %s exit=%s %.1fs", args[0], proc.returncode, time.monotonic() - started)
    if proc.returncode != 0:
        raise ToolError(_error_text(err))
    try:
        return json.loads(out)
    except ValueError:
        raise ToolError("chompass-meal printed output that is not JSON") from None


def _error_text(stderr: bytes) -> str:
    """The CLI's {"error": ...} message, or the last line of stderr for an unexpected crash."""
    text = stderr.decode(errors="replace").strip()
    for line in reversed(text.splitlines()):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("error"):
            return str(obj["error"])
    last = text.splitlines()[-1] if text else "no error message"
    return f"chompass-meal failed: {last[:500]}"


def _date(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    value = value.strip().lower()
    if not DATE_RE.match(value):
        raise ToolError("date must be 'today', 'yesterday' or YYYY-MM-DD")
    return value


def _id_prefix(value: str) -> str:
    value = value.strip()
    if not ID_PREFIX_RE.match(value):
        raise ToolError(f"Not an entry id or id prefix (at least 4 hex characters): {value!r}")
    return value


# ---------------------------------------------------------------- schemas for log_items

NUTRIENT_HELP = (
    "Other optional nutrient fields, all per the whole portion: sugar_g, added_sugar_g, fiber_g, "
    "saturated_fat_g, monounsaturated_fat_g, polyunsaturated_fat_g, trans_fat_g, cholesterol_mg, "
    "sodium_mg, potassium_mg, calcium_mg, iron_mg, magnesium_mg, zinc_mg, vitamin_a_mcg, vitamin_c_mg, "
    "vitamin_d_mcg, vitamin_b12_mcg, vitamin_e_mg, vitamin_k_mcg, folate_mcg, omega3_g, caffeine_mg.")


class Constituent(BaseModel):
    """One ingredient of a mixed dish, with its own grams and nutrients."""

    model_config = ConfigDict(extra="allow", json_schema_extra={"description": NUTRIENT_HELP})
    name: str
    quantity_g: float | None = Field(None, ge=0)
    calories: float = Field(..., ge=0)
    protein_g: float | None = Field(None, ge=0)
    carbs_g: float | None = Field(None, ge=0)
    fat_g: float | None = Field(None, ge=0)
    emoji: str | None = None


class FoodItem(BaseModel):
    """One diary entry: a dish, drink or product, with totals for the portion eaten."""

    model_config = ConfigDict(extra="allow", json_schema_extra={"description": NUTRIENT_HELP})
    name: str = Field(..., min_length=1, description="Concise title-cased name, e.g. 'Chicken Caesar Wrap (Pret)'")
    calories: float = Field(..., ge=0, description="kcal for the whole portion eaten")
    protein_g: float | None = Field(None, ge=0)
    carbs_g: float | None = Field(None, ge=0)
    fat_g: float | None = Field(None, ge=0)
    quantity_g: float | None = Field(None, ge=0, description="Total grams (ml for drinks)")
    meal_type: Literal["breakfast", "lunch", "dinner", "snack", "other"] | None = Field(
        None, description="Defaults to 'other' if omitted")
    date: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD, user's local date")
    time: str | None = Field(None, pattern=r"^\d{2}:\d{2}$",
                             description="HH:MM local; defaults to 08:30/13:00/19:30 by meal, else now")
    emoji: str | None = None
    serving_unit: str | None = Field(None, description="Natural unit, e.g. 'bar', 'slice', 'ml'")
    serving_quantity: float | None = Field(None, gt=0, description="How many serving_units")
    assumptions: str | None = Field(None, description="One short sentence on the source/portion; saved in the note")
    constituents: list[Constituent] | None = Field(
        None, description="Ingredients of a mixed dish. With 2 or more, the dish totals become their sum.")


# ---------------------------------------------------------------- MCP server

INSTRUCTIONS = """\
These tools log what the user eats into Chompass, their calorie tracker app, and read or fix their food diary.

- When the user tells you what they ate or drank, call log_meal straight away, without asking first. Pass their
  words nearly verbatim: keep brands, amounts, times and phrases like "for lunch" or "this morning". Only add
  context the tool can't know, such as a time mentioned earlier in the chat, or "same as yesterday's lunch"
  resolved to what that was. Estimating takes about 20 seconds.
- Photos: you cannot upload images to these tools. Describe the photo in text in the log_meal description:
  every food and drink, portion cues, and any nutrition label, packaging or menu text, read exactly.
  For a label with exact numbers, log_items is better.
- Reply in one short message: each item's meal, kcal and protein, the day's total (day_totals), one sentence
  on any big assumption (especially when confidence is low) and any clarifications it returned. Offer to adjust
  rather than asking questions first.
- Say once per conversation: entries reach the phone on the Chompass app's next sync (Sync now, or Sync on open).
- If an estimate is wrong, use update_entry, or delete_entries and log again with the correction. For "I didn't
  have that", delete it. Only delete what the user asks you to delete; before deleting anything you didn't log
  in this conversation, show it to them first.
- When the user states a lasting fact about their eating ("my porridge is always 60 g oats with 200 ml milk"),
  save it with remember_food_fact so future estimates use it.
- Errors come back as tool errors. Report sync (WebDAV) errors to the user instead of retrying in a loop.
"""

server = MCPServer(
    "chompass-meal",
    title="Chompass meal logging",
    instructions=INSTRUCTIONS,
    version=__version__,
)

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


@server.tool(title="Log a meal", annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def log_meal(
    description: Annotated[str, Field(min_length=1, description=(
        "What the user ate or drank, in their own words, nearly verbatim (brands, amounts, times, 'for lunch'). "
        "For a photo, your text description of everything visible, including label/menu text."))],
    date: Annotated[str | None, Field(description=(
        "Only when the user names a day other than today: 'yesterday' or YYYY-MM-DD. Otherwise omit; "
        "'yesterday'/'last night' in the description is understood."))] = None,
    dry_run: Annotated[bool, Field(description=(
        "Estimate without saving. Only for 'how many calories is X?' when they don't want it logged."))] = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Estimate and log food into the user's Chompass diary from a free-text description.

    Use whenever the user says what they ate or drank ("had porridge for breakfast", "just had a flat white").
    Log straight away without asking. An AI estimator (with web search for branded and chain-restaurant food)
    splits the text into dishes, picks breakfast/lunch/dinner/snack, estimates portions, kcal, macros,
    micronutrients and ingredients, and saves. It already knows the user's food memory, recent diary and what is
    logged today, so pass the user's words, not your own estimate.

    There is no image upload: if the user sent a photo, describe it in the text yourself.

    Returns entries (id, meal, time, name, grams, kcal, protein_g, carbs_g, fat_g, confidence, assumptions,
    sources), day_totals per date, transcript, and clarifications worth passing on.
    """
    args = ["log"]
    if (d := _date(date)) is not None:
        args += ["--date", d]
    if dry_run:
        args.append("--dry-run")
    return await run_cli(args + ["--", description], ctx)


@server.tool(title="Log exact nutrition values", annotations=WRITE)
async def log_items(
    items: Annotated[list[FoodItem], Field(min_length=1, max_length=30)],
    date: Annotated[str | None, Field(description=(
        "Default date for items without one: 'today' (default), 'yesterday' or YYYY-MM-DD."))] = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Log entries whose nutrition you already know exactly, e.g. read from a nutrition label or given by the user.

    Prefer log_meal for normal descriptions: it estimates better and knows the user's history. Use this only when
    you have the actual numbers. Values are for the portion eaten (scale per-100 g label values yourself).
    Returns the saved entries and day_totals.
    """
    payload = [it.model_dump(exclude_none=True) for it in items]
    args = ["add-json"]
    if (d := _date(date)) is not None:
        args += ["--date", d]
    return await run_cli(args + ["--", json.dumps(payload, ensure_ascii=False)], ctx)


@server.tool(title="Read a day's diary", annotations=READ)
async def get_day(
    date: Annotated[str, Field(description="'today', 'yesterday' or YYYY-MM-DD")] = "today",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List the entries logged on one day (ids, meal, time, name, grams, kcal, macros) and the day's totals.

    Use for "how many calories have I had today?", "what did I eat yesterday?", or to find entry ids to fix.
    """
    return await run_cli(["day", "--", _date(date) or "today"], ctx)


@server.tool(title="Fix a logged entry", annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def update_entry(
    entry_id: Annotated[str, Field(description="Entry id from log_meal or get_day; a unique prefix (8 chars) is enough")],
    changes: Annotated[dict[str, Any], Field(description=(
        "Fields to set. Allowed: name, emoji, meal_type (breakfast/lunch/dinner/snack/other), date (YYYY-MM-DD), "
        "time (HH:MM), quantity_g, calories, protein_g, carbs_g, fat_g and the micronutrient fields "
        "(fiber_g, sugar_g, sodium_mg, ...). Example: {\"calories\": 650, \"protein_g\": 32}."))],
    scale_to_grams: Annotated[bool, Field(description=(
        "With quantity_g in changes, scale every nutrient in proportion. Use for 'it was a bigger/smaller "
        "portion'."))] = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Change one logged entry: correct its numbers, rename it, move it to another meal, time or day, or resize
    the portion. Returns the updated entry."""
    if not changes:
        raise ToolError("changes is empty")
    args = ["update"]
    if scale_to_grams:
        args.append("--scale-to-grams")
    return await run_cli(args + ["--", _id_prefix(entry_id), json.dumps(changes, ensure_ascii=False)], ctx)


@server.tool(title="Delete logged entries", annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
async def delete_entries(
    entry_ids: Annotated[list[str], Field(min_length=1, max_length=50, description=(
        "Entry ids (or unique prefixes) from log_meal or get_day"))],
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Delete entries from the food diary.

    Only delete what the user asked you to delete ("I didn't have that", "remove the latte"). Before deleting
    anything you didn't log in this conversation, show it to the user and confirm. Returns the deleted entries.
    """
    return await run_cli(["delete", "--"] + [_id_prefix(i) for i in entry_ids], ctx)


@server.tool(title="Remember a food fact", annotations=WRITE)
async def remember_food_fact(
    fact: Annotated[str, Field(min_length=3, max_length=500, description=(
        "A lasting fact, e.g. 'Usual porridge: 60 g oats + 200 ml semi-skimmed milk + 1 tsp honey'"))],
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Save a lasting fact about the user's eating (usual portions, recipes, brands) so every future estimate
    uses it. Use when the user states one, e.g. "I always use 0% Greek yoghurt"."""
    return await run_cli(["remember", "--", fact], ctx)


@server.tool(title="Show remembered food facts", annotations=READ)
async def get_food_memory(ctx: Context | None = None) -> dict[str, Any]:
    """Show the food facts saved with remember_food_fact."""
    return await run_cli(["memory"], ctx)


# ---------------------------------------------------------------- HTTP: auth, health, logging


async def _send_json(send, status: int, body: dict, extra_headers: list[tuple[bytes, bytes]] = ()) -> None:
    data = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
               (b"cache-control", b"no-store"), *extra_headers]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


class TokenGate:
    """ASGI middleware in front of the MCP app.

    /healthz          200, no auth
    /mcp              needs Authorization: Bearer <token>
    /mcp/<token>      the token in the path (or a valid Bearer header); rewritten to /mcp
    anything else     401
    Logs one line per request with the token path redacted. Uvicorn's own access log must stay off.
    """

    def __init__(self, app, token: str):
        self.app = app
        self.token = token.encode()

    def _ok(self, candidate: str | None) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate.encode(), self.token)

    def _bearer(self, scope) -> str | None:
        for k, v in scope.get("headers") or []:
            if k == b"authorization":
                scheme, _, value = v.decode("latin-1").partition(" ")
                if scheme.lower() == "bearer":
                    return value.strip()
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        started = time.monotonic()
        path, method = scope.get("path", ""), scope.get("method", "")
        status = [0]
        rpc: list[str] = []

        async def send_logged(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        if path == "/healthz":
            shown = path
            await _send_json(send_logged, 200, {"ok": True, "version": __version__})
        elif path in ("/mcp", "/mcp/") or path.startswith("/mcp/"):
            segment = path[len("/mcp/"):].strip("/") if path.startswith("/mcp/") else ""
            shown = "/mcp/[redacted]" if segment else "/mcp"
            authed = self._ok(self._bearer(scope)) or (bool(segment) and "/" not in segment and self._ok(segment))
            if authed and method != "POST":
                # Stateless server: no standalone SSE stream and no session to DELETE. The spec's answer
                # is 405; the SDK would send 406 or hold a GET open, which some clients treat as a failure.
                await _send_json(send_logged, 405, {"error": "method not allowed"}, [(b"allow", b"POST")])
            elif authed:
                scope = dict(scope, path="/mcp", raw_path=b"/mcp")
                await self.app(scope, _rpc_sniffer(receive, rpc), send_logged)
            else:
                await _send_json(send_logged, 401, {"error": "unauthorized"},
                                 [(b"www-authenticate", b'Bearer realm="chompass-mcp"')])
        elif path.startswith("/.well-known/"):
            # No OAuth here: a 404 on discovery tells URL-only clients (ChatGPT, Gemini, claude.ai
            # "no sign-in") to connect without an auth flow; a 401 makes some of them start one.
            # Clients append the MCP path (with the token) to discovery URLs, so log only the prefix.
            shown = "/".join(path.split("/")[:3]) + ("/[redacted]" if path.count("/") > 2 else "")
            await _send_json(send_logged, 404, {"error": "not found"})
        else:
            shown = "/[redacted]"
            await _send_json(send_logged, 401, {"error": "unauthorized"},
                             [(b"www-authenticate", b'Bearer realm="chompass-mcp"')])
        client = (scope.get("client") or ("-",))[0]
        ua = next((v.decode("latin-1")[:60] for k, v in scope.get("headers") or [] if k == b"user-agent"), "-")
        log.info("%s %s %s %s %.0fms rpc=%s ua=%r", client, method, shown, status[0],
                 (time.monotonic() - started) * 1000, ",".join(rpc) or "-", ua)


_RPC_METHOD = re.compile(rb'"method"\s*:\s*"([A-Za-z0-9_/.$-]{1,64})"')
_RPC_TOOL = re.compile(rb'"name"\s*:\s*"([A-Za-z0-9_-]{1,64})"')


def _rpc_sniffer(receive, out: list):
    """Records JSON-RPC method names (and the tool name for tools/call) for the access log.
    Never params: they carry the user's food text."""
    async def wrapped():
        message = await receive()
        body = message.get("body") or b""
        if message.get("type") == "http.request" and body and len(out) < 8:
            for m in _RPC_METHOD.findall(body)[:8]:
                name = m.decode()
                if name == "tools/call":
                    tool = _RPC_TOOL.search(body)
                    name += f":{tool.group(1).decode()}" if tool else ""
                out.append(name)
        return message
    return wrapped


def transport_security(allowed_hosts_env: str | None) -> TransportSecuritySettings:
    """Host/Origin (DNS-rebinding) check: the public hostnames plus localhost."""
    public = [h.strip().lower() for h in (allowed_hosts_env or "").split(",") if h.strip()]
    hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for h in public:
        hosts += [h, f"{h}:*"]
        origins += [f"https://{h}", f"https://{h}:*"]
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                     allowed_origins=origins)


def read_token(path: str | None) -> str:
    if not path:
        raise SystemExit("chompass-mcp: set CHOMPASS_MCP_TOKEN_FILE to a file containing the access token")
    try:
        token = open(path, encoding="utf-8").read().strip()
    except OSError as ex:
        raise SystemExit(f"chompass-mcp: cannot read CHOMPASS_MCP_TOKEN_FILE ({type(ex).__name__})")
    if not token:
        raise SystemExit("chompass-mcp: CHOMPASS_MCP_TOKEN_FILE is empty")
    if any(c.isspace() or c == "/" for c in token):
        raise SystemExit("chompass-mcp: the token must not contain whitespace or '/'")
    if len(token) < 32:
        log.warning("the access token is shorter than 32 characters; use e.g. `openssl rand -hex 32`")
    return token


def build_app(token: str, allowed_hosts: str | None = None):
    inner = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=transport_security(allowed_hosts),
    )
    return TokenGate(inner, token)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    log.setLevel(logging.INFO)
    # Stateless mode makes a throwaway session per request; its "Terminating session: None" line is noise.
    logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)
    token = read_token(os.environ.get("CHOMPASS_MCP_TOKEN_FILE"))
    host = os.environ.get("CHOMPASS_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("CHOMPASS_MCP_PORT", "8811"))
    app = build_app(token, os.environ.get("CHOMPASS_MCP_ALLOWED_HOSTS"))
    import uvicorn

    log.info("chompass-mcp %s listening on %s:%s, running %s", __version__, host, port, cli_command()[0])
    # access_log=False: uvicorn would log /mcp/<token>; TokenGate logs a redacted line instead.
    uvicorn.run(app, host=host, port=port, access_log=False, proxy_headers=True, log_level="info")


if __name__ == "__main__":
    main()
