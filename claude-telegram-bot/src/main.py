"""argv -> subcommand. Exit: 0 ok, 1 runtime failure, 2 usage/config."""
import argparse
import fcntl
import logging
import signal
import sys

from . import config

TOP = """Telegram bot <-> Claude Code bridge: one bot topic = one `claude -p` session.

examples:
  claude-tg setup            # BotFather steps + token file (prompted, or --token-stdin)
  claude-tg doctor           # token, getMe, Threaded Mode or group rights, claude, model-cli
  claude-tg install          # systemd unit (system if sudo works, else user unit), starts it
  claude-tg restart          # waits until no run is active, then restarts (use after deploys)
  claude-tg logs -f          # journalctl -u claude-tg
  claude-tg run              # foreground (debugging); only one poller per token
  echo done | claude-tg notify       # bot -> owner, topic "Notifications" (scripts, scheduled jobs)
  claude-tg notify --file out.mp4 "demo"   # file -> owner; inside a bot run: into that run's topic
  claude-tg notify --replace digest "..."  # send, then delete the previous message(s) sent with --replace digest
  claude-tg notify-delete digest           # delete the message(s) stored under --replace digest
  claude-tg spawn --title "Fix X" --cwd ~/proj "do X"   # new topic + claude session with that prompt (scripts)
  claude-tg send --thread 123 "next step"   # prompt into a topic as if the owner wrote it (resumes / joins a run)
  claude-tg alive --thread 123              # exit 0 = a claude run is live or queued there, 1 = idle
  claude-tg topic-icon --thread 123 ❗       # emoji | off | base (icon from /icon or spawn --icon)
  claude-tg topic-settings --all-matching no-send off   # clear a spawn --settings file on matching topics
  claude-tg topic-delete --thread LINK      # delete a topic + its messages (not General, not a live run)
  claude-tg group add team                 # connect the owner group the bot was just added to (never edit the config)
  claude-tg spawn --chat team --title "Fix X" "do X"   # same in an owner group (config owner_groups name or id)
  claude-tg triage on --cwd ~ --exclude mail   # notify --topic events open a "🔎" investigation topic
  claude-tg bots add 123456789              # let that bot talk to this one in groups (replies / @mentions only)
  claude-tg profile --name "Helper" --photo me.png   # bot's own name / about / avatar (no args: show)
  claude-tg lock             # device lock (opt-in): lock now; status | enroll | unlock | trust | devices
  claude-tg local-api status # local Bot API server for attachments > 20 MB (optional)
  claude-tg chats            # group setup: group ids + sender ids from pending updates (service stopped)

STATE_DIR = $CLAUDE_TG_STATE_DIR, default ~/.local/share/claude-tg.
"""


class TokenFilter(logging.Filter):
    def __init__(self, token):
        super().__init__()
        self.token = token

    def filter(self, record):
        msg = record.getMessage()
        if self.token in msg:
            record.msg, record.args = msg.replace(self.token, "<token>"), ()
        return True


def run(cfg):
    from .bridge import Bridge
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(config.STATE_DIR / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("claude-tg: another instance is running (service? `claude-tg status`)", file=sys.stderr)
        return 2
    token = config.read_token(cfg)
    handler = logging.StreamHandler()
    handler.addFilter(TokenFilter(token))
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(levelname)s %(threadName)s: %(message)s")
    bridge = Bridge(cfg, token)

    def on_term(*_):
        bridge.shutdown()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    bridge.serve()


def title_main(cfg, a) -> int:
    from . import titles
    text = " ".join(a.text) if a.text else sys.stdin.read()
    if not text.strip():
        print("claude-tg title: empty text (args or stdin)", file=sys.stderr)
        return 2
    try:
        name = titles.for_text(cfg, text)
    except Exception as e:  # timeout, claude missing: the caller falls back
        print(f"claude-tg title: {e}", file=sys.stderr)
        return 1
    if not name:
        print("claude-tg title: no name from the title model", file=sys.stderr)
        return 1
    print(name)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="claude-tg", description=TOP, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    CHAT = ("target chat: an owner group (config owner_groups name or id); default the home chat; a t.me/c/ topic "
            "link implies its chat")
    THREAD = ("topic: message_thread_id or a topic link t.me/<bot>/<thread>[/<msg>] | t.me/c/<chat>/<thread>[/<msg>] "
              "(spawn's link)")
    s = sub.add_parser("setup", help="BotFather steps + save the token file")
    s.add_argument("--token-stdin", action="store_true", help="read the token from stdin (never pass it in argv)")
    sub.add_parser("doctor", help="check token, bot, Threaded Mode (private) or group + admin rights (group mode), claude, voice deps, service")
    sub.add_parser("chats", help="group mode setup: groups + senders in pending updates (nothing confirmed)",
                   description="Lists group/supergroup chats (id, type, title, forum) and the users who wrote "
                               "there, from getUpdates without an offset: nothing is confirmed, the bot still gets "
                               "them on start. 409 = the service is polling: stop it first.")
    s = sub.add_parser("install", help="write + enable + (re)start the systemd unit (Linux)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--system", dest="mode", action="store_const", const="system",
                   help="system unit with User= + root token copy (sudo); default when sudo works without a prompt")
    g.add_argument("--user", dest="mode", action="store_const", const="user",
                   help="systemd --user unit, no sudo; needs linger (default without sudo)")
    sub.add_parser("uninstall", help="stop + remove the unit (and the root token copy); state is kept")
    sub.add_parser("status", help="systemctl status + runs in flight / queued")
    s = sub.add_parser("restart", help="restart the service once no run is active (deploys: never cut a run)")
    s.add_argument("--wait", type=int, default=600, metavar="SEC", help="max seconds to wait for idle (default 600)")
    s.add_argument("--now", action="store_true", help="do not wait; cut runs re-run after the restart")
    s.add_argument("--report", metavar="TOPIC", help=argparse.SUPPRESS)  # set by the deferred in-bot restart
    s = sub.add_parser("logs", help="journalctl [--user] -u claude-tg")
    s.add_argument("-n", type=int, default=50)
    s.add_argument("-f", "--follow", action="store_true")
    sub.add_parser("run", help="run the bot in the foreground")
    s = sub.add_parser("notify", help="send a message from the bot to the owner (no service needed)",
                       description="Plain sendMessage: never disturbs the service's polling. Owner = config "
                                   "owner_id, else state.json. Text from args or stdin (with --file: args only, becomes "
                                   "the caption). Target: --thread > --main-chat > --topic > $CLAUDE_TG_RUN_TOPIC "
                                   "(inside a bot run: its own topic, e.g. to send a produced file back) > topic "
                                   "'Notifications' (created on first use, id kept in STATE_DIR/notify.json; deleted "
                                   "in the client -> recreated on the next send). Replying there starts a claude "
                                   "session in that topic that sees the quoted notification. Prints {chat, thread, "
                                   "message_ids}. Exit 3 = a file was withheld by the leak guard.")
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s.add_argument("--replace", metavar="KEY",
                   help="recurring post that must not pile up: after a successful send, delete the message(s) last "
                        "sent with this KEY and remember the new ones (STATE_DIR/notify.json replace); a delete that "
                        "fails (bots can't delete > 48 h old in some chats, already gone) only warns, exit stays 0; "
                        "notify-delete KEY removes them without a new post")
    s.add_argument("--keep", metavar="KEY",
                   help="one live status message (a board) per chat + KEY: edit it in place (prints edited / unchanged; "
                        "no new message, no sound), send a new one when none is stored or it was deleted "
                        "(STATE_DIR/notify.json keep); text <= 4096 visible chars (HTML tags/entities not counted), one "
                        "message; --button keeps its keyboard on every edit")
    s.add_argument("--pin", action="store_true", help="with --keep: pin the message when it is (re)sent, silently; in a group the bot needs "
                        "can_pin_messages (Bot API cannot pin a topic in the topic list)")
    s.add_argument("--topic-icon", metavar="EMOJI",
                   help="with --topic: the topic's icon (getForumTopicIconStickers emoji); works without a notify_topics "
                        "entry, overrides its icon")
    s.add_argument("text", nargs="*", help="message text (default: stdin)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--html", action="store_true", help="text is Telegram HTML")
    g.add_argument("--markdown", "--md", action="store_true", help="text is markdown (converted like bot answers)")
    s.add_argument("--silent", action="store_true", help="no sound / vibration")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--triage", dest="triage", action="store_const", const=True,
                   help="open an investigation topic for this --topic event even if config notify_triage is off "
                        "(never with --keep / --replace / --file or inside a bot run)")
    g.add_argument("--no-triage", dest="triage", action="store_const", const=False,
                   help="no investigation topic for this event")
    s.add_argument("--mention", action="append", metavar="ID=NAME",
                   help="group mode: mention this user at {who} in the text (else in front): @username via "
                        "getChatMember (cached a day), else a text_mention; private mode: the name (repeatable)")
    s.add_argument("--file", action="append", metavar="PATH",
                   help="send a file (repeatable; <= 50 MB): mp4/mov/m4v as streaming video, jpg/png/webp as photo, "
                        "else as document. 2+ photos/videos = album(s) of <= 10, documents one by one after; text = "
                        "caption of the album when <= 1024 chars and no --button, else a message after it (that one "
                        "carries the buttons: an album takes none); message_ids and --replace cover every album item")
    s.add_argument("--button", action="append", metavar="TEXT=URL",
                   help="inline button row under the message (repeatable, one row each): TEXT=https://url, or "
                        "TEXT=cb:PREFIX:DATA = a callback button the bot answers by running config `callbacks` "
                        "PREFIX (<= 64 bytes); ' | ' separates buttons of one row; with --keep too")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--topic", metavar="KEY",
                   help="config notify_topics key (one per domain: display name + optional icon), else a literal topic "
                        "name; cached per KEY: a changed name/icon edits the same topic (default: own topic inside a "
                        "bot run, else Notifications)")
    g.add_argument("--thread", metavar="ID|LINK",
                   help="send into this " + THREAD + "; with --silent = a status-only line, no claude turn")
    g.add_argument("--main-chat", action="store_true", help="send to All messages instead of a topic")
    INBOX = ("Needs the running bot: the prompt is posted into the topic as a bot message, then queued in "
             "STATE_DIR/inbox/ and run by the bot like an owner message (queued while it is down). Prints JSON.")
    s = sub.add_parser("spawn", help="new topic + claude session started with PROMPT (args or stdin)",
                       description=INBOX + " Output: {thread, link, message_id, cwd[, icon]} (+ chat in an owner group, link "
                                           "t.me/c/...); link = t.me/<bot>/<thread>/2147483647: the int32-max message "
                                           "id opens the topic at its last message (/<thread> alone opens only the "
                                           "creation message in the main chat).")
    s.add_argument("--title", required=True, help="topic name")
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s.add_argument("--mention", action="append", metavar="ID=NAME",
                   help="group mode: mention this user at {who} in the posted line (else in front): @username via "
                        "getChatMember (cached a day), else a text_mention; private mode: the name (repeatable)")
    s.add_argument("--cwd", help="working dir of the topic's session (default: config default_cwd)")
    s.add_argument("--icon", help="topic icon emoji (getForumTopicIconStickers); kept as the topic's base icon")
    s.add_argument("--start-icon", metavar="EMOJI",
                   help="create the topic with this icon instead, not kept as base (topic-icon base restores --icon or "
                        "none): a status mark like ❗ that, unlike a later topic-icon, can't be skipped for rate "
                        "budget; output gets \"icon\" when an icon was set")
    s.add_argument("--system", metavar="TEXT|@FILE",
                   help="appended to claude's system prompt on every run of this topic (topic role)")
    s.add_argument("--settings", metavar="PATH",
                   help="absolute path of a claude settings JSON passed as --settings on every run of this topic, "
                        "resumes too (e.g. a deny list for unattended sessions); checked at spawn (absolute, JSON "
                        "object) and at each run: missing/invalid -> the run is refused, the topic is told")
    s.add_argument("--silent", action="store_true", help="post the prompt without sound")
    s.add_argument("--show", metavar="TEXT",
                   help="post this short line in the topic instead of the prompt (claude still gets the full prompt)")
    s.add_argument("--quiet", action="store_true",
                   help="make the topic quiet (/quiet), kept for later runs: text between steps stays in the status "
                        "line, only the final answer is posted")
    s.add_argument("prompt", nargs="*")
    s = sub.add_parser("send", help="PROMPT into an existing topic as if the owner wrote it",
                       description=INBOX + " A live run takes it at once (stdin); else the topic's session resumes.")
    s.add_argument("--thread", required=True, metavar="ID|LINK", help=THREAD)
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s.add_argument("--silent", action="store_true", help="post the prompt without sound")
    s.add_argument("--show", metavar="TEXT",
                   help="post this short line in the topic instead of the prompt (claude still gets the full prompt)")
    s.add_argument("--hidden", action="store_true",
                   help="post nothing in the topic: the prompt only reaches the session (e.g. a hook nudge); its "
                        "answer is posted as usual. Excludes --show")
    s.add_argument("--quiet", action="store_true",
                   help="make the topic quiet (/quiet), kept for later runs: text between steps stays in the status "
                        "line, only the final answer is posted")
    s.add_argument("prompt", nargs="*")
    s = sub.add_parser("alive", help="is a claude run live (or queued) in a topic? exit 0 yes, 1 no",
                       description="Live = a process with CLAUDE_TG_RUN_TOPIC=<thread> (/proc), a pending request "
                                   "of the topic in state.json, or an inbox file for it. A finished turn ends the "
                                   "process: idle between turns is normal. Prints JSON.")
    s.add_argument("--thread", required=True, metavar="ID|LINK", help=THREAD)
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s = sub.add_parser("topic-icon", help="set a topic's icon: emoji | off | base")
    s.add_argument("--thread", required=True, metavar="ID|LINK", help=THREAD)
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s.add_argument("icon", help="emoji from getForumTopicIconStickers, off, or base (the topic's /icon or "
                                "spawn --icon; none = off)")
    s = sub.add_parser("topic-rename", help="rename a forum topic (editForumTopic; the bot's /status title too)",
                       description="NAME as given (<= 128 chars, no cut to the title budget: pick it short, e.g. via "
                                   "`claude-tg title`). Gone topic = exit 1. Prints JSON {thread, title, unchanged}.")
    s.add_argument("--thread", required=True, metavar="ID|LINK", help=THREAD)
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s.add_argument("name", nargs="+")
    s = sub.add_parser("title", help="short topic name (<= 24 chars, emoji + 1-3 words) for TEXT (args or stdin)",
                       description="Same title model + rules as the auto-title of implicit topics, for other tools "
                                   "naming topics (e.g. github-tasks). Prints one line; exit 1 = the model gave "
                                   "nothing (caller falls back), 2 = empty text.")
    s.add_argument("text", nargs="*")
    s = sub.add_parser("topic-settings", help="set or clear a topic's --settings file (future runs)",
                       description="The bot keeps spawn --settings per topic for every later run; this changes it via "
                                   "the service (scripts never write state.json). PATH: absolute JSON object; off = "
                                   "clear. --all-matching SUBSTR off clears it on every topic whose settings path "
                                   "contains SUBSTR. A live run keeps its settings. Prints JSON (state before apply).")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--thread", metavar="ID|LINK", help=THREAD)
    g.add_argument("--all-matching", metavar="SUBSTR", help="every topic (all chats) whose settings path contains SUBSTR")
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s.add_argument("value", metavar="PATH|off")
    s = sub.add_parser("topic-delete", help="delete a forum topic with all its messages",
                       description="deleteForumTopic (in a group the bot needs can_delete_messages). Refused (exit 2): "
                                   "General, a topic with a live or queued claude run. Already gone = ok. A topic "
                                   "the bot knows is forgotten by the service. Prints JSON {thread, deleted, gone}.")
    s.add_argument("--thread", required=True, metavar="ID|LINK", help=THREAD)
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s = sub.add_parser("notify-delete", help="delete notifications sent with --replace KEY (or by message id)",
                       description="Deletes the messages stored under each KEY and forgets the KEY; --id deletes "
                                   "message ids in the owner chat. Exit 0 = all deleted (unknown KEY: nothing to do), "
                                   "1 = some not deleted (too old, gone, network; a network failure keeps the id), "
                                   "2 = usage.")
    s.add_argument("key", nargs="*", help="--replace KEY(s)")
    s.add_argument("--id", type=int, action="append", metavar="MSG", help="message id in the owner chat (repeatable)")
    s.add_argument("--or-edit", metavar="TEXT", help="with --id: a message that can't be deleted for good (private "
                   "chat, older than 48 h) is edited to TEXT instead, buttons removed; edited counts as deleted")
    s.add_argument("--chat", metavar="NAME|ID", help=CHAT)
    s = sub.add_parser("group", help="owner groups (private mode): list | add NAME [ID] | remove NAME",
                       description="Manages config owner_groups without hand-editing the config: only that key is "
                                   "rewritten (atomic, other keys + file mode kept), then the bot restarts like "
                                   "`claude-tg restart` (inside a bot run: deferred until idle). add without ID takes "
                                   "the newest `owner added the bot to chat <id>` from the bot's logs and checks: "
                                   "forum supergroup, bot admin with Manage Topics (--pending: skipped, for a group the bot "
                                   "is not in yet). Refused in group mode.")
    gs = s.add_subparsers(dest="action", required=True)
    gs.add_parser("list", help="TSV: name, id, title, forum on/off, bot admin rights")
    g = gs.add_parser("add", help="add (or confirm) an owner group; idempotent")
    g.add_argument("name", help="the --chat NAME used by spawn / send / notify")
    g.add_argument("id", nargs="?", help="supergroup id -100…; default: newest group the owner added the bot to")
    g.add_argument("--no-restart", action="store_true", help="write the config only")
    g.add_argument("--pending", action="store_true",
                   help="the bot is not in the group yet (someone else adds it): needs ID, skips the getChat check, "
                        "so the bot stays when added; `group list` verifies forum/admin later")
    g = gs.add_parser("remove", help="drop an owner group from the config")
    g.add_argument("name")
    g.add_argument("--no-restart", action="store_true", help="write the config only")
    s = sub.add_parser("bots", help="peer bots heard in groups (allowed_bots): list | add BOT | remove BOT",
                       description="Manages config allowed_bots without hand-editing the config (only that key, "
                                   "atomic), then restarts like `group`. A listed bot's group message is answered only "
                                   "when it addresses this bot: a reply to its message, @username, /cmd@username. "
                                   "Telegram delivers bot messages only with Bot-to-Bot Communication Mode on (BotFather) "
                                   "for at least one of the two bots. Loop cap: config bot_turns_max (default 6).")
    gs = s.add_subparsers(dest="action", required=True)
    gs.add_parser("list", help="TSV: id, username (from the bot's logs)")
    for act, h in (("add", "allow a bot; idempotent"), ("remove", "drop a bot")):
        g = gs.add_parser(act, help=h)
        g.add_argument("bot", help="bot id (token part before ':') or @username seen in the bot's logs")
        g.add_argument("--no-restart", action="store_true", help="write the config only")
    s = sub.add_parser("triage", help="auto-triage of notify events: show | on [opts] | off",
                       description="Config notify_triage, default off (only that key is rewritten, never edit it by hand; "
                                   "applies to the next notify, no restart). On: every `notify --topic KEY` event "
                                   "also opens a topic '🔎 <first line>' and puts a 🔎 button to it under the "
                                   "notification. Its claude session gets the text + source (key, host, systemd unit, "
                                   "sender command) and is told: find the cause, fix if safe and in scope, report "
                                   "cause / fix / what's left; transient + recovered = say so and stop. Skipped for "
                                   "--keep / --replace / --file / --thread / --main-chat / --no-triage, a notify from "
                                   "inside a bot run (no recursion), a routine first line (✅, 'recovered', 'back to normal', ℹ, "
                                   "a --routine regex), keys outside --topics or in --exclude; notify --triage forces "
                                   "one. Sessions run on --model (sonnet). Same first line (numbers ignored) within "
                                   "the cooldown (24 h): no new topic, the open one counts it (one silent line, edited "
                                   "at #2, #4, #8...). "
                                   "State STATE_DIR/triage.json. Triage failures only warn; notify's exit code is "
                                   "unchanged. Prints the settings as JSON.")
    s.add_argument("action", choices=["show", "on", "off"], nargs="?", default="show")
    s.add_argument("--cwd", help="working dir of triage sessions (default: config default_cwd)")
    s.add_argument("--chat", metavar="NAME|ID", help="owner group for triage topics; home = the notification's chat")
    s.add_argument("--cooldown", type=int, metavar="MIN", help="same event within MIN minutes = no new topic (1440)")
    s.add_argument("--model", metavar="NAME", help="claude model of triage sessions and their agents (sonnet); "
                                                   "'default' = the bot's own model")
    s.add_argument("--routine", nargs="+", metavar="REGEX",
                   help="first lines matching one of these (case-insensitive) are routine: no triage; 'none' clears")
    s.add_argument("--topics", nargs="+", metavar="KEY", help="only these notify topic keys; 'all' = every key")
    s.add_argument("--exclude", nargs="+", metavar="KEY", help="never these keys; 'none' clears the list")
    s = sub.add_parser("profile", help="show or change the bot's own name, descriptions, profile photo",
                       description="No flags: print name / description / short (TSV, newlines as \\n). Each flag is "
                                   "applied on its own; prints one '<field>\\t<ok|error: ...>' line per change. "
                                   "An empty TEXT clears the field.")
    s.add_argument("--name", metavar="TEXT", help="bot name (<= 64 chars)")
    s.add_argument("--description", metavar="TEXT", help="text shown in an empty chat with the bot (<= 512)")
    s.add_argument("--short", metavar="TEXT", help="profile 'about' text, also in shares (<= 120)")
    s.add_argument("--photo", metavar="FILE", help="profile photo; jpg, other images converted via ffmpeg")
    s.add_argument("--photo-remove", action="store_true", help="remove the bot's profile photo")
    s.add_argument("--lang", metavar="CODE", help="two-letter language code for name / descriptions (default: all)")
    s = sub.add_parser("lock", help="device lock (config device_lock): lock now | status | enroll | unlock | trust | devices",
                       description="Kill switch + admin of the opt-in device lock (references/devicelock.md). No action "
                                   "= lock now: Telegram input is refused, runs in flight are stopped. enroll = one-time "
                                   "code (10 min) for enrolling a phone's Face ID in the Mini App; unlock = unlock "
                                   "without Face ID (--hours); trust = accept the Telegram sessions the watcher flagged; "
                                   "devices [--reset] = enrolled devices (reset = back to pending: no protection, the bot "
                                   "sends a code to the owner chat). Pending (0 devices): input is not blocked, codes go "
                                   "to Telegram; unlock / trust also lift a new-login hold. enroll / unlock / trust refuse inside a Claude "
                                   "session (exit 3): type them yourself. hook = the step-up PreToolUse hook (internal).")
    s.add_argument("action", nargs="?", choices=["now", "status", "enroll", "unlock", "trust", "devices", "hook"])
    s.add_argument("--hours", type=float, help="unlock: hours (default config unlock_hours)")
    s.add_argument("--reset", action="store_true", help="devices: forget every enrolled device")
    s = sub.add_parser("local-api", help="local Bot API server for attachments > 20 MB (install | serve | status)",
                       description="Downloads only: polling and sending stay on api.telegram.org. Config: "
                                   "local_api_url (http://127.0.0.1:PORT), local_api_id / local_api_hash = secret "
                                   "references env:NAME | cred:NAME (default env:TELEGRAM_API_ID / "
                                   "env:TELEGRAM_API_HASH, from the env or env_files), local_api_bin. Setup: references/setup.md.")
    s.add_argument("action", choices=["install", "uninstall", "serve", "status"],
                   help="install = systemd --user unit claude-tg-botapi; serve = its ExecStart; status = unit + probe")
    a = p.parse_args(argv)
    try:
        cfg = config.load()
    except ValueError as e:
        print(f"claude-tg: bad {config.CONFIG_FILE}: {e}", file=sys.stderr)
        return 2
    from . import service
    try:
        if a.cmd == "notify":
            from . import notify
            return notify.main(cfg, a)
        if a.cmd == "notify-delete":
            from . import notify
            return notify.delete_main(cfg, a)
        if a.cmd == "title":
            return title_main(cfg, a)
        if a.cmd in ("spawn", "send", "alive", "topic-icon", "topic-settings", "topic-delete", "topic-rename"):
            from . import inbox
            return inbox.main(cfg, a)
        if a.cmd == "group":
            from . import groups
            return groups.main(cfg, a)
        if a.cmd == "bots":
            from . import peerbots
            return peerbots.main(cfg, a)
        if a.cmd == "triage":
            from . import triage
            return triage.main(cfg, a)
        if a.cmd == "lock":
            from . import devicelock
            return devicelock.main(cfg, a)
        if a.cmd == "profile":
            from . import botprofile
            return botprofile.main(cfg, a)
        if a.cmd == "local-api":
            from . import localapi
            try:
                return getattr(localapi, a.action)(cfg) or 0
            except localapi.Fail as e:
                print(f"claude-tg local-api: {e}", file=sys.stderr)
                return 2
        if a.cmd == "run":
            return run(cfg) or 0
        if a.cmd == "setup":
            return service.setup(cfg, a.token_stdin)
        if a.cmd == "doctor":
            return service.doctor(cfg)
        if a.cmd == "chats":
            return service.chats(cfg)
        if a.cmd == "install":
            return service.install(cfg, a.mode) or 0
        if a.cmd == "uninstall":
            return service.uninstall(cfg) or 0
        if a.cmd == "restart":
            return service.restart(cfg, None if a.now else a.wait, a.report)
        if a.cmd == "status":
            return service.status(cfg)
        if a.cmd == "logs":
            return service.logs(cfg, a.n, a.follow)
    except (service.Fail, FileNotFoundError) as e:
        print(f"claude-tg: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
