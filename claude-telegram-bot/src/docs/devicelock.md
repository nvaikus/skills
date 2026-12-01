# Device lock - developer notes

User-facing behavior: `references/devicelock.md`. Code: `devicelock.py` (pure state + checks, `Web`, CLI), `devicelock.html` (Mini App + `/lock` page), bridge methods under "device lock".

## State

- `STATE_DIR/devicelock.json` (0600), every write under flock `devicelock.lock`: the bot (Web thread, watcher, gate) and the CLI write it.
- Keys: `unlocked_until`, `stepup_until`, `reason`, `kill_seq`, `hold`, `devices[{hash, device, at}]` (sha256 of the 64-hex biometric token), `enroll{hash, expires, tries, telegram}` (one slot: a new code burns the old), `sessions{known[], unknown[], checked, error, fail_since, alerted}`.
- `State.pending(st)` = no devices. `State.gated()` (what the gate asks): pending → `hold` set; else unlock window closed. No file = pending.
- `hold`: `lock(..., evidence=True)` (watcher: new login, lost login) while pending; burns `enroll`. Cleared by `grant` (CLI unlock), `trust`, a successful enroll. Off (`enabled` false) = nothing instantiated, no hook, no thread.

## Gate (bridge)

- `handle()` → `locked_out()` right before command / prompt routing; `button()` refuses callbacks except `stop`.
- Dropped, never held. One unlock button per topic per `LOCK_PROMPT_EVERY` s.
- `lock_url`: chat > 0 → `web_app` button (`?req=` for step-up); groups → `t.me/<bot>?start=unlock|s<req>` (web_app buttons are private-chat only); `/start <arg>` in the private chat posts the web_app one.
- Inbox items (local CLI) bypass the gate by design.

## Pending (0 devices)

- Gate open, hook allows (nothing to approve with). `check_pending` (`_lock_loop`) on a transition to pending (start, reset) → `offer_enroll(auto=True)`, skipped while a code is open; `/unlock` `/enroll` `/start unlock` → `lock_prompt` → `offer_enroll` (always a fresh code).
- `offer_enroll`: `new_code(telegram=True)` (raises Denied unless pending and not held: the one check that keeps codes out of Telegram), message to `self.owner` only (a group gets a "sent to private chat" line), id kept in `lock_msgs` → `on_auth` edits the code away.
- Held: `lock_prompt` / `check_kill` send `lock.held` (host-only lift). Manual kill while pending: `lock.killed_pending`, no hold.

## Unlock path

- Mini App: `BiometricManager.authenticate` returns the token saved at enroll (`updateBiometricToken`) → POST `/api/auth {initData, token, trust, req}`.
- Server: `check_init_data` (HMAC key = `webapp_secret(token)`, computed once in `Bridge.__init__`: the raw token stays in `botapi.Bot`), `auth_date` within `init_max_age`, user id == owner (callable: owner may be learned late), `token_ok`. Unknown sessions → 409 unless `trust`.
- Success → `State.grant` → `Bridge.on_auth(req)` (Web thread): edits posted unlock buttons; a step-up `req` gets a `hidden_msg` retry prompt in its topic.
- Enroll: code from `offer_enroll` (pending), `/api/addcode` (initData + an enrolled token, no unknown sessions; Mini App "Add device") or `claude-tg lock enroll` (refused when `CLAUDECODE` / `CLAUDE_TG_RUN_TOPIC` set); hash, 10 min, 5 tries; `/api/enroll` needs valid initData + code.

## Kill

- Hard lock bumps `kill_seq`; `_lock_loop` (2 s) + `/api/lock` + `/lock` call `check_kill`: first look sets the baseline, a higher seq stops all workers (`drop_queue=True`) and messages the owner.

## Step-up hook

- `Worker.execute` passes `--settings devicelock.hook_settings(topic settings)` (JSON string, topic hooks kept) → PreToolUse `*` → `claude-tg.py lock hook`.
- Hook: `stepup_subject` (Bash command / file-tool paths / else JSON; never written content) vs `patterns()`; hit + no fresh `stepup_until` → inbox op `stepup {chat, thread, what}` + deny JSON. Errors → exit 0 (allow): never break runs on hook bugs.
- Bot: `inbox.apply` → `stepup_request` (dedupe 60 s per topic, requests kept 15 min).

## Watcher

- Thread, every `watch_interval`: `tg-cli sessions -j` (`TG_CLI_LOCK_TIMEOUT=20` so a busy account lock waits, not fails) → `State.observe` (first look = baseline).
- New hash → hard lock + `alert` (notify topic `security` + `email`). Exit 2 → hard lock + alert once. Other errors → alert once after 10 min.

## Threat model

- Same uid for bot, claude and state: claude could edit `devicelock.json`; patterns cover the obvious paths, sudo makes it moot. Step-up = guardrail; the gate + tailnet + Face ID are the boundary.
- Codes in Telegram only while pending: no device = the chat already equals control. Evidence of a stranger while pending → hold, host only (a code in a chat he reads would hand him the first device).

## Tests

- `dev/tests/test_devicelock.py`: state, enroll, initData, patterns (hits + false positives), hook, observe, bridge gate / buttons / step-up / kill / watcher, pending (`Pending`: open gate, Telegram codes, hold, reset), CLI refusals, `Web` over a real socket (port 0, incl. `/api/addcode`).
