# chompass-meal

Log meals into [Chompass](https://codeberg.org/fitguy/Chompass) by chatting with your AI agent. You type "two
eggs on toast and a flat white for breakfast", or send a photo of your plate or a voice note. The entries
appear in the Chompass app on your phone, sorted into breakfast, lunch, dinner and snack, with calories,
macros, micronutrients and an ingredient breakdown.

It is a single Python script. It talks to the same WebDAV file the Chompass app already syncs with, so the
app needs no changes and there is no new server. It also comes with a skill file for
[OpenClaw](https://openclaw.ai) and similar agents, so a Telegram, WhatsApp or Signal assistant can use it.

> Not affiliated with or endorsed by the Chompass project. It relies on Chompass's documented sync format
> (`contracts/sync-1.x.schema.json`), which may change.

## What it does

- **Text, photos and voice notes**, alone or combined. Voice notes are transcribed by Gemini itself, using
  your food history as context, which gets brand names right. Photos are read for portion cues, and any
  nutrition label, packaging or menu in them is read exactly.
- **Grounded estimates.** It uses Gemini (default `gemini-3.8-flash`) with Google Search, so branded and
  chain-restaurant food gets its official nutrition and a source URL.
- **Context and memory.** Every estimate sees your saved food facts ("my porridge is 60 g oats with
  water"), the last 14 days of your diary, your Chompass favourites, and what's already logged today, so it
  doesn't log something twice.
- **Shaped like Chompass's own entries.** Rows are full Chompass food entries:
  - all 23 micronutrient fields
  - serving units
  - an ingredient breakdown (constituents) for mixed dishes, which the tool insists on
  - the model's assumptions in the note
- **Safe writes.** Each write is GET, add, then PUT with `If-Match`, retrying if the phone synced at the
  same moment. It backs up the document before every write and journals every action. Deletes use the
  app's own tombstones (`deleted_at`).
- Lets you **read and fix the diary**: `day`, `update` (including "it was a bigger portion"), `delete`.

```text
$ chompass-meal log "big bowl of granola porridge with greek yoghurt for breakfast, cheese pasta bolognese for lunch"
breakfast  Granola Porridge with Greek Yogurt   430 g   608 kcal  P 23
           oats 60 g · water 200 g · granola 50 g · Greek yogurt 120 g
lunch      Cheese Pasta Bolognese               470 g   766 kcal  P 43
           pasta 180 g · beef mince 100 g · tomato sauce · onion · olive oil 10 g · cheddar 30 g
```

That's a simplified view; the real output is JSON for the agent.

## Requirements

- Chompass with **WebDAV sync** set up (Settings → Sync), and at least one completed sync so the file exists.
- Python 3.9+. Nothing else is needed with a Gemini API key. For Vertex AI, also install
  `pip install google-auth requests`.
- A [Gemini API key](https://aistudio.google.com/apikey) or a Vertex AI project.

## Install

```bash
sudo install -m 755 chompass_meal.py /usr/local/bin/chompass-meal
mkdir -p ~/.config/chompass-meal && chmod 700 ~/.config/chompass-meal
cp examples/chompass-meal.env.example ~/.config/chompass-meal/env
chmod 600 ~/.config/chompass-meal/env
$EDITOR ~/.config/chompass-meal/env      # WebDAV URL/user/password, Gemini key
chompass-meal check                      # verifies WebDAV + Gemini, writes nothing
```

`CHOMPASS_WEBDAV_URL` is the same full URL to `Chompass-sync.json` that you entered in the app. Every option
is listed in [`examples/chompass-meal.env.example`](examples/chompass-meal.env.example).

### With OpenClaw

```bash
mkdir -p ~/.openclaw/skills/chompass-meal
cp skill/SKILL.md ~/.openclaw/skills/chompass-meal/
openclaw skills info chompass-meal        # should say Ready
```

Or install it from ClawHub, which bundles the script with the skill (run it as
`python3 <skill folder>/chompass_meal.py`):

```bash
openclaw skills install @harryob2/chompass-meal
```

The agent needs a shell/exec tool and must run as the user that owns the config. Photos and voice notes are
only read from `CHOMPASS_MEDIA_DIRS`, which defaults to `~/.openclaw/media`, where OpenClaw keeps inbound
chat media. Other agents can use `skill/SKILL.md` as their tool instructions.

### As a remote MCP server

[`mcp/`](mcp/README.md) wraps the CLI in a small remote MCP server (Streamable HTTP, one shared token), so chat
apps such as Claude, ChatGPT, Gemini CLI and Antigravity can log meals and read or fix the diary from any
device. Its tools map one-to-one to the commands below. Setup, a systemd unit and client instructions are in
[`mcp/README.md`](mcp/README.md).

## Usage

```bash
chompass-meal log "two eggs on toast for breakfast"                 # estimate and save
chompass-meal log --date yesterday "katsu curry for dinner"
chompass-meal log --image photo.jpg "I left half the chips"          # photo (+ optional caption)
chompass-meal log --audio note.ogg                                   # voice note
chompass-meal log --dry-run "a large latte"                          # estimate only
chompass-meal day [today|yesterday|YYYY-MM-DD]                       # entries + totals
chompass-meal update <id-prefix> '{"calories": 450}'
chompass-meal update <id-prefix> '{"quantity_g": 300}' --scale-to-grams
chompass-meal delete <id-prefix> [...]
chompass-meal remember "My usual coffee is a 12oz oat flat white"
chompass-meal add-json '[{"name": "...", "meal_type": "lunch", "calories": 500, ...}]'
chompass-meal check
```

## How syncing works

Chompass merges its local diary with the remote file by record id, and the newer `updated_at` wins. A new
entry this tool writes is therefore imported the next time the phone syncs, and nothing on the phone is
overwritten.

- The app syncs when you tap **Sync now**, or once a day on opening it if **Sync on open** is enabled.
  There is no background sync, so entries appear after your next sync, not instantly.
- Deleting means marking the row as deleted (`deleted_at`), never removing it: a removed row would be
  restored by the phone's next merge.
- If the phone and the tool edit the same entry between syncs, the later edit wins.
- Food photos are not attached to entries. The tool writes only the JSON document, not Chompass's optional
  `photos/` files.

Entries written by this tool have been checked against Chompass's own parse and merge code
(`web/app/src/lib/chompass-core`), which imports them as expected.

## Privacy

- Your text, photos, voice notes and the last 14 days of your diary are sent to Google's Gemini API to make
  the estimate. Everything else stays between this script and your WebDAV server.
- The state directory (default `~/.local/state/chompass-meal`, mode 700) holds three things: your food
  memory, a journal of actions including your meal descriptions, and the last 30 pre-write copies of your
  sync document. Those copies are health data, so keep that directory private.
- The script never prints credentials.

## Tests

```bash
python3 -m unittest discover tests
```

The tests run offline, against a fake WebDAV server and a stubbed Gemini. The MCP server's tests are skipped
unless the packages in `mcp/requirements.txt` are installed.

## License

MIT-0 (MIT No Attribution), the same license ClawHub lists. See [LICENSE](LICENSE).
