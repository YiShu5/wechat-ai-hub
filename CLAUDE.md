# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Hard rules

- Start the local server with `uv run --locked python -m src.server` from the project root.
- Never open the original WeChat database directly; clone it with APFS `clonefile` first and never touch `-shm`.
- Never commit `keys.json` or `*.db` files; they are listed in `.gitignore`. Everything under `tickets/` (ticket DB, layout, logs, debug screenshots, media cache, archives) is local-only too.
- Verify sends first in 文件传输助手 or a test account, and never resend blindly. `blocked` means not sent; `unconfirmed` must be checked by a human and never auto-retried.
- Every AI-drafted message needs the owner's explicit approval before it is sent.
- Anything touching `/Applications/WeChat.app` or system permissions (SIP, Accessibility, Screen Recording) must be confirmed with the owner first.
- Keep real contact or group names out of committed code and tests (use placeholders like 张三 / 读书会).

## Commands

```bash
uv run --locked python -m unittest discover -s tests          # full suite
uv run --locked python -m unittest tests.test_rpa_search      # one module
uv run --locked python -m unittest tests.test_rpa_search.PickResultTests.test_xxx  # one test
uv run --locked python -m src.server                          # web + API on 127.0.0.1:8000 (/docs for OpenAPI)
uv run --locked python -m src.rpa --layout tickets/layout.json                                  # dry run
uv run --locked python -m src.rpa --layout tickets/layout.json --any-contact --execute --watch  # resident sender
uv run --locked python -m src.rpa --linux --execute --watch     # same queue logic against the Linux WeChat container (test account)
uv run --locked python -m src.server --linux                  # its own hub on 127.0.0.1:8001, data in tickets/linux/
python3 tools/hub_cli.py sessions --managed | read <talker> | emoji <md5> | draft <talker> "<text>"
python3 tools/hub_cli.py transcript <talker> [--day YYYY-MM-DD] | digest <talker> --file x.md   # daily digest (read-only)
uv run --locked python tools/capture_probe.py                 # is window capture working (WeChat may blank it)
```

There is no linter or build step. `tools/autostart/install.sh` installs a LaunchAgent that only opens `start-hub.command` in Terminal at login (server + resident sender reuse Terminal's TCC grants); `--uninstall` removes it.

## Architecture

Four layers, each a package under `src/`, plus a static PWA in `web/` served by the same FastAPI process.

- **reader** — read-only WeChat 4.x access. `snapshot.py` clonefiles the DB (+WAL, never `-shm`) to a temp dir; `cipher.py` opens SQLCipher4 copies with keys from `keys.json` (raw or pre-derived `enc:` page keys, PBKDF2 memoized); `codec.py` decodes zstd/hex message content; `watcher.py` (kqueue) signals DB changes. `local_type` low 32 bits is the message kind (1 text, 3 image, 34 voice, 47 sticker, 49 app message with the subtype in the high 32 bits).
- **server** — `app.py` builds a `Hub` (source, store, version clock, agent, emoji store). Without `keys.json` it runs on `MockSource` demo data. Clients long-poll `/api/poll` on a millisecond version that bumps on source changes and on SQLite `data_version` changes made by the separate RPA process. `store.py` owns the per-account SQLite in `tickets/` (tickets + `agent_runs`). `emoji.py` fetches stickers from Tencent CDN (host allowlist, md5-verified, AES-CBC fallback via CommonCrypto) into `tickets/media/emoji/`. `images.py` decrypts chat images on request from WeChat's `msg/attach` folder (file name from the message row's `packed_info_data`, V2 = AES-ECB + plain + XOR, key in `tickets/image_key.json`, `wxgf` originals via `ffmpeg`); decrypted images are never written to disk.
- **rpa** — a separate process (`python -m src.rpa`) that claims `queued` tickets one at a time (`ticket.py`: SQLite status + spool `.queued/.taken` files, flock; a leftover `.taken` becomes `unconfirmed`). `sender.py` resolves the recipient from the reader and refuses ambiguous names; `desktop.py` drives WeChat: ⌘F search and click the unique exact-match row in the popup (never press Return, it triggers 搜一搜), paste with keystrokes posted to the WeChat PID, click 发送 with a global CGEvent after a hit test. Every step is gated by OCR (`vision.py`, Apple Vision) on the title, composer and green send button, plus `idle_gate.py`'s HID counters (abort if a human touches input). Regions come from `tickets/layout.json` and are re-anchored to the window edges for the current size (`Layout.fit`); the front window must be the main window named 微信. Delivery is confirmed only by finding the new row in the message DB. `worker.py` is the `--watch` loop.
  `linux.py` is a second desktop for the same `Sender`: it drives a Linux WeChat container (weixin-runtime) through its local MCP gateway and reads the AT-SPI control tree instead of OCR. Paths live in `src/linux_profile.py`; it refuses to run if the container holds more than one account.
- **agent** — `handoff.py` tracks per-chat AI runs (`send1` / `no_send1`). In live mode no model drafts on its own (`AGENT_MODEL_PROVIDER` defaults to `none`; mock mode uses `MockModel`): drafts come from Claude Code via `POST /api/draft` (`hub_cli draft`), pass `gate.py` (strip Markdown, per-round quota, risk patterns such as money, address changes, prompt probing, "are you AI" → refuse and hand back), and are stored as `proposed`. Only the owner's 同意发送 in the web UI (`/api/draft/approve`) turns one into a `queued` ticket; the RPA never claims `proposed`. An owner message in WeChat or a manual web send ends the run; `reporter.py` writes Markdown handoff archives.

Ticket statuses: `proposed` → `queued` → `taken` → `delivered` | `blocked` | `unconfirmed` | `dry_run`; plus `recorded` (AI ticket bound to its DB echo) and `cancelled`.

## Things that bit us

- Linux WeChat: session rows are named `title\npreview\ntime`; an empty focused composer appends a voice-input hint to its name, so the header label is the title. Newlines may act as Return, so only single-line text is sent. Unix sockets do not work on the virtiofs-shared `/config`.
- WeChat 4.x (Qt) exposes no usable accessibility tree, so everything is OCR + pixel rules. Apple Vision reports low confidence on full-width `～` and short titles; a low-confidence reading passes only if it matches exactly.
- Clicks posted with `CGEventPostToPid` are ignored by WeChat; keyboard events posted that way work.
- A long-running process sees a stale `NSWorkspace.frontmostApplication` unless the run loop is pumped; bring apps forward with `open -b`.
- WeChat sometimes blanks window captures (all-black frames) after detecting automation; it recovers on its own after a day or so. Stop the sender instead of retrying.
- `.claude/skills/wechat-digest/SKILL.md` is the daily-digest workflow (出 X 群的日报): `digest.py` compresses one local day of a chat into one line per message, Claude Code writes the Markdown, and it is stored under `tickets/digests/` and shown on the Agent tab.
- `.claude/skills/wechat-handoff/SKILL.md` is the drafting workflow Claude Code follows when the owner says 处理 X 的转交.

See `README.md` (API table, ticket receipts, dry-run walkthrough) and `docs/01-architecture.md` for background.
