# Device lock (opt-in, config `device_lock`)

Against a hijacked Telegram account: whoever logs in as the owner could otherwise drive claude (a shell on the box). With the lock on, Telegram input runs claude only after a Face ID unlock on the owner's phone, inside a Mini App reachable only over a private network (Tailscale).

Contents: How it works · Setup · Daily use · Kill switch · Step-up · New-login alert · Limits

## How it works

- Pending (enabled, 0 devices enrolled) = not protected yet: Telegram input works as without the lock, no step-up. The bot posts a one-time enrollment code + 🔓 button to the owner's private chat: once at start / after a device reset (not while a code is open), and on `/unlock` or `/enroll`. Safe: with no device, a Telegram hijacker already has full control.
- Protection starts at the first enroll. From then on codes never go through Telegram.
- Locked by default once enrolled. A message while locked is dropped (not queued: what an attacker typed must not run after the owner unlocks) and answered with "🔓 Unlock (Face ID)" - one per topic per 20 s.
- Works while locked: `/lock`, `/unlock`, `/start …`, `/stop`. Buttons other than ⏹ answer "locked". Peer bots are dropped silently.
- Never gated: the local CLI (`notify`, `spawn`, `send`, inbox) - whoever runs it is already on the box.
- Unlock = Face ID in the Mini App → `unlock_hours` (12) of normal use + `stepup_minutes` (5) of step-up approval.
- Private chat: the button opens the Mini App. Groups can't open Mini App buttons → the button deep-links to the private chat (`/start unlock`), which posts the real one. No BotFather step.
- Hard lock (CLI, kill switch page, `/lock`, new Telegram login) stops every run in flight and tells the owner. Expiry stops nothing.

## Setup

| step | who | what |
|---|---|---|
| 1 | agent | serve `127.0.0.1:<port>` (default 8796) over HTTPS on the tailnet only, e.g. `tailscale serve --service=svc:<name> --https=443 http://127.0.0.1:8796`; never Funnel |
| 2 | agent | config `device_lock`: `{"enabled": true, "url": "https://<name>.<tailnet>.ts.net/", "alert_email": "<owner mail>"}` → `claude-tg restart` |
| 3 | agent | `claude-tg lock status`: `enabled true`, `watch_error null`, `sessions_known` > 0 |
| 4 | user | phone: Tailscale app installed + on (the Mini App is fetched from the tailnet) |
| 5 | user | the bot's private chat has "🔑 Enrollment code `XXXX-XXXX`" (or send `/unlock`) → 🔓 → allow biometrics → type the code → Face ID → "Enrolled and unlocked" |

- Needs `tg-cli` logged in (`watch_account`, default `default`) for the new-login watcher, `gmail` CLI for the mail alert (optional).
- Another phone: on an enrolled one 🔓 → ➕ Add device → Face ID → it shows a code (one use, 10 min) → type it on the new phone. Fallback: `claude-tg lock enroll` in a host terminal (refused inside Claude).
- All phones lost: `claude-tg lock devices --reset` (host) → pending again → the bot sends a code.

| key | default | meaning |
|---|---|---|
| `enabled` | false | the whole feature |
| `url` | - | Mini App URL (https, tailnet) |
| `port` | 8796 | local listen port (127.0.0.1) |
| `unlock_hours` / `stepup_minutes` | 12 / 5 | what one Face ID buys |
| `init_max_age` | 600 | s a Mini App launch stays valid |
| `watch_account` / `watch_interval` | `default` / 30 | tg-cli account polled for new logins; `""` = no watcher |
| `watch_only` | false | no Face ID planned: never a Telegram enrollment code (no start-up nag; `/unlock` says how it works); a new login still holds, lifted on the host |
| `alert_email` | - | mailed on a new login / watcher trouble (gmail CLI default profile) |
| `stepup_extra` | `[]` | extra regexes for step-up (Bash command / file path) |

## Daily use

- Message the bot → "🔓 Unlock (Face ID)" → Face ID → send the message again.
- Extend early: `/unlock` any time.
- Host terminal: `claude-tg lock status | unlock [--hours N] | trust | devices [--reset]`.

## Kill switch

- `claude-tg lock` on the host (works from anywhere, even inside Claude).
- `/lock` in Telegram.
- Browser on the tailnet: `<url>/lock` → red button. iPhone Shortcut: action "Get contents of URL" → `<url>api/lock`, method POST → add to Home Screen / Action Button / Siri.
- Locking needs no auth beyond tailnet reach: it can only make things safer.

## Step-up

- Every bot run gets a PreToolUse hook. Dangerous calls are denied unless a Face ID is < `stepup_minutes` old: sudo/su, `rm -rf`, `git push --force|-f|--mirror|--delete|+ref` (`--force-with-lease` passes), gmail / tg-cli / wa-cli send, finance CLIs, `.secrets.env`, `authorized_keys`, `~/.ssh/id_*`, `/etc/sudoers|shadow|ssh`, the bot's own config + lock state, other users' `/home/*`, + `stepup_extra`.
- On a deny the topic gets "🔐 Needs a fresh Face ID: <command>" + button; claude stops and says what it wanted. Approve → claude is told to retry.

## New-login alert

- Every 30 s `tg-cli sessions` is compared with the known list. A new session → hard lock + notify (topic `security`) + mail.
- Unlock is then refused until the owner, with Face ID, taps "They are mine: trust + unlock" - or terminates the stranger in Telegram → Settings → Devices (the warning clears on the next poll).
- tg-cli loses its login (attacker terminated other sessions) → hard lock + alert. Other watcher failures → alert after 10 min, no lock.
- While pending, a new login or a lost tg-cli login = hold: input blocked, no codes in Telegram, the open code burnt (the stranger may read the chat). Lifted only on the host: `claude-tg lock trust` (the login is yours) / `unlock`, or enroll with a `claude-tg lock enroll` code. A phone-only owner needs the host admin here.
- Kill switch while pending: stops runs, no hold (nothing to unlock with; the hold is for evidence of a stranger).

## Limits

- Bot, claude and lock state share one Unix user: step-up is a guardrail against a hijacked chat steering claude, not a boundary against code already running as that user (with passwordless sudo nothing is).
- The boundary is the gate: while locked, nothing a hijacker types reaches claude; unlocking needs the tailnet + an enrolled phone's Face ID. Enrolling needs the tailnet + a code (Telegram only while pending, else an enrolled phone's Face ID or the host).
- Pending is unprotected by design. A hijacker who lands while pending and also reaches the tailnet could enroll his phone before the watcher notices (≤ 30 s): enroll right after enabling.
- An attacker inside an unlocked window can act until the watcher spots his login (≤ 30 s) - if he logged in on a new device. A stolen unlocked phone is not covered: lock it with the kill switch.
