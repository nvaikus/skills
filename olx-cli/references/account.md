# Account (login, msg)

## Setup

- Needs `playwright-cli` (`npm install -g @playwright/cli`) and Google Chrome. No keys: the user signs in once in the browser window; the profile keeps the login.
- Browser: the CLI starts a plain Chrome (`--user-data-dir=~/.claude/olx/browser/profiles/<session> --remote-debugging-port=<port>`) and attaches playwright-cli to it over CDP. Never a Playwright-launched or headless browser (bot walls), never a profile copied from another machine. Chrome output: `~/.claude/olx/browser/chrome.log`.
- Config (`~/.claude/olx/config.json`, every key optional):
  - `browser_session` (env `OLX_BROWSER_SESSION`): session name = profile dir (default `olx`). New name = new profile = sign in again.
  - `browser_port` (env `OLX_BROWSER_PORT`): Chrome debug port, default `9335`. Whatever Chrome answers there gets driven: keep it for this skill.
  - `browser_chrome`: Chrome executable when not on the usual path.
  - `browser_display`: X display on Linux when the env has none, e.g. an always-on Xvfb `":99"`.
  - `browser_view_url` (env `OLX_VIEW_URL`): the user's remote view of that display (noVNC link). Exit-5 texts carry it.
  - `browser_launch_prefix`: argv before the Chrome command, placeholders `{ts}` `{display}` `{path}` `{cwd}`.
- Headless Linux host: install `xdotool` (`apt install xdotool`). Sessions share one Xvfb display with no window manager, so another session's browser can bury this one; before every exit 5 the CLI raises its own window (`xdotool windowraise`). Missing xdotool → a `# ` stderr note, the command still works.
- Headless Linux host run by a bot (`claude -p` per message kills the process tree): start Chrome in its own unit:
  `["systemd-run", "--user", "--unit=olx-browser-{ts}", "--setenv=DISPLAY={display}", "--setenv=PATH={path}", "--working-directory={cwd}"]`. The CLI sets `XDG_RUNTIME_DIR` when missing. Stop: `systemctl --user stop 'olx-browser-*'`. To survive reboots instead, run Chrome (same profile + port) as an enabled `systemctl --user` service and set the prefix to `["sh", "-c", "exec systemctl --user start <unit>", "x"]` (the CLI's Chrome argv lands in ignored `sh` args).
- Desktop (Mac): no config needed; the headed window opens on screen.
- One action at a time per session: commands share a lock; a second one waits up to 300 s. A Chrome of another profile on the port → exit 1, never driven (seen: a scheduled job's Chrome on 9335).
- Keep-alive: schedule `olx login --keepalive` every few hours (clockmaster): checks in a fresh tab, closed when signed in, the user's tab stays; busy → skipped, exit 0; signed out → exit 5 (notify the user). `access_token` lives 24 h; the login itself (cookie `cognito`) has a hard 30-day lifetime from sign-in: visits do not extend it, the user signs in again about monthly.

## How it works (seen live on olx.pt; the EU sites share one frontend)

- Signed-in check = `/myaccount/answers/` stays on www (conversation list) instead of redirecting to `login.olx.<tld>` / `auth.olx.<tld>` (sign-in form). The redirect is client-side, after load.
- `msg send` / `msg list --id`: listing id/URL → offer API (url, seller name, `contact.chat`; chat off → exit 2 before the browser) → ad page → its own "Enviar mensagem" button (`data-testid=ad-contact-message-button`). OLX routes to the existing conversation `/myaccount/answer/<cid>/` or a new one `/myaccount/answer/new/?ad_id=…&user_uuid=…`, so a second message lands in the same thread.
- Composer: `textarea[name="message.text"]` + the form's `button[type=submit]` (shown once there is text); max 5000 chars.
- Bubbles: `data-testid=sent-message | received-message` (aria-label names the sender), text `[data-testid=message]`, `[data-testid=message-status-label]` = time, or a sending / undelivered / read note. Sent = a new own bubble with the text whose label shows a digit (time).
- Inbox rows: `data-testid=conversations-list-item-<cid>`; name, ad title, snippet, date testids `list-item-*`. A status icon before the snippet = own last message (`last_by=me`); bold = unread.
- Inbox: two tabs, "A comprar" `?my_ads=0` (buyer chats, the one read) and "A anunciar" `?my_ads=1`; the bare URL opens the last used tab. Empty inbox = `[data-testid=empty-list]` (seen live, signed in). Thread DOM order = oldest first. A wrong row → read the dump / ARIA, fix `src/api/js/prelude.js`, add a `// live <date>` note.
- An image-only last message from the other side shows an attachment icon: `last_by` may say `me`. `msg list --conversation CID` to check.
- Photo bubbles: up to 4 tiles `img[data-testid=image-attachment]` (`data-filename`) in `[data-testid=message]`, text after them, time label empty. More than 4 → the 4th tile carries `[data-testid=show-more-images]` "+N" (total = 3 + N); the rest exist only in the gallery that tile opens (`[data-testid=gallery]`, `img[data-testid=gallery-image]` per photo of that message, `gallery-total-items`; Escape does not close it, its first button does). `msg list` opens it per overflowing bubble.
- Photo links: `https://<region>.apollo.olxcdn.com/v1/files/<jwt>/image` = the uploaded file (`;s=WxH` changes nothing), no cookies, JWT `exp` ~1 h after the page load and re-signed on every load: download in the same run (`msg photos`), never store links.

## Failures

- Exit 5 "captcha": not seen yet; the user solves it in the window. Space out calls; don't loop.
- Exit 1 leaves `~/.claude/olx/dumps/<step>-<ts>.png` + `.txt` (URL, title, ARIA snapshot). Read them before retrying.
- `could not attach` / `Chrome did not open its debug port`: another Chrome on the port, or no display (`browser_display`). `chrome.log` has Chrome's side.
