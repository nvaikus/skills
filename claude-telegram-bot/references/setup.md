# claude-tg setup

Contents: Config `~/.config/claude-tg/config.json` · Group mode · Owner groups · Files over 20 MB · Voice

| step | who | what |
|---|---|---|
| 1 | user | @BotFather → `/newbot` → copy the token |
| 2 | user | @BotFather → Open (Mini App) → the bot → Bot Settings → Threads Settings → Threaded Mode on, allow users to create topics |
| 3 | user | `claude-tg setup` in a real terminal (hidden prompt; remote: `ssh -t host claude-tg setup` — without a TTY it exits with an error). Agent-safe variant: user puts the token in a file himself, or `pbpaste \| claude-tg setup --token-stdin`. Never paste the token into the chat or argv |
| 4 | agent | `claude-tg doctor` → all ok (`threaded_mode FAIL` = step 2 not done) |
| 5 | agent | `claude-tg install` → `claude-tg logs` shows `bot @… up; topics enabled: True`. Mode is automatic (below) |
| 6 | user | writes to the bot first → becomes owner (`owner set: user id …` in logs) |

- `claude` must be logged in as the installing user (`claude` once interactively).
- Install mode: `sudo -n true` works → system unit `/etc/systemd/system/claude-tg.service` (`User=`, root token copy, no linger needed); else → user unit `~/.config/systemd/user/claude-tg.service` (`systemctl --user`, no sudo). An existing unit keeps its mode; force with `--system` / `--user`. Other commands follow the installed unit file.
- User mode needs linger, or the bot dies at logout: `doctor` row `linger FAIL` → the admin runs `sudo loginctl enable-linger <user>` (one time).
- User mode logs: `journalctl --user -u claude-tg` - own user journal, no `adm` group needed (persistent journal, uid ≥ 1000).
- Token changed → `claude-tg setup`, then `claude-tg install` again (system mode: refreshes `/etc/claude-tg/token`; user mode: just restarts).
- One poller per token: `run` refuses while the service holds the lock; a second host with the same token shows `409` in logs.
- macOS: no service support (launchd out of scope); `claude-tg run` inside tmux works.

## Config `~/.config/claude-tg/config.json` (optional, all keys optional)

| key | default | meaning |
|---|---|---|
| `token_file` | `~/.config/claude-tg/token` | where `setup` writes and `install` copies from |
| `owner_id` | null | pin the owner (Telegram user id) instead of first-come |
| `default_cwd` | `~` | cwd of new topics |
| `claude_bin` | PATH, then `~/.local/bin/claude` | claude executable |
| `claude_args` | `[]` | extra args for every run, e.g. `["--model", "opus"]` |
| `title_model` | `haiku` | model for topic titles |
| `env_files` | `[]` | `KEY=VALUE` files loaded into the bot and claude env; re-read on change at each claude spawn, so a rotated secret needs no restart (`local-api serve` reads them at its start) - the service does not source shell rc files, so API keys (e.g. model-cli's `HF_TOKEN`, `OPENROUTER_API_KEY`) go here |
| `stt_models` | `[""]` | model-cli asr models tried in order; `""` = model-cli's default (HF whisper) |
| `claudeai_connectors` | true | false = `ENABLE_CLAUDEAI_MCP_SERVERS=false` for claude: no claude.ai account connectors (Gmail, Drive…), so unauthenticated ones stop showing up in answers |
| `ui_lang` | `en` | bot-facing language: `en` \| `ru` |
| `status_style` | `friendly` | `friendly` = one short activity line; `detailed` = tool calls + thinking (debug). Per topic: `/verbose` |
| `reactions` | false | true = status reactions (👀 ✍ 👍 💔 👌) on the owner's messages; typing, status line, draft and error text stay either way |
| `stt_paid` | false | allow paid STT (`--paid`); e.g. add `openrouter:google/gemini-2.5-flash-lite` (fractions of a cent per note) |
| `permission_mode` | `bypass` | `bypass` = `--dangerously-skip-permissions`; `auto` \| `default` \| `acceptEdits` → `--permission-mode <v>`. `auto` = classifier-gated tools, works headless on Sonnet/Opus; Haiku silently falls back to `default` (`doctor` WARN). A denied call → one "🚫 not allowed" line per tool per turn, logged; claude goes on |
| `device_lock` | `{}` (off) | Face ID lock for Telegram input + step-up for dangerous tool calls: `references/devicelock.md` |
| `protected_paths` | `[]` | leak filter: dirs/files/globs (`~`, `$VAR` expanded) whose text must never go out verbatim. Any answer, draft, status, notify text or file quoting ≥ `protect_min_words` consecutive words of them → replaced by a "hidden" notice, logged as `leak blocked topic … quotes <file>`; files under these paths are never sent. Paraphrase passes. Index rebuilt on change (checked at run start); `doctor` shows its size. An unlistable dir (`--x`) indexes nothing: list its readable files explicitly |
| `protect_min_words` | 12 | words in a row that count as a quote (words = letters/digits, case and markup ignored) |
| `local_api_url` | null | local Bot API server for attachments > 20 MB (section below) |
| `local_api_id` / `local_api_hash` | `env:TELEGRAM_API_ID` / `env:TELEGRAM_API_HASH` | secret references for that server |
| `local_api_bin` | PATH, then `~/.local/bin/telegram-bot-api` | server binary |
| `notify_topics` | `{}` | `notify --topic KEY` registry: `{"mail": {"name": "Mail", "icon": "📝"}, "ci": "CI"}`. `icon` = an emoji from `getForumTopicIconStickers` (fixed set, e.g. 💬 💻 🤖 📣 📝 🔥 ❗) or its custom_emoji_id; anything else → no icon, warning. Keep emoji out of `name`: the client shows the icon beside it. Editing name/icon renames the cached topic on the next send (no new topic). Key `Notifications` = the default topic |
| `callbacks` | `{}` | `cb:` buttons (`notify --button 'T=cb:PREFIX:DATA'`): `{"PREFIX": ["cmd", "arg"]}`, merged over the built-in `gt` → `github-tasks status-view`. A click by an admitted user → `cmd … DATA --chat <chat name>` (10 s, off the polling thread); stdout JSON `{"text": HTML, "buttons": [rows]}` replaces the message + keyboard; failure → toast `⚠️ …` |
| `notify_triage` | off | auto-triage of `notify --topic` events: `{enabled, cooldown_minutes (1440), model (sonnet), routine (regexes: no triage), cwd, chat, topics, exclude}`; set only via `claude-tg triage` (SKILL.md, notify) |
| `protect_exempt_marker` | `.user-made` | a dir holding this file is not protected (the user's own skills) |
| `group_id` | null | group mode: the forum supergroup's chat id (`-100…`); null = owner's private chat. Section below |
| `owner_groups` | `{}` | private mode: name → forum supergroup id (`-100…`) where only the owner talks; CLI `--chat NAME`. Section below |
| `group_general` | false | groups (`group_id` and `owner_groups`): true = the General topic is heard (every message there opens a topic); false = ignored, commands too, except a mention of the bot (answered in General by a short-lived session with General context; big work → it spawns a topic). Private chat unaffected |
| `general_context` | 20 | General ignored: how many recent General messages (admitted senders only) a mention's session gets as context; 0 = none |
| `allowed_users` | `[]` | group mode: Telegram user ids allowed to write / press ⏹; empty = nobody (fail closed, `doctor` FAIL) |
| `allowed_bots` | `[]` | groups (both kinds): peer bot ids heard when they address this bot; set via `claude-tg bots add` (SKILL.md, Peer bots) |
| `bot_turns_max` | 6 | peer-bot messages answered in a row per topic without a human message; then ignored there until a human writes; 0 = no cap |
| `cache_handoff` | on | `{"enabled": true, "idle": 3300, "until": 3570, "min_ctx": 50000}`: a topic idle `idle`..`until` s (prompt cache still warm) with a context ≥ `min_ctx` tokens saves its state to a progress doc in a silent turn; the next message starts a fresh session from that doc (`references/behavior.md`). `{"enabled": false}` = off |
| `people_aliases` | `{}` | user id → extra names people call them by (`{"123": ["Al"]}`): addressing rule + `Name:` header rewrite (SKILL.md, Addressing people) |

Restart after edits or skill updates: `claude-tg restart` (waits until no run is active).

## Group mode (forum supergroup, several users)

| step | who | what |
|---|---|---|
| 1 | user | @BotFather `/newbot` → token → `claude-tg setup` (Threaded Mode is for private chats: irrelevant here, harmless) |
| 2 | user | Telegram: new group → settings → Topics on (turns it into a forum supergroup); add the members |
| 3 | user | add the bot, then make it **admin** with Manage Topics. Admins get every message; a non-admin bot with privacy mode on sees only commands (alternative: @BotFather `/setprivacy` → Disable, then remove + re-add the bot) |
| 4 | user | each member writes one message in the group |
| 5 | agent | service stopped (or not installed yet): `claude-tg chats` → `chat` row = `group_id`, `user` rows = ids for `allowed_users`. Reads pending updates without confirming them; 409 = the service is polling, stop it first. Those messages run when the bot starts. Empty (messages sent before the bot was admin are never delivered): `tg-cli chats "<title>"` → the `-100…` row (a second plain-id row = pre-migration group, ignore), `tg-cli history <id> -j` → `sender_id`s |
| 6 | agent | config `"group_id": -100…, "allowed_users": [id, id]` → `claude-tg doctor` (`group`, `group_admin`, `allowed_users` ok) → `claude-tg install` / `restart` |

- Runtime behavior (routing, General and mentions there, sender tags, limits, topic links): `groups.md` (Group mode).
- Switching an existing bot between modes: notify topics are recreated in the new chat; old topic sessions in state.json point at the old chat - start from a fresh bot or clear `topics`.

## Owner groups (private mode, extra forum groups)

| step | who | action |
|---|---|---|
| 1 | user | Telegram: new group → settings → Topics on; add the bot as admin with Manage Topics |
| 2 | agent | `claude-tg group add <name>` → takes the newest `owner added the bot to chat <id>` from the bot's logs (or pass the id), checks forum + admin rights, writes `owner_groups`, restarts. A fix line instead = do it, run again |
| 3 | agent | `claude-tg group list` / `claude-tg doctor` (`group <name>`, `group <name> admin` ok). Never edit the config by hand |

- Topic state is keyed `"<chat>:<thread>"` for these groups; private-chat topics keep their plain keys.
- Behavior (who is heard, General, limits): `groups.md` (Owner groups).
- A supergroup id changes when Telegram migrates a basic group: use the `-100…` id that `doctor` accepts.

## Files over 20 MB (optional local Bot API server)

- Cloud Bot API downloads ≤ 20 MB. Bigger attachment, no local server: skipped. The owner gets what/why/workaround; claude gets a note (name, type, size, message id, reason). The rest of the message still runs.
- A local `telegram-bot-api --local` (unit `claude-tg-botapi`, `systemctl --user`) raises the limit to 2 GB. Downloads only: polling and sending stay on the cloud, no `logOut`. A stopped server only affects big files (owner sees "server does not respond").

| step | who | what |
|---|---|---|
| 1 | user | api_id + api_hash: my.telegram.org → API development tools (an existing app such as tg-cli's works). Into the env file listed in `env_files` (e.g. `~/.secrets.env`, 600), never chat: `export TELEGRAM_API_ID=...` / `export TELEGRAM_API_HASH=...`, typed by the user (`read -rs`), not by the agent |
| 2 | agent | build: `sudo apt-get install -y make git zlib1g-dev libssl-dev gperf cmake g++`; `git clone --recursive https://github.com/tdlib/telegram-bot-api`; in it `mkdir build && cd build && cmake -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX:PATH=$HOME/.local .. && cmake --build . --target install -j4` → `~/.local/bin/telegram-bot-api` (15-30 min, ~1 GB RAM per job; one binary per host, any user may point `local_api_bin` at it) |
| 3 | agent | config `"local_api_url": "http://127.0.0.1:8081"` (one free port per bot on the host) |
| 4 | agent | `claude-tg local-api install` → `claude-tg local-api status` ok → `claude-tg restart` |

- Secrets: `local_api_id` / `local_api_hash` are references, resolved by `local-api serve` at start and passed to the binary via env: `env:NAME` (default `env:TELEGRAM_API_ID` / `env:TELEGRAM_API_HASH`; process env or `env_files` - the user unit sources no shell rc), `cred:NAME` (systemd credential: `$CREDENTIALS_DIRECTORY/NAME`, else `~/.config/credstore.encrypted/NAME` decrypted with `systemd-creds decrypt --user` - the user manager of systemd < 258 can't `LoadCredentialEncrypted=`). A literal value is refused.
- Several bots on one host, one admin's app: per bot user `bash -c '. ~/.secrets.env; printf %s "$NAME"' | sudo -u <user> systemd-creds encrypt --user --name=NAME - ~<user>/.config/credstore.encrypted/NAME` (value never on screen or in another plain file), config `cred:NAME`; binary in a path every bot user can execute (`/usr/local/bin`); one port each.
- Missing var → the server can't start, the unit retries every 60 s; `claude-tg local-api status` names the var.
- Server files: `~/.local/share/claude-tg/botapi/` (700); each download is copied to the topic's files dir and removed there.

## Voice

- Needs the model-cli skill + a token for its backend in `env_files`. Missing → the bot answers with an install hint.
- Default = HF whisper on the free $0.10/month credit; once it is spent (HTTP 402) voice fails until the monthly reset.
- No working free ASR on OpenRouter (the free omni model ignores the audio and answers anything). Reliable paid fallback: `"stt_models": ["", "openrouter:google/gemini-2.5-flash-lite"], "stt_paid": true` - owner's decision, it costs money.
- Audio is converted to 16 kHz mono mp3 with ffmpeg first (chat-audio models reject ogg/opus). Each model gets 2 tries.
