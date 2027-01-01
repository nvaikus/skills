"""The bot: long-poll loop, owner lock, one worker thread per topic (serial inside a topic,
parallel across topics), progress UX, final answer delivery."""
import html
import json
import logging
import os
import queue
import random
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import config, devicelock, fmt, general, guard, inbox, media, notify, runner, titles, ui
from .botapi import Bot, Skipped, TgError
from .store import GENERAL, Store

log = logging.getLogger("claude-tg")
TALK_KEEP = 20  # speakers remembered per group topic

COMMANDS = ["new", "stop", "status", "cd", "verbose", "quiet", "rename", "icon", "delete", "help"]
LOCK_FREE = ("lock", "unlock", "enroll", "start", "stop")  # commands that work while the device lock is locked
LOCK_PROMPT_EVERY = 20  # s: one unlock button per topic while locked, not one per message
STEPUP_RETRY = ("[claude-tg: the user approved the step-up action with Face ID (valid a few minutes). Retry the "
                "blocked action now.]")
RESTARTED = ("[The bridge restarted while you were answering this message. Your partial work may already be in "
             "this session: check before repeating side effects.]\n\n")
RERUN_MAX_AGE = 3600  # older unfinished requests are not re-run after a restart: the user is told to resend
GONE = re.compile(r"thread not found|topic not found|TOPIC_DELETED|TOPIC_ID_INVALID", re.I)
FILE_OVER = 10000   # answers longer than this also arrive as answer.md
MAX_CHUNKS = 8
TURN_END_TIMEOUT = 180  # `github-tasks turn-end`: a board read + one claude-tg send
CALLBACKS = {"gt": ["github-tasks", "status-view"]}  # button prefix -> argv; config `callbacks` merges over it
CALLBACK_TIMEOUT = 10  # a callback command must answer within it (the button spinner waits for the answer)
# One user action can arrive as several updates < 1 s apart: forward-with-comment (comment, then the forwards),
# an album (N messages). Messages of a topic are debounced: quiet for BURST s -> one run with all of them.
# Forwarded media can lag several seconds behind the text sent with it (seen: photo 5 s after, same `date`).
BURST, ALBUM, FORWARD = 1.0, 1.5, 6.0
# group service messages (sent "by" a member) that must never become a prompt
GROUP_SERVICE = ("new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo", "delete_chat_photo",
                 "group_chat_created", "supergroup_chat_created", "migrate_to_chat_id", "migrate_from_chat_id",
                 "pinned_message", "forum_topic_closed", "forum_topic_reopened", "general_forum_topic_hidden",
                 "general_forum_topic_unhidden", "message_auto_delete_timer_changed", "video_chat_scheduled",
                 "video_chat_started", "video_chat_ended", "video_chat_participants_invited", "write_access_allowed",
                 "boost_added", "chat_background_set", "users_shared", "chat_shared")
IGNORED_LOG = 3600  # groups: one log line per ignored source (chat / user / General) per hour
TITLE_PROMPT = titles.TITLE_PROMPT
# Cache handoff (config.handoff): the prompt cache lives 1 h; a topic idle longer re-writes its whole context on
# the next message. Just before that, a silent turn saves the state to a progress doc; the next message starts a
# fresh session that reads it.
HANDOFF_EVERY = 60  # s between sweeps of idle topics
SAVE_PROMPT = ("[claude-tg: this topic has been idle almost an hour; the prompt cache expires soon. The bridge now "
               "closes this session: the next message in the topic starts a fresh session that gets only your "
               "progress doc. Write or update the progress doc of the work in this topic now (baseline \"Progress "
               "doc\": ~/.claude/progress/<repo>-<task-slug>.md; reuse the one you already keep): goal, key "
               "decisions, done / pending, next step, file paths, the github-tasks ref if this is a board task, and "
               "what the user asked last or is expected to answer. Do nothing else: no other tools, no messages. "
               "Nobody sees this answer: reply with only the doc's absolute path.]")
HANDOFF_NOTE = ("[claude-tg: this topic's previous claude session was closed after an hour idle (its prompt cache "
                "expired). Its state is in {path}: read it first and continue the work from it; don't ask the user "
                "what you were doing. Only a detail the doc lacks: grep the previous session's transcript "
                "({sid}.jsonl under ~/.claude/projects/), never read it whole.]\n\n")
ORPHAN_NOTE = ("[claude-tg: the progress-doc save request above failed before you could answer it (an API error, "
               "e.g. a usage limit); ignore it: this session goes on as usual.]\n\n")
DOC_PATH = re.compile(r"(?:~|/)[^\s`'\"<>()\[\]]+\.md\b")


def handoff_due(t: dict, now: float, opts) -> bool:
    """A topic (state.json entry) whose session should save to a progress doc now: handoff on, a session idle
    inside the window while its cache is still warm, a context big enough that re-reading the doc in a fresh
    session is cheaper than re-caching it, and no failed save in this idle period (a later answer retries)."""
    if not opts or not t.get("session_id") or not t.get("last_result"):
        return False
    idle = now - t["last_result"]
    return (opts["idle"] <= idle < opts["until"] and (t.get("ctx") or 0) >= opts["min_ctx"]
            and t.get("handoff_failed") != t["last_result"])


def warm_resume(t: dict, now: float, opts) -> bool:
    """A handed-off topic whose next message comes while the save turn's cache is still warm: resume the old
    session (a cache read) instead of a fresh one that re-reads the doc and re-caches its whole prompt."""
    if t.get("session_id") or not t.get("handoff") or not t.get("prev_session") or not t.get("handoff_at"):
        return False
    return now - t["handoff_at"] < (opts or config.HANDOFF)["until"]


def doc_path(text):
    """The progress doc a save turn names: the last `.md` path in its answer that is an existing file."""
    for m in reversed(DOC_PATH.findall(text or "")):
        path = os.path.expanduser(m.rstrip(".,;:"))
        if os.path.isabs(path) and os.path.isfile(path):
            return path
    return None


class Bridge:
    group, allowed, username = None, frozenset(), None  # private-owner mode unless __init__ reads group_id

    def __init__(self, cfg: dict, token: str):
        self.cfg = cfg
        self.bot = Bot(token, state_dir=config.STATE_DIR)  # flood state shared with CLI calls
        self.big = Bot(token, cfg["local_api_url"]) if cfg.get("local_api_url") else None  # files > 20 MB
        self.store = Store(config.STATE_DIR / "state.json", cfg["default_cwd"])
        self.child_env = runner.ChildEnv(token, cfg["env_files"], cfg["claudeai_connectors"])
        self.claude = config.claude_bin(cfg)
        self.workers = {}  # topic key (config.topic_key) -> Worker
        self.starting = {}  # topic key -> last `github-tasks turn-start` thread (turn_end waits for it)
        self.bursts = {}  # topic key (GENERAL too) -> [msgs] still collecting, see collect()
        self.timers = {}
        self.lock = threading.Lock()
        self.group = config.group_id(cfg)  # group mode: one forum supergroup, allowed_users instead of the owner
        self.allowed = config.allowed_users(cfg)
        self.groups = config.owner_groups(cfg)  # private mode: extra forum groups only the owner talks in
        self.group_chats = set(self.groups.values())
        self.peers = config.allowed_bots(cfg)  # groups: other bots heard when they address us (bot_gate caps loops)
        self.bot_cap = max(0, int(cfg.get("bot_turns_max") or 0))
        self.bot_turns = {}  # topic key -> peer-bot messages admitted since the last human one
        self.talk = {}  # group topic key -> [(sender id, for us)] newest last, see addressed(); in memory
        self.ignored = {}  # source -> last log time (group mode: ignored chats / users)
        self.username = None  # from getMe in serve(): /cmd@other_bot in a group is not ours
        self.bot_id = None  # from getMe in serve(): the bot's own updates (topic created by spawn, ...) are dropped
        self.draft_ok = self.group is None  # sendMessageDraft is private-chat only: groups stream by edits
        self.stopping = False
        self.owner = cfg.get("owner_id") or self.store.owner_id
        self.lang = ui.lang(cfg)
        self.guard = guard.from_config(cfg)  # outbound leak filter; None = off
        # General ignored (group_general false): last N General messages per chat, context for a mention's topic
        self.general = general.Buffer(config.STATE_DIR / "general.json", cfg.get("general_context", 20))
        self.mention_albums = []  # media_group_ids of mention messages: the rest of the album follows the mention
        self.dl = devicelock.settings(cfg)  # device lock (opt-in): None = off
        self.dls = devicelock.State() if self.dl else None
        self.dl_secret = devicelock.webapp_secret(token) if self.dl else None
        self.lock_msgs = []  # (chat, message_id) of posted unlock buttons: edited once unlocked
        self.lock_said = {}  # topic key -> last unlock button time
        self.stepups = {}  # request id -> {chat, thread, mid, at}
        self.kill_seen = None  # devicelock kill_seq last acted on (hard lock -> stop every run)
        self.was_pending = None  # devicelock pending (0 devices) at the last look: a reset -> offer a code again
        self.handoff = config.handoff(cfg)  # cache handoff settings; None = off

    def key(self, chat, thread) -> str:
        """Topic key: thread id in the home chat, `<chat>:<thread>` in an owner group (thread ids collide)."""
        return config.topic_key(self.cfg, chat, thread)

    @property
    def env(self) -> dict:
        """Env for a child (claude, STT): env_files re-read on change, so rotated secrets apply without restart."""
        return self.child_env.get()

    def s(self, key, **kw):
        return ui.t(self.lang, key, **kw)

    def skip_text(self, sk) -> str:
        """Owner-facing line for an attachment media.fetch could not download: what, why, what to do."""
        size = self.s("mb", n=f"{sk.size / (1 << 20):.1f}") if sk.size else self.s("mb.unknown")
        reason = sk.reason if sk.reason in ("too_big", "local_down") else "failed"
        why = self.s("skip.why." + reason, e=ui.reason(self.bot.redact(sk.detail), 120)) if reason == "failed" \
            else self.s("skip.why." + reason)
        return self.s("skip", name=sk.name, kind=self.s("kind." + sk.kind), size=size, why=why,
                      fix=self.s("skip.fix." + reason))

    def leak(self, text, thread) -> bool:
        """Model text quoting a protected file (config protected_paths): never sent, logged with the source."""
        src = self.guard and self.guard.match(text)
        if src:
            log.warning("leak blocked topic %s: quotes %s", thread, src)
        return bool(src)

    def detailed(self, key) -> bool:
        """Per-topic /verbose wins over config status_style."""
        v = self.store.topic(key).get("verbose")
        return v if v is not None else self.cfg.get("status_style") == "detailed"

    def hushed(self, key) -> bool:
        """Quiet topic (/quiet, `spawn/send --quiet`): text between tool calls goes into the status message
        instead of separate messages, so only the final answer stays in the topic."""
        return bool(self.store.topic(key).get("quiet")) or str(key).rpartition(":")[2] == str(GENERAL)

    def chat_name(self, chat) -> str:
        """Owner group name of a chat, else `home` (the bot's home chat: private, or the group in group mode)."""
        return next((n for n, c in self.groups.items() if c == chat), "home")

    def turn_start(self, chat, thread, msgs):
        """People wrote in a topic: `github-tasks turn-start` moves an open Needs Human of this topic that waits on one
        of them to In progress (the session need not remember it). Only real Telegram messages from people (never
        bots, scripts' inbox prompts, nudges); background, errors only logged; no github-tasks -> nothing."""
        uids = list(dict.fromkeys(str(m["from"]["id"]) for m in msgs if (m.get("from") or {}).get("id")
                                  and not is_bot(m) and not m.get("sender_chat")))
        exe = uids and thread != GENERAL and shutil.which("github-tasks", path=self.env.get("PATH"))
        if not exe:
            return
        argv = [exe, "turn-start", f"--thread={chat}:{thread}", f"--from={','.join(uids)}",
                *([f"--owner={self.owner}"] if self.owner else [])]
        t = threading.Thread(target=self._hook, args=(argv, "turn-start", thread, '"flipped": ["'), daemon=True,
                             name=f"turn-start-{thread}")
        with self.lock:
            self.starting[self.key(chat, thread)] = t
        t.start()

    def turn_end(self, chat, thread, waits=False):
        """A topic turn ended: `github-tasks turn-end` nudges the session about a Needs Human of this topic it forgot
        to move (waits on nobody), or (`waits`: the answer starts with a person's mention) about recording the wait
        of an item `turn-start` moved to In progress, or registering this untracked topic as a board task.
        Background, after this topic's pending turn-start; errors only logged; no github-tasks -> nothing."""
        exe = shutil.which("github-tasks", path=self.env.get("PATH"))
        if exe:
            argv = [exe, "turn-end", f"--thread={chat}:{thread}", *(["--waits"] if waits else [])]
            with self.lock:
                before = self.starting.get(self.key(chat, thread))
            threading.Thread(target=self._hook, args=(argv, "turn-end", thread, '": ["', before), daemon=True,
                             name=f"turn-end-{thread}").start()

    def _hook(self, argv, what, thread, hit, before=None):
        if before is not None:
            before.join(TURN_END_TIMEOUT)  # its flip first: turn-end must see the item In progress, never nudge it
        try:
            r = subprocess.run(argv, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=TURN_END_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("github-tasks %s topic %s: %s", what, thread, e)
            return
        if r.returncode:
            log.warning("github-tasks %s topic %s: exit %s %s", what, thread, r.returncode, r.stderr.strip()[-300:])
        elif hit in r.stdout:
            log.info("github-tasks %s topic %s: %s", what, thread, r.stdout.strip()[-200:])

    def topic_url(self, chat, thread) -> str:
        return inbox.topic_link(None if chat < 0 else self.username, thread, chat if chat < 0 else None)

    def fail(self, chat, thread, why, detail=""):
        """Friendly one-liner for the owner; the detail only in verbose mode (and always in logs)."""
        if detail:
            log.warning("topic %s: %s", thread, detail)
        text = self.s("err", why=why)
        if detail and self.detailed(self.key(chat, thread)):
            text += "\n\n" + detail
        if self.leak(text, thread):
            text = self.s("leak")
        try:  # a real send: waits out a flood wait, never dropped
            self.say(chat, thread, text[:fmt.LIMIT])
        except TgError as e:
            log.warning("error line not sent: %s", e)

    # ---------- telegram helpers (cosmetic calls never retry, never raise) ----------
    def quiet(self, method, **p):
        try:
            return self.bot.call(method, _retries=0, **p)
        except Skipped:
            if method == "deleteMessage":  # a stale status / stream message must still go: retry after the wait
                t = threading.Timer(self.bot.flood.left(p.get("chat_id")) + 1, self.quiet, (method,), p)
                t.daemon = True
                t.start()
            return None
        except TgError as e:
            if e.code != 429 and not self.gone(e, p.get("chat_id"), p.get("message_thread_id")) and "not modified" not in e.description:
                log.info("%s", e)  # 429: Bot.flood logs the start and end of a wait once
            return None

    def calm(self, chat, method="editMessageText") -> bool:
        """A cosmetic call to this chat would go out now (no flood wait, budget left)."""
        flood = getattr(self.bot, "flood", None)
        return flood is None or flood.ready(chat, method)

    def gone(self, e: TgError, chat, thread) -> bool:
        """Topic deleted in the client (no update is sent for that): forget it on the first failed send."""
        if thread and GONE.search(e.description or ""):
            self.forget(self.key(chat, thread), f"topic gone ({e.description})")
            return True
        return False

    def forget(self, key, why):
        with self.lock:
            w = self.workers.pop(key, None)
        if w:
            w.close()
        self.store.drop(key)
        shutil.rmtree(config.STATE_DIR / "files" / str(key), ignore_errors=True)
        log.info("topic %s forgotten: %s", key, why)

    def react(self, chat, mid, emoji):
        if not self.cfg.get("reactions", False) or not inbox.real(mid):  # a hidden prompt has no message
            return
        self.quiet("setMessageReaction", chat_id=chat, message_id=mid,
                   reaction=[{"type": "emoji", "emoji": emoji}] if emoji else [])

    def say(self, chat, thread, text, html=False, reply_to=None):
        p = {"chat_id": chat, "message_thread_id": thread or None, "text": text,
             "link_preview_options": {"is_disabled": True}}
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if html:
            p["parse_mode"] = "HTML"
        try:
            sent = self.bot.call("sendMessage", **p)
        except TgError as e:
            self.gone(e, chat, thread)
            raise
        self.spoke(chat, thread, self.bot_id, True)
        return sent

    def people(self) -> list:
        """Who claude addresses here (notify.people); [] when the lookup fails - the answer still goes out."""
        try:
            return notify.people(self.bot, self.cfg, self.owner)
        except Exception as e:  # noqa: BLE001 - cosmetic: never block a run or an answer
            log.warning("people lookup: %s", e)
            return []

    def send_answer(self, chat, thread, md: str, reply_to=None):
        """reply_to: the first chunk replies to that message (a peer bot only receives replies to its messages)."""
        md = notify.address(md.strip(), self.people()) or self.s("empty")
        chunks = fmt.split_md(md)
        for i, chunk in enumerate(chunks[:MAX_CHUNKS]):
            html = fmt.md_to_html(chunk)
            rt = reply_to if i == 0 else None
            try:
                if len(html) > fmt.LIMIT:
                    raise TgError("local", 400, "too long for html")
                self.say(chat, thread, html, html=True, reply_to=rt)
            except TgError as e:
                if e.code != 400:
                    raise
                log.info("html rejected (%s), sending plain", e.description)
                self.say(chat, thread, chunk[: fmt.LIMIT], reply_to=rt)
        if len(chunks) > MAX_CHUNKS:
            self.say(chat, thread, self.s("more_parts", n=len(chunks) - MAX_CHUNKS))
        if len(md) > FILE_OVER or len(chunks) > MAX_CHUNKS:
            path = config.STATE_DIR / "files" / self.key(chat, thread) / "answer.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(md)
            self.send_file(chat, thread, path)

    def send_file(self, chat, thread, path):
        why = self.guard and self.guard.file_leak(path)
        if why:
            log.warning("leak blocked topic %s: file %s (%s)", thread, path, why)
            return self.quiet("sendMessage", chat_id=chat, message_thread_id=thread or None, text=self.s("leak_file"))
        try:
            self.bot.upload("sendDocument", "document", path, chat_id=chat, message_thread_id=thread or None)
            self.spoke(chat, thread, self.bot_id, True)
        except TgError as e:
            log.warning("%s upload: %s", path.name, e)

    # ---------- update routing ----------
    def handle(self, upd: dict):
        if "stopped_message_generation" in upd:
            draft = upd["stopped_message_generation"].get("draft_id")
            for w in list(self.workers.values()):
                if w.draft_id == draft:
                    w.stop(drop_queue=False)
                    if not self.cfg.get("reactions", False):  # no 👌 then: confirm the stop button in text
                        self.quiet("sendMessage", chat_id=w.chat, message_thread_id=w.thread or None,
                                   text=self.s("stopped"))
            return
        if "callback_query" in upd:
            return self.button(upd["callback_query"])
        if "my_chat_member" in upd:
            return self.membership(upd["my_chat_member"])
        msg = upd.get("message")
        if self.group is not None:
            if not msg:
                return
            thread = (msg.get("message_thread_id") if msg.get("is_topic_message") else None) or GENERAL
            if not self.admits(msg.get("chat") or {}, msg):
                return self.overheard(msg, thread)
            if not self.bot_gate(msg["chat"]["id"], thread, msg):
                return
            if thread == GENERAL and not self.cfg.get("group_general") and not self.general_mention(msg):
                return
            if not self.addressed(thread, msg):
                return
        elif msg and (msg.get("chat") or {}).get("type") in ("group", "supergroup"):
            thread = (msg.get("message_thread_id") if msg.get("is_topic_message") else None) or GENERAL
            if not self.owner_admits(msg["chat"], msg):
                return self.overheard(msg, thread)
            if not self.bot_gate(msg["chat"]["id"], thread, msg):
                return
            if thread == GENERAL and not self.cfg.get("group_general") and not self.general_mention(msg):
                return
            if not self.addressed(thread, msg):
                return
        else:
            if not msg or msg["chat"]["type"] != "private" or "from" not in msg:
                return
            uid = msg["from"]["id"]
            if self.owner is None:
                self.owner = uid
                self.store.set_owner(uid)
                log.info("owner set: user id %s", uid)
            if uid != self.owner:
                return
            thread = msg.get("message_thread_id") or GENERAL
        chat = msg["chat"]["id"]
        msg["_rx"] = time.time()  # timing: Telegram date -> received -> claude spawned
        self.note_topic(chat, thread, msg)
        if msg.get("forum_topic_created") or msg.get("forum_topic_edited"):
            return
        if chat < 0 and any(k in msg for k in GROUP_SERVICE):
            return  # joins, pins, title changes...: no prompt, and in General they would open a topic
        text = msg.get("text") or ""
        if self.dls and self.locked_out(chat, thread, msg, text):
            return
        if text.startswith("/") and not is_bot(msg):  # a peer bot's /cmd@us is a prompt, never a bridge command
            rt = msg.get("reply_to_message") or {}
            if (thread != GENERAL and rt.get("message_id") == thread
                    and (rt.get("forum_topic_created") or {}).get("is_name_implicit")):
                # a command typed in All messages: the client wrapped it in a new topic - undo that
                self.quiet("deleteForumTopic", chat_id=chat, message_thread_id=thread)
                self.forget(self.key(chat, thread), "command sent in All messages")
                thread = GENERAL
            return self.command(chat, thread, msg, text)
        self.react(chat, msg["message_id"], "👀")
        self.collect(chat, thread, msg)

    def admits(self, chat: dict, msg: dict) -> bool:
        """Group mode: only the configured group, only allowed_users (no bots, channels, anonymous admins).
        Anything else is ignored silently; one log line per source per IGNORED_LOG."""
        frm = msg.get("from") or {}
        if self.bot_id and frm.get("id") == self.bot_id:
            return False  # own message (e.g. the service message of a topic spawn created): not a stranger
        if chat.get("id") != self.group:
            why, src = f"chat {chat.get('id')} ({chat.get('type')}) is not the configured group", f"chat {chat.get('id')}"
        elif msg.get("sender_chat"):
            sc = msg["sender_chat"].get("id")
            why = ("anonymous admin (sent as the group): post as yourself" if sc == self.group
                   else f"sent on behalf of chat {sc}")
            src = f"sender_chat {sc}"
        elif frm.get("is_bot"):
            if self.peer_ok(msg):
                return True
            why, src = self.peer_why(frm)
        elif not frm or frm.get("id") not in self.allowed:
            why, src = f"user {frm.get('id')} is not in allowed_users", f"user {frm.get('id')}"
        else:
            return True
        now = time.monotonic()
        if now - self.ignored.get(src, -IGNORED_LOG) >= IGNORED_LOG:
            self.ignored[src] = now
            log.info("ignored: %s", why)
        return False

    def owner_admits(self, chat: dict, msg: dict) -> bool:
        """Private mode, a group message: only a configured owner group, only the owner (no anonymous admin, no
        bots). Anything else is ignored silently; one log line per source per IGNORED_LOG."""
        frm = msg.get("from") or {}
        if self.bot_id and frm.get("id") == self.bot_id:
            return False  # own message (the service message of a topic spawn created)
        cid = chat.get("id")
        if cid not in self.group_chats:
            why, src = (f"chat {cid} ({chat.get('type')}, {chat.get('title')!r}) is not in owner_groups"
                        + (" (forum)" if chat.get("is_forum") else "")), f"chat {cid}"
        elif msg.get("sender_chat"):
            why, src = f"sent on behalf of chat {msg['sender_chat'].get('id')}: post as yourself", f"sender_chat {cid}"
        elif frm.get("is_bot"):
            if self.peer_ok(msg):
                return True
            why, src = self.peer_why(frm)
        elif self.owner is None or frm.get("id") != self.owner:
            why, src = f"user {frm.get('id')} in owner group {cid} is not the owner", f"user {frm.get('id')}"
        else:
            return True
        now = time.monotonic()
        if now - self.ignored.get(src, -IGNORED_LOG) >= IGNORED_LOG:
            self.ignored[src] = now
            log.info("ignored: %s", why)
        return False

    def spoke(self, chat, thread, uid, ours):
        """Who spoke last in a group topic (addressed() reads it). Private chat: nothing to track."""
        if chat is None or chat >= 0 or uid is None:
            return
        k = self.key(chat, thread or GENERAL)
        self.talk[k] = (self.talk.get(k, []) + [(uid, ours)])[-TALK_KEEP:]

    def overheard(self, msg, thread):
        """A group message we don't take (a person or bot we don't answer): still a speaker, so a bare answer to it
        is not for us."""
        uid = (msg.get("from") or {}).get("id")
        if uid != self.bot_id and (msg.get("chat") or {}).get("id") in self.group_chats | {self.group}:
            self.spoke(msg["chat"]["id"], thread, uid, False)

    def addressed(self, thread, msg) -> bool:
        """A group message we admitted: is it for us? A person may be talking to someone else here (another bot,
        another person). Explicit signals first (general.addressee: mention, reply); a bare message answers whoever
        spoke last in the topic - us, someone else, or the sender's own previous message (keeps its verdict).
        Nobody seen yet (fresh start): ours. Peer bots and commands are already addressed."""
        chat, uid = msg["chat"]["id"], (msg.get("from") or {}).get("id")
        cmd = (msg.get("text") or "").startswith("/")
        to = "us" if is_bot(msg) or cmd or msg.get("_mention") else \
            general.addressee(msg, self.username, self.bot_id, thread)
        if to is None:
            last = (self.talk.get(self.key(chat, thread)) or [None])[-1]
            ours = last is None or last[0] == self.bot_id or (last[0] == uid and last[1])
        else:
            ours = to == "us"
        self.spoke(chat, thread, uid, ours)
        if not ours:
            log.info("topic %s: message %s from %s is for someone else, not answering", self.key(chat, thread),
                     msg.get("message_id"), uid)
        return ours

    def peer_ok(self, msg: dict) -> bool:
        """A bot's group message: heard only from allowed_bots and only when it addresses us (reply to our message,
        @username, /cmd@username, text mention)."""
        return ((msg.get("from") or {}).get("id") in self.peers
                and general.mentions(msg, self.username, self.bot_id))

    def peer_why(self, frm: dict):
        bid = frm.get("id")
        if bid in self.peers:
            return f"bot {bid} (@{frm.get('username')}): not addressed to us (reply / @mention / /cmd@us)", f"peer {bid}"
        return f"bot {bid} (@{frm.get('username')}) is not in allowed_bots", f"user {bid}"

    def bot_gate(self, chat, thread, msg) -> bool:
        """Loop guard for admitted peer bots: a human message in a topic resets its count; more than bot_turns_max
        bot messages in a row there are dropped, with one note at the first drop. In memory: a restart resets."""
        k = self.key(chat, thread)
        if not is_bot(msg):
            self.bot_turns.pop(k, None)
            return True
        n = self.bot_turns[k] = self.bot_turns.get(k, 0) + 1
        if not self.bot_cap or n <= self.bot_cap:
            return True
        if n == self.bot_cap + 1:
            log.warning("topic %s: %d peer-bot messages in a row, not answering bots there until a human writes",
                        k, self.bot_cap)
            self.quiet("sendMessage", chat_id=chat, message_thread_id=thread or None,
                       text=self.s("bot_loop", n=self.bot_cap))
        return False

    def general_ok(self, chat: dict) -> bool:
        """A group's General topic is ignored (messages and commands alike) unless config group_general is true;
        one log line per chat per IGNORED_LOG. The private chat is never routed here."""
        if self.cfg.get("group_general"):
            return True
        now, src = time.monotonic(), f"general {chat.get('id')}"
        if now - self.ignored.get(src, -IGNORED_LOG) >= IGNORED_LOG:
            self.ignored[src] = now
            log.info("ignored: General topic of chat %s (config group_general: false; a mention of the bot opens "
                     "a topic)", chat.get("id"))
        return False

    def general_mention(self, msg: dict) -> bool:
        """General while ignored, sender already admitted: a mention of the bot (or a reply to its message, or a
        bare follow-up right after its answer - `follows_us`) goes on - marked `_mention`, with the buffered General messages before it as `_context` - and opens a topic at
        flush. Anything else is buffered (no commands, no service messages) and dropped."""
        chat = msg["chat"]["id"]
        if msg.get("forum_topic_created") or msg.get("forum_topic_edited") or any(k in msg for k in GROUP_SERVICE):
            return False
        if (msg.get("text") or "").startswith("/") and not is_bot(msg):
            return self.general_ok(msg["chat"])
        album = msg.get("media_group_id")
        if album and album in self.mention_albums:
            return True  # the rest of a mention's album: same burst, same topic
        if not general.mentions(msg, self.username, self.bot_id) and not self.follows_us(chat, msg):
            self.general.add(chat, msg)
            self.spoke(chat, GENERAL, (msg.get("from") or {}).get("id"), False)
            return self.general_ok(msg["chat"])
        msg["_mention"] = True
        msg["_context"] = general.render(self.general.recent(chat))
        self.general.add(chat, msg)
        if album:
            self.mention_albums = (self.mention_albums + [album])[-20:]
        log.info("General mention in chat %s (message %s): opening a topic", chat, msg["message_id"])
        return True

    def follows_us(self, chat, msg: dict) -> bool:
        """General while ignored: a person's bare message (no reply to someone else, no mention of anyone) right
        after our answer there - or after their own message that already followed it - answers us, like a reply.
        Anyone else in between (a person, a bot we heard, a tag of another) ends it; nothing seen yet: not ours."""
        if is_bot(msg) or general.addressee(msg, self.username, self.bot_id, GENERAL) is not None:
            return False
        uid = (msg.get("from") or {}).get("id")
        last = (self.talk.get(self.key(chat, GENERAL)) or [None])[-1]
        return last is not None and (last[0] == self.bot_id or (last[0] == uid and last[1]))

    def membership(self, mcm: dict):
        """Added to a group that is not ours -> leave it (it would ignore everything there). Group mode: anything but
        the group. Private mode: owner groups stay; a group the owner added the bot to stays too (logged with its id,
        to put into owner_groups), any other is left."""
        chat = mcm.get("chat") or {}
        status = (mcm.get("new_chat_member") or {}).get("status")
        if chat.get("type") == "private" or status not in ("member", "administrator", "restricted"):
            return
        if self.group is None:
            by = (mcm.get("from") or {}).get("id")
            if chat.get("id") in self.group_chats:
                return
            if self.owner is not None and by == self.owner:
                return log.warning("owner added the bot to chat %s (%s, %r, %s): not in owner_groups yet -> "
                                   "`claude-tg group add <name> %s`", chat.get("id"),
                                   chat.get("type"), chat.get("title"), "forum" if chat.get("is_forum") else
                                   "topics off", chat.get("id"))
        elif chat.get("id") == self.group:
            return
        log.warning("added to chat %s (%s) by user %s: not the configured group, leaving", chat.get("id"),
                    chat.get("type"), (mcm.get("from") or {}).get("id"))
        self.quiet("leaveChat", chat_id=chat["id"])

    def button(self, cq):
        """Inline buttons, authorized like messages (owner / admitted group members). "stop" under the status message:
        stops the current run (queue kept, like the draft stop button). `PREFIX:DATA` with a `callbacks` command:
        callback() redraws the message off the polling thread."""
        msg = cq.get("message") or {}
        mid = msg.get("message_id")
        hit = None
        if self.group is not None:
            ok = self.admits(msg.get("chat") or {}, {"from": cq.get("from")})
        else:
            ok = cq["from"]["id"] == self.owner
        data = cq.get("data") or ""
        if ok and data != "stop" and self.dls and self.dls.gated():
            return self.quiet("answerCallbackQuery", callback_query_id=cq["id"], text=self.s("lock.toast"))
        if ok and data != "stop" and mid and self.callback_cmd(data):
            threading.Thread(target=self.callback, args=(cq,), daemon=True, name="callback").start()
            return
        if ok and data == "stop":
            hit = next((w for w in list(self.workers.values()) if w.st and w.st.id == mid and w.run), None)
            if hit:
                hit.stop(drop_queue=False)
        self.quiet("answerCallbackQuery", callback_query_id=cq["id"], text=self.s("stopped" if hit else "idle"))

    def callback_cmd(self, data):
        """argv for callback_data `PREFIX:DATA` (CALLBACKS + config `callbacks`), its command resolved on PATH; None =
        no such prefix or the command is not installed."""
        prefix, sep, _ = (data or "").partition(":")
        argv = {**CALLBACKS, **(self.cfg.get("callbacks") or {})}.get(prefix) if sep else None
        exe = argv and shutil.which(os.path.expanduser(argv[0]), path=self.env.get("PATH"))
        return [exe, *argv[1:]] if exe else None

    def callback(self, cq):
        """Run `<argv> DATA --chat <chat name>` (CALLBACK_TIMEOUT); its stdout JSON {"text": HTML, "buttons": [rows as
        notify --button]} replaces the message in place, keyboard included. The query is answered after it (the
        spinner stops), with a short toast on failure; "not modified" (same view again) is no failure."""
        msg = cq["message"]
        chat = msg["chat"]["id"]
        argv = self.callback_cmd(cq["data"])
        toast = None
        try:
            r = subprocess.run([*argv, cq["data"].partition(":")[2], "--chat", self.chat_name(chat)], env=self.env,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=CALLBACK_TIMEOUT)
            if r.returncode:
                raise RuntimeError((r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1])
            out = json.loads(r.stdout)
            self.bot.call("editMessageText", chat_id=chat, message_id=msg["message_id"], text=out["text"],
                          parse_mode="HTML", link_preview_options={"is_disabled": True},
                          reply_markup=notify.keyboard(out.get("buttons")))
        except TgError as e:
            if "not modified" not in e.description:
                toast = f"⚠️ {e.description}"
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, RuntimeError,
                notify.NotifyError) as e:
            toast = f"⚠️ {e}"
        if toast:
            log.warning("callback %r: %s", cq["data"], toast)
        self.quiet("answerCallbackQuery", callback_query_id=cq["id"], text=(toast or "")[:200] or None)

    def collect(self, chat, thread, msg):
        """Debounce per topic: every new message restarts the timer; the burst runs once, as one prompt."""
        k = self.key(chat, thread)
        with self.lock:
            msgs = self.bursts.setdefault(k, [])
            msgs.append(msg)
            old = self.timers.pop(k, None)
            if old:
                old.cancel()
            wait = (FORWARD if any(m.get("forward_origin") for m in msgs)
                    else ALBUM if any(m.get("media_group_id") for m in msgs) else BURST)
            t = self.timers[k] = threading.Timer(wait, lambda: self.flush(chat, thread, t))
            t.daemon = True
            t.start()

    def flush(self, chat, thread, timer):
        k = self.key(chat, thread)
        with self.lock:
            if self.timers.get(k) is not timer:  # superseded: fired while a newer message restarted it
                return
            del self.timers[k]
            msgs = self.bursts.pop(k, None)
        if not msgs:
            return
        if thread == GENERAL and not msgs[0].get("_mention"):  # a burst sent in All messages -> one new topic
            thread = self.new_topic(chat, msgs[0])
            if thread is None:
                return
        # a group General mention stays in General: a short-lived session answers it there (notify.general_prompt)
        self.turn_start(chat, thread, msgs)
        self.worker(chat, thread).put(msgs)

    def note_topic(self, chat, thread, msg):
        """Remember topic name and whether Telegram says it is implicit (auto-named)."""
        if thread == GENERAL:
            return
        k = self.key(chat, thread)
        created = msg.get("forum_topic_created") or (msg.get("reply_to_message") or {}).get("forum_topic_created")
        edited = msg.get("forum_topic_edited")
        t = self.store.topic(k)
        if created and t["implicit"] is None:
            log.info("topic %s created: %r implicit=%s", k, created.get("name"), bool(created.get("is_name_implicit")))
            self.store.update(k, title=created.get("name"), implicit=bool(created.get("is_name_implicit")))
        if edited and edited.get("name"):
            self.store.update(k, title=edited["name"], implicit=False)

    def new_topic(self, chat, msg):
        text = msg.get("text") or msg.get("caption") or ""
        if msg.get("_mention"):
            text = general.strip_mention(text, self.username)
        seed = " ".join((text or "New chat").split()[:5])[:40]
        try:
            topic = self.bot.call("createForumTopic", chat_id=chat, name=seed)
        except TgError as e:
            log.warning("createForumTopic: %s", e)
            self.say(chat, None, self.s("write_in_topic"))
            return None
        thread = topic["message_thread_id"]
        self.store.update(self.key(chat, thread), title=seed, implicit=True)
        log.info("topic %s auto-created from All messages", self.key(chat, thread))
        return thread

    def worker(self, chat, thread):
        k = self.key(chat, thread)
        with self.lock:
            w = self.workers.get(k)
            if w is None:
                w = self.workers[k] = Worker(self, chat, thread)
            return w

    def command(self, chat, thread, msg, text):
        cmd, _, arg = text.partition(" ")
        cmd, _, to = cmd[1:].partition("@")
        if to and self.username and to.lower() != self.username.lower():
            return  # /cmd@other_bot in a group: not for us
        cmd = cmd.lower()
        arg = arg.strip()
        if self.dls and cmd == "lock":
            self.dls.lock("/lock from Telegram")
            return self.check_kill()
        if self.dls and (cmd in ("unlock", "enroll") or (cmd == "start" and arg)):
            req = arg[1:] if cmd == "start" and arg.startswith("s") else None
            return self.lock_prompt(chat, thread, req=req if req in self.stepups else None, enroll=cmd == "enroll")
        if cmd in ("start", "help"):
            return self.say(chat, thread, self.s("help"))
        if thread == GENERAL:
            return self.say(chat, None, self.s("in_topic", cmd=cmd))
        k = self.key(chat, thread)
        w = self.workers.get(k)
        t = self.store.topic(k)
        if cmd == "rename":
            if not arg:
                return self.say(chat, thread, self.s("rename_usage"))
            try:
                self.bot.call("editForumTopic", chat_id=chat, message_thread_id=thread, name=arg[:128])
            except TgError as e:
                return self.say(chat, thread, self.s("rename_fail", e=e.description))
            self.store.update(k, title=arg[:128], implicit=False)  # auto-title never overrides it
        elif cmd == "icon":
            self.set_icon(chat, thread, msg["message_id"], arg)
        elif cmd == "delete":
            try:
                self.bot.call("deleteForumTopic", chat_id=chat, message_thread_id=thread)
            except TgError as e:
                if not GONE.search(e.description or ""):
                    return self.say(chat, thread, self.s("delete_fail", e=e.description))
            self.forget(k, "/delete")
        elif cmd == "new":
            self.store.update(k, session_id=None, handoff=None)
            self.say(chat, thread, self.s("new", cwd=t["cwd"]))
        elif cmd == "stop":
            running = bool(w and w.run)
            dropped = w.stop(drop_queue=True) if running else 0
            self.say(chat, thread, self.s("stopped_n", n=dropped) if dropped else
                     self.s("stopped") if running else self.s("idle"))
        elif cmd == "status":
            run = (self.s("yes" if w and w.run else "no") + (self.s("bg", n=w.bg) if w and w.run and w.bg else "")
                   + (self.s("queued", n=w.q.qsize()) if w and w.q.qsize() else ""))
            self.say(chat, thread, self.s("status", sid=t["session_id"] or self.s("new_next"), cwd=t["cwd"], run=run,
                                          title=t["title"] or "?", verbose=self.s("yes" if self.detailed(k) else "no")))
        elif cmd == "verbose":
            on = {"on": True, "off": False}.get(arg.lower(), not self.detailed(k))
            self.store.update(k, verbose=on)
            self.say(chat, thread, self.s("verbose_on" if on else "verbose_off"))
        elif cmd == "quiet":
            on = {"on": True, "off": False}.get(arg.lower(), not self.hushed(k))
            self.store.update(k, quiet=on)
            self.say(chat, thread, self.s("quiet_on" if on else "quiet_off"))
        elif cmd == "cd":
            if not arg:
                return self.say(chat, thread, self.s("cd_show", cwd=t["cwd"]))
            path = Path(os.path.expanduser(arg))
            if not path.is_absolute():
                path = Path(t["cwd"]) / path
            path = path.resolve()
            if not path.is_dir():
                return self.say(chat, thread, self.s("cd_bad", path=path))
            self.store.update(k, cwd=str(path), session_id=None, handoff=None)
            self.say(chat, thread, self.s("cd_ok", path=path))
        else:
            self.worker(chat, thread).put([msg])  # unknown /command: let Claude see it

    def set_icon(self, chat, thread, mid, arg):
        """/icon <emoji> | off. Only getForumTopicIconStickers emojis are allowed; no arg = list them."""
        try:
            icons = {x["emoji"].rstrip("\ufe0f"): x["custom_emoji_id"] for x in self.bot.call("getForumTopicIconStickers")}
        except TgError as e:
            return self.say(chat, thread, self.s("icon_fail", e=e.description))
        if not arg:
            return self.say(chat, thread, self.s("icon_usage", icons=" ".join(icons)))
        cid = "" if arg.lower() in ("off", "none", "-") else icons.get(arg.rstrip("\ufe0f"))
        if cid is None:
            return self.say(chat, thread, self.s("icon_bad", icons=" ".join(icons)))
        try:
            self.bot.call("editForumTopic", chat_id=chat, message_thread_id=thread, icon_custom_emoji_id=cid)
        except TgError as e:
            if "not modified" not in e.description:
                return self.say(chat, thread, self.s("icon_fail", e=e.description))
        self.store.update(self.key(chat, thread), icon=cid or None)  # base icon: `claude-tg topic-icon base` restores it
        self.react(chat, mid, "👌")

    # ---------- device lock (devicelock.py; docs/devicelock.md) ----------
    def locked_out(self, chat, thread, msg, text) -> bool:
        """Locked: Telegram input never reaches claude. Dropped, not held: a message an attacker sent while locked
        must not run once the owner unlocks. Lock commands pass; anything else gets the unlock button. Pending (no
        device enrolled) = open, unless held by a new login (State.gated)."""
        if not self.dls.gated():
            return False
        cmd = text[1:].partition(" ")[0].partition("@")[0].lower() if text.startswith("/") else None
        if cmd in LOCK_FREE and not is_bot(msg):
            return False
        log.info("device lock: locked, dropped message %s in topic %s", msg.get("message_id"), self.key(chat, thread))
        if is_bot(msg):
            return True
        k = self.key(chat, thread)
        if time.monotonic() - self.lock_said.get(k, -LOCK_PROMPT_EVERY) >= LOCK_PROMPT_EVERY:
            self.lock_said[k] = time.monotonic()
            self.lock_prompt(chat, thread)
        return True

    def lock_url(self, chat, req=None):
        """Button for the Face ID Mini App: web_app in the private chat; groups can't open web_app buttons, so a deep
        link into the private chat (/start unlock | s<req>) that answers with the web_app button."""
        if chat > 0:
            url = (self.dl.get("url") or "").rstrip("/") + "/" + (f"?req={req}" if req else "")
            return {"text": self.s("lock.btn"), "web_app": {"url": url}}
        return {"text": self.s("lock.btn_dm"), "url": f"https://t.me/{self.username}?start={'s' + req if req else 'unlock'}"}

    def lock_prompt(self, chat, thread, req=None, what=None, enroll=False):
        st = self.dls.read()
        pending = devicelock.State.pending(st)
        if not req and pending and not st.get("hold"):
            return self.offer_enroll(chat, thread)
        if not req and pending:
            return self.say_lock(chat, thread, self.s("lock.held", why=html.escape(st.get("hold") or "?")))
        if enroll:
            return self.say_lock(chat, thread, self.s("lock.added"))
        if req:
            text = self.s("lock.stepup", what=what or self.stepups[req].get("what") or "?")
        elif st.get("unlocked_until", 0) > time.time():
            text = self.s("lock.open", until=time.strftime("%H:%M", time.localtime(st["unlocked_until"])))
        else:
            text = self.s("lock.locked", why=st.get("reason") or self.s("lock.why_default"))
        if not self.dl.get("url"):
            text += "\n\n⚠️ config device_lock.url is not set"
        try:
            sent = self.bot.call("sendMessage", chat_id=chat, message_thread_id=thread or None, text=text,
                                 reply_markup={"inline_keyboard": [[self.lock_url(chat, req)]]})
        except TgError as e:
            return log.warning("device lock: button not sent: %s", e)
        if req and chat > 0:
            self.stepups[req]["mids"].append((chat, sent.get("message_id")))
        elif not req:
            self.lock_msgs = (self.lock_msgs + [(chat, sent.get("message_id"))])[-20:]

    def say_lock(self, chat, thread, text):
        try:
            self.bot.call("sendMessage", chat_id=chat, message_thread_id=thread or None, text=text, parse_mode="HTML")
        except TgError as e:
            log.warning("device lock: message not sent: %s", e)

    def offer_enroll(self, chat=None, thread=None, auto=False):
        """Pending (no device enrolled, not held): a fresh one-time code + the Mini App button, to the owner's private
        chat only. auto (start, reset): skipped while a code is still open. watch_only: never a code. State.new_code(telegram=True) refuses once
        a device is enrolled or while held, so a code never reaches Telegram then."""
        if self.dl.get("watch_only"):  # no Face ID wanted: silent at start, /unlock explains the host-only unlock
            return None if auto else self.say_lock(chat, thread, self.s("lock.watch_only"))
        if not self.owner:
            return log.info("device lock: pending, owner unknown yet: enrollment code on /unlock")
        owner = int(self.owner)
        if auto and self.dls.code_open():
            return
        try:
            code = self.dls.new_code(telegram=True)
        except devicelock.Denied as e:
            return log.info("device lock: no Telegram code: %s", e)
        try:
            sent = self.bot.call("sendMessage", chat_id=owner, parse_mode="HTML",
                                 text=self.s("lock.enroll", code=f"{code[:4]}-{code[4:]}"),
                                 reply_markup={"inline_keyboard": [[self.lock_url(owner)]]})
        except TgError as e:
            return log.warning("device lock: enrollment code not sent: %s", e)
        self.lock_msgs = (self.lock_msgs + [(owner, sent.get("message_id"))])[-20:]  # code edited away on enroll
        log.warning("device lock: pending (no device enrolled): enrollment code sent to the owner chat (%s)",
                    "auto" if auto else "on request")
        if chat is not None and chat != owner:
            self.say_lock(chat, thread, self.s("lock.enroll_dm"))

    def stepup_request(self, chat, thread, what):
        """Inbox op `stepup` (the PreToolUse hook denied a call): post the Face ID button in that topic, one per topic
        per minute; approval sends the topic a hidden retry prompt (on_auth)."""
        now = time.time()
        self.stepups = {r: x for r, x in self.stepups.items() if now - x["at"] < 900}
        if any(x["chat"] == chat and x["thread"] == thread and now - x["at"] < 60 for x in self.stepups.values()):
            return
        req = os.urandom(4).hex()
        self.stepups[req] = {"chat": chat, "thread": thread, "what": what, "at": now, "mids": []}
        log.info("device lock: step-up requested in topic %s: %s", self.key(chat, thread), what[:120])
        self.lock_prompt(chat, thread, req=req, what=what)

    def on_auth(self, req):
        """Face ID accepted (Web thread): retire the unlock buttons; a step-up request gets its retry prompt."""
        until = time.strftime("%H:%M", time.localtime(self.dls.read().get("unlocked_until", 0)))
        msgs, self.lock_msgs = self.lock_msgs, []
        for chat, mid in msgs:
            self.quiet("editMessageText", chat_id=chat, message_id=mid, text=self.s("lock.unlocked", until=until))
        x = self.stepups.pop(req, None) if req else None
        if x:
            for chat, mid in x["mids"]:
                self.quiet("editMessageText", chat_id=chat, message_id=mid, text=self.s("lock.approved"))
            self.worker(x["chat"], x["thread"]).put([inbox.hidden_msg(x["chat"], x["thread"], STEPUP_RETRY)])

    def check_kill(self):
        """A hard lock (CLI, kill switch page, /lock, new Telegram login) bumps kill_seq: stop every run, drop queues,
        tell the owner. A lock that just expired stops nothing."""
        st = self.dls.read()
        seq = st.get("kill_seq", 0)
        if self.kill_seen is None or seq <= self.kill_seen:
            self.kill_seen = seq if self.kill_seen is None else self.kill_seen
            return
        self.kill_seen = seq
        busy = [w for w in list(self.workers.values()) if w.run or w.q.qsize()]
        for w in busy:
            w.stop(drop_queue=True)
        log.warning("device lock: hard lock (%s), %d topic(s) stopped", st.get("reason"), len(busy))
        if self.owner and devicelock.State.pending(st):  # nothing to unlock with: say what holds, if anything
            text = (self.s("lock.held", why=html.escape(st["hold"])) if st.get("hold") else
                    self.s("lock.killed_pending", why=html.escape(st.get("reason") or "?"), n=len(busy)))
            self.quiet("sendMessage", chat_id=self.owner, text=text, parse_mode="HTML")
        elif self.owner:
            self.quiet("sendMessage", chat_id=self.owner, text=self.s("lock.killed", why=st.get("reason") or "?",
                                                                       n=len(busy)),
                       reply_markup={"inline_keyboard": [[self.lock_url(int(self.owner))]]})

    def check_pending(self):
        """Became pending (start, `lock devices --reset`): offer a Telegram enrollment code once."""
        pending = devicelock.State.pending(self.dls.read())
        if pending and not self.was_pending:
            self.offer_enroll(auto=True)
        self.was_pending = pending

    def _lock_loop(self, every=2.0):
        while not self.stopping:
            try:
                self.check_kill()
                self.check_pending()
            except Exception:
                log.exception("device lock loop")
            time.sleep(every)

    def alert(self, subject, body):
        """New login / watcher trouble: Telegram (notify topic `security`) AND mail (an attacker can delete chats)."""
        try:
            notify.send(self.bot, self.cfg, f"🚨 {subject}\n\n{body}", topic="security")
        except Exception as e:  # noqa: BLE001 - the mail still goes
            log.warning("device lock: alert notify failed: %s", e)
        devicelock.email(self.dl.get("alert_email"), f"claude-tg: {subject}", body)

    def watch_once(self):
        """One look at the account's Telegram sessions: a new one locks + alerts; lost auth locks + alerts once;
        other failures alert once after 10 min."""
        now = time.time()
        try:
            rows = devicelock.tg_sessions(self.dl.get("watch_account") or "")
        except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as e:
            code = e.args[0] if isinstance(e, RuntimeError) else 1
            why = (e.args[1] if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}")[:300]

            def f(st):
                s = st.setdefault("sessions", {})
                first = not s.get("fail_since")
                s.update(error=why, fail_since=s.get("fail_since") or now)
                alerted, s["alerted"] = s.get("alerted"), s.get("alerted") or (code == 2 or now - s["fail_since"] > 600)
                return first, not alerted and s["alerted"]
            first, fire = self.dls.update(f)
            if first:
                log.warning("device lock: session watcher failed (exit %s): %s", code, why)
            if fire:
                if code == 2:
                    self.dls.lock("Telegram session watcher lost its login (session revoked?)", evidence=True)
                self.alert("session watcher " + ("lost its Telegram login - bot locked" if code == 2 else "failing"),
                           f"tg-cli sessions: {why}\nIf you did not log tg-cli out: someone may have terminated "
                           f"other sessions. Check Telegram -> Settings -> Devices.")
            return
        self.dls.update(lambda st: (st.get("sessions") or {}).pop("alerted", None))
        new = self.dls.observe(rows, now)
        if new:
            lines = "\n".join("• " + devicelock.describe(r) for r in new)
            self.dls.lock("new Telegram login", evidence=True)
            log.warning("device lock: new Telegram session(s), locked: %s", lines)
            self.alert("new Telegram login - bot locked", f"{lines}\n\nNot you: Telegram -> Settings -> Devices -> "
                       f"terminate it. Yours: unlock with Face ID and tap \"trust\" (or `claude-tg lock trust`).")

    def _watch_loop(self):
        every = max(10, int(self.dl.get("watch_interval") or 30))
        while not self.stopping:
            try:
                self.watch_once()
            except Exception:
                log.exception("device lock watcher")
            time.sleep(every)

    def start_lock(self):
        try:
            devicelock.Web(self.dl, self.dl_secret, lambda: self.owner, self.on_auth, self.check_kill).start()
        except OSError as e:  # the bot stays locked; `claude-tg lock unlock` on the host still works
            log.error("device lock: Mini App server not started on port %s: %s", self.dl.get("port"), e)
        self.check_kill()
        threading.Thread(target=self._lock_loop, daemon=True, name="devicelock").start()
        if self.dl.get("watch_account") is not None and self.dl.get("watch_account") != "":
            threading.Thread(target=self._watch_loop, daemon=True, name="session-watch").start()
        st = self.dls.read()
        log.info("device lock: on (%s)", ("pending, held: " + st["hold"] if st.get("hold") else "pending: no device "
                 "enrolled, not blocking") if devicelock.State.pending(st) else
                 "locked" if self.dls.locked() else "unlocked")

    # ---------- restart safety ----------
    def restore(self):
        """Re-run requests a previous process accepted but did not finish (restart, crash)."""
        for key, e in sorted(self.store.pending().items(), key=lambda kv: ((kv[1].get("msgs") or [{}])[-1].get("date", 0),
                                                                        int(kv[0].rpartition(":")[2]))):
            msgs, chat, thread = e["msgs"], e["chat"], e["thread"]
            mid = msgs[-1]["message_id"]
            seen = inbox.real(mid)  # a hidden prompt (send --hidden) stays hidden: no notice about it either
            reply = {"reply_parameters": {"message_id": mid, "allow_sending_without_reply": True}}
            if time.time() - msgs[-1].get("date", 0) > RERUN_MAX_AGE:
                self.store.unpend(key)
                self.react(chat, mid, "💔")
                if seen:
                    self.quiet("sendMessage", chat_id=chat, message_thread_id=thread or None, **reply,
                               text=self.s("restart_resend"))
                continue
            if e.get("started"):
                msgs[-1]["_restarted"] = True
                if seen:
                    self.quiet("sendMessage", chat_id=chat, message_thread_id=thread or None, **reply,
                               text=self.s("restart_rerun"))
            log.info("restoring unfinished request %s in topic %s (started: %s)", key, thread, bool(e.get("started")))
            self.worker(chat, thread).put(msgs)

    def shutdown(self, grace=8.0):
        """SIGTERM: stop claude runs, keep their requests pending for the next start."""
        self.stopping = True
        busy = [w for w in list(self.workers.values()) if w.run]
        for w in busy:
            w.run.stop()
        end = time.monotonic() + grace
        while time.monotonic() < end and any(w.run for w in busy):
            time.sleep(0.2)
        log.info("shutdown: %d run(s) interrupted, will re-run on start", len(busy))

    # ---------- scripts: claude-tg spawn / send ----------
    def drain_inbox(self):
        """Run the prompts scripts queued in STATE_DIR/inbox/ (inbox.py), oldest first; a bad file -> inbox/bad/."""
        for path, item in inbox.pending_files():
            try:
                thread = inbox.apply(self, item)
                if item.get("op") == "prompt":  # forget / settings log themselves
                    log.info("inbox: prompt %s queued for topic %s", item.get("msg", {}).get("message_id"), thread)
            except Exception:
                log.exception("inbox: %s failed", path.name)
                bad = path.parent / "bad"
                bad.mkdir(exist_ok=True)
                os.replace(path, bad / path.name)
                continue
            path.unlink(missing_ok=True)

    def _inbox_loop(self, every=1.0):
        while not self.stopping:
            try:
                self.drain_inbox()
            except Exception:
                log.exception("inbox loop")
            time.sleep(every)

    # ---------- cache handoff ----------
    def topic_chat(self, key):
        """(chat, thread) of a state.json topic key: `<chat>:<thread>` in an owner group, else the home chat."""
        chat, _, thread = str(key).rpartition(":")
        return (int(chat) if chat else (self.group or self.owner)), int(thread)

    def busy(self, key) -> bool:
        """A topic with anything in flight: a run, a queued or pending request, a message burst still collecting."""
        with self.lock:
            w = self.workers.get(key)
            if key in self.bursts or (w and (w.run or w.saving or not w.q.empty())):
                return True
        return any(str(e.get("topic", e.get("thread"))) == str(key) for e in self.store.pending().values())

    def sweep(self, now=None):
        """One pass: every idle topic whose cache is about to expire saves its state (Worker.save)."""
        now = now or time.time()
        if self.dl and self.dls.gated():  # device lock: nothing new runs while locked
            return
        for key in self.store.topic_keys():
            t = self.store.topic(key)
            if str(key).rpartition(":")[2] == str(GENERAL) or not handoff_due(t, now, self.handoff) or self.busy(key):
                continue
            chat, thread = self.topic_chat(key)
            if chat is None or (":" in str(key) and chat not in self.group_chats):  # owner group since removed
                continue
            log.info("topic %s: idle %.0f min, context %s tokens: saving to a progress doc", key,
                     (now - t["last_result"]) / 60, t.get("ctx"))
            self.worker(chat, thread).save()

    def _handoff_loop(self):
        while not self.stopping:
            time.sleep(HANDOFF_EVERY)
            try:
                self.sweep()
            except Exception:
                log.exception("handoff sweep")

    # ---------- main loop ----------
    def serve(self):
        me = self.bot.call("getMe")
        self.username = me.get("username")
        self.bot_id = me.get("id")
        if self.group is not None:
            log.info("bot @%s up; group mode: chat %s, allowed users %s", self.username, self.group,
                     sorted(self.allowed) or "none (fail closed: set allowed_users)")
        else:
            log.info("bot @%s up; topics enabled: %s; owner: %s; owner groups: %s", self.username,
                     me.get("has_topics_enabled"), self.owner or "first private-chat user",
                     ", ".join(f"{n} {c}" for n, c in self.groups.items()) or "none")
            if not me.get("has_topics_enabled"):
                log.warning("Threaded Mode is off: enable it in @BotFather (Bot Settings -> Threads)")
        self.quiet("setMyCommands", commands=[{"command": c, "description": self.s("cmd." + c)} for c in COMMANDS])
        if self.dl:
            self.start_lock()
        self.restore()
        threading.Thread(target=self._inbox_loop, daemon=True, name="inbox").start()
        if self.handoff:
            threading.Thread(target=self._handoff_loop, daemon=True, name="handoff").start()
        offset = None
        kinds = ["message", "stopped_message_generation", "callback_query", "my_chat_member"]  # + leave (membership)
        while True:
            try:
                ups = self.bot.call("getUpdates", _timeout=65, offset=offset, timeout=50, allowed_updates=kinds)
            except TgError as e:
                if e.code == 409:
                    log.error("another poller uses this token (409); retrying in 30 s")
                    time.sleep(30)
                else:
                    log.warning("getUpdates: %s", e)
                    time.sleep(3)
                continue
            for u in ups:
                offset = u["update_id"] + 1
                try:
                    self.handle(u)
                except Exception:
                    log.exception("update %s failed", u.get("update_id"))


def reply_context(msg, thread):
    """The message being replied to (a bot answer, a `claude-tg notify` notification, a group member's message),
    quoted for claude: without it "not that one" has no referent. Replies to the topic root (the client's
    default) add nothing."""
    rt = msg.get("reply_to_message") or {}
    text = rt.get("text") or rt.get("caption")
    if not text or rt.get("message_id") == thread:
        return None
    quote = (msg.get("quote") or {}).get("text")  # only a part of it was quoted
    f = rt.get("from") or {}
    who = "this bot message" if f.get("is_bot") else "this message" + (
        " " + sender(rt)[1:-1].replace("From:", "from") if sender(rt) else "")
    return f"[Replying to {who}:]\n" + (quote or text)[:4000] + "\n[Reply:]"


def is_bot(msg) -> bool:
    return bool((msg.get("from") or {}).get("is_bot"))


def sender(msg):
    """`[From: Name (@user, id N)]` for a real group member's message; None for a script's synthetic one.
    A peer bot's: `[From bot: ...]` + how to address it."""
    f = msg.get("from") or {}
    name = " ".join(x for x in (f.get("first_name"), f.get("last_name")) if x)
    if not (name or f.get("username")):
        return None
    bits = ([f"@{f['username']}"] if name and f.get("username") else []) + [f"id {f.get('id')}"]
    who = f"{name or '@' + f['username']} ({', '.join(bits)})"
    if f.get("is_bot"):
        at = f"@{f['username']}" if f.get("username") else "its name"
        return (f"[From bot: {who} - another AI bot, not a person. Your answer goes to it as a reply to its "
                f"message; address it as {at}.]")
    return f"[From: {who}]"


def mention_target(msgs):
    """Id of the last General mention of a batch: the General session's answer replies to it."""
    ids = [m["message_id"] for m in msgs if m.get("_mention")]
    return ids[-1] if ids else None


def bot_target(msgs, thread):
    """Id of the last peer-bot message of a batch posted in this topic (a General mention lives elsewhere), else None."""
    ids = [m["message_id"] for m in msgs if is_bot(m) and not m.get("_mention")
           and (m.get("message_thread_id") if m.get("is_topic_message") else None) == thread]
    return ids[-1] if ids else None


class Batch:
    """Messages that became one prompt (a debounced burst)."""

    def __init__(self, msgs, prompt):
        self.msgs, self.prompt, self.key = msgs, prompt, msgs[-1]["message_id"]


class Worker:
    """One topic, one `claude -p` process at a time. A message sent while that process takes input goes into
    it at once (stdin user line): claude answers it in its own turn, or inside the running one. Otherwise it
    queues for the next process. One process = many `result`s; each one answers the messages claude took in
    since the previous one."""
    reply_to = None  # a peer bot's message claude took in: the next answer replies to it (bot_target)

    def __init__(self, bridge: Bridge, chat: int, thread: int):
        self.b, self.chat, self.thread = bridge, chat, thread
        self.q = queue.Queue()
        self.run = None
        self.draft_id = None
        self.closed = self.stopped = self.renamed = False
        self.keys = []  # pending keys handled by the current process
        self.lock = threading.Lock()  # run input state below + the decision to close stdin
        self.inj = threading.Lock()   # injected prompts are built one at a time: message order holds
        self.sent, self.seen = {}, []  # uuid -> Batch written to stdin / batches claude took in since the last result
        self.preparing = self.bg = 0  # injected batches still being built / background tasks running
        self.idle = False  # a turn ended (result) and no new one started
        self.ticks = 0  # session/user/result events of the current process (expect_turn fallback)
        self.ilock = threading.Lock()  # post_interim runs from the event loop and the status ticker
        self.interim = self.posted = ""  # ended text block not yet posted / last posted one
        self.stream_id = self.st = self.typing = None
        self.last_draft = 0.0
        self.denials = set()  # tools denied by the permission mode this turn (one status line each)
        self.tripped = self.noticed = False  # leak filter: block's drafts suppressed / notice posted this turn
        self.saving = False  # a cache-handoff save is queued or running: messages wait for the fresh session
        self.silent = False  # the current process is that save: nothing shows in the topic
        threading.Thread(target=self._loop, daemon=True, name=f"topic-{thread}").start()

    @property
    def key(self) -> str:
        """state.json topic key (config.topic_key)."""
        return self.b.key(self.chat, self.thread)

    def close(self):
        """Topic deleted: stop the run, drop the queue, end the thread."""
        self.closed = True
        self.stop(drop_queue=True)
        self.q.put(None)

    def pk(self, mid) -> str:
        """Pending-request key: the message id; in an owner group `chat:mid` (message ids are per chat)."""
        return self.b.key(self.chat, mid)

    def put(self, msgs):
        self.b.store.pend(self.pk(msgs[-1]["message_id"]), thread=self.thread, chat=self.chat, topic=self.key,
                          msgs=msgs, started=False)
        with self.lock:
            live = bool(self.run and self.run.open) and not self.closed and not self.saving
            if live:
                self.preparing += 1  # holds stdin open until the prompt is built (voice, downloads)
        if live:
            threading.Thread(target=self.inject, args=(msgs,), daemon=True, name=f"inject-{self.thread}").start()
        else:
            self.q.put(msgs)

    def stop(self, drop_queue: bool) -> int:
        dropped = 0
        while drop_queue:
            try:
                msgs = self.q.get_nowait()
                if msgs is None:
                    continue
                for m in msgs:
                    self.b.react(self.chat, m["message_id"], None)
                self.b.store.unpend(self.pk(msgs[-1]["message_id"]))
                dropped += 1
            except queue.Empty:
                break
        if self.run:
            self.run.stop()
        return dropped

    def _loop(self):
        while True:
            msgs = self.q.get()
            if msgs is None or self.closed:
                return
            if msgs[-1].get("_save"):
                self.saved()
                continue
            with self.lock:
                self.keys = [self.pk(msgs[-1]["message_id"])]
            self.b.store.pend(self.keys[0], started=True)
            try:
                self.process(msgs)
            except Exception as e:
                if self.closed or self.b.stopping:
                    continue
                log.exception("topic %s failed", self.thread)
                self.b.react(self.chat, msgs[-1]["message_id"], "💔")
                self.b.fail(self.chat, self.thread, self.b.s("why.bridge"),
                            f"{type(e).__name__}: {self.b.bot.redact(str(e))[:300]}")
            finally:
                with self.lock:
                    self.run, keys = None, self.keys
                self.draft_id = None
                if not self.b.stopping:  # answered ones are gone already; a cut run keeps the rest for restore()
                    for k in keys:
                        self.b.store.unpend(k)

    # ---------- cache handoff ----------
    def save(self):
        """Bridge.sweep: queue a silent save turn (nothing pending, no restore after a restart)."""
        with self.lock:
            if self.saving or self.closed:
                return
            self.saving = True
        self.q.put([{"_save": True}])

    def saved(self):
        """The save turn: the session writes its progress doc; its path becomes the next session's handoff.
        Messages that arrived meanwhile wait in the queue (never injected into this run) for that fresh session."""
        b = self.b
        try:
            t = b.store.topic(self.key)
            if not handoff_due(t, time.time(), b.handoff):  # a message came first: the session lives on
                return
            self.silent = True
            self.execute([Batch([{"message_id": 0}], SAVE_PROMPT)])
        except Exception:
            log.exception("topic %s: handoff save failed", self.key)
        finally:
            self.silent = False
            with self.lock:
                self.run, self.keys, self.saving = None, [], False

    def handed(self, ev):
        """The save turn's result: a named, existing doc -> the session is closed (the next message starts fresh
        with the doc); else it stays as is (handoff_failed: no retry until its next answer). An API error (e.g. a
        usage limit) leaves the unanswered save prompt in the transcript: save_orphan notes it on the next run."""
        b, t = self.b, self.b.store.topic(self.key)
        path = None if ev.is_error else doc_path(ev.text)
        if not path:
            log.warning("topic %s: handoff save %s (%s): session kept", self.key,
                        "failed" if ev.is_error else "named no doc", ev.text.strip()[-200:])
            return b.store.update(self.key, handoff_failed=t["last_result"],
                                  **({"save_orphan": t["session_id"]} if ev.is_error else {}))
        b.store.update(self.key, session_id=None, handoff=path, prev_session=t["session_id"], handoff_at=time.time())
        log.info("topic %s: session %s handed off to %s", self.key, t["session_id"], path)

    # ---------- prompts ----------
    def prompt(self, msgs):
        b, parts, files = self.b, [], []
        folder = config.STATE_DIR / "files" / self.key
        notes = []
        who = None
        for m in msgs:
            if m.get("_context"):  # a General mention: what was said there before it, delimited
                parts.append(m["_context"])
            tag = sender(m) if b.group is not None or is_bot(m) else None
            if tag and tag != who:  # group mode: several people share the session - say who writes
                parts.append(tag)
                who = tag
            got, audio, skipped = media.fetch(b.bot, m, folder, b.big)
            files += got
            for sk in skipped:  # the batch still runs: claude gets the text + a note, the owner gets why + a fix
                notes.append(sk.note())
                b.say(self.chat, self.thread, b.skip_text(sk))
            if audio:
                b.quiet("sendChatAction", chat_id=self.chat, message_thread_id=self.thread or None, action="typing")
                text = media.transcribe(audio, b.cfg, b.env)
                short = text if len(text) <= 300 else text[:300] + "…"
                b.say(self.chat, self.thread, f"🎙 {short}")
                parts.append(text)
            quoted = reply_context(m, self.thread)
            if quoted:
                parts.append(quoted)
            if m.get("text") or m.get("caption"):
                parts.append(m.get("text") or m.get("caption"))
        prompt = "\n\n".join(parts)
        if msgs[-1].get("_restarted") and self.b.store.topic(self.key)["session_id"]:
            prompt = RESTARTED + prompt
        if files:
            prompt += "\n\nUser attached:\n" + "\n".join(str(Path(f).resolve()) for f in files)
        if notes:
            prompt += "\n\n" + "\n".join(notes)
        return prompt.strip()

    def build(self, msgs):
        """Prompt of a batch, or None: nothing to run (failure already shown, or an empty message)."""
        b, mid = self.b, msgs[-1]["message_id"]
        if msgs[-1].get("_prompt"):  # built for an injection that missed the process: don't transcribe twice
            return msgs[-1].pop("_prompt")
        try:
            prompt = self.prompt(msgs)
        except media.NoStt as e:
            b.react(self.chat, mid, "💔")
            return b.fail(self.chat, self.thread, b.s("why." + e.key), f"voice: {e}")
        except TgError as e:
            b.react(self.chat, mid, "💔")
            return b.fail(self.chat, self.thread, b.s("why.download"), f"attachment: {e.description}")
        if not prompt:
            return b.react(self.chat, mid, None)
        return prompt

    def inject(self, msgs):
        """put() while a process takes input: build the prompt off the poller/timer thread, write it to stdin."""
        b, mid = self.b, msgs[-1]["message_id"]
        try:
            with self.inj:
                prompt = self.build(msgs)
                if prompt is None:
                    return b.store.unpend(self.pk(mid))
                with self.lock:
                    run, uid = self.run, None
                    if run and run.open and not self.closed:
                        b.store.pend(self.pk(mid), started=True)  # before send: a fast answer unpends it
                        uid = run.send(prompt)
                        if uid:
                            self.sent[uid] = Batch(msgs, prompt)
                            self.keys.append(self.pk(mid))
                        else:
                            b.store.pend(self.pk(mid), started=False)
                if uid:
                    b.react(self.chat, mid, "✍")
                    return log.info("topic %s: message %s went into the running claude", self.thread, mid)
                msgs[-1]["_prompt"] = prompt  # the process ended meanwhile: next one
                self.q.put(msgs)
        except Exception:
            log.exception("topic %s: injecting message %s failed", self.thread, mid)
            b.react(self.chat, mid, "💔")
            b.store.unpend(self.pk(mid))
        finally:
            with self.lock:
                self.preparing -= 1
            self.maybe_close()

    def expect_turn(self):
        """A background task ended (caller holds `self.lock`). Between turns claude answers it with a
        notification turn: `idle` drops so stdin stays open until that turn's `result` (closing now lets claude
        run the turn, then exit ~5 s after it, orphaning any task the turn starts). A task killed without a
        follow-up turn would keep the process forever: if no session/user/result event comes within
        `TURN_GRACE`, `idle` comes back and `maybe_close` decides again. Mid-turn: nothing to do."""
        if not self.idle:
            return
        self.idle = False
        run, ticks = self.run, self.ticks

        def fallback():
            with self.lock:
                if self.run is not run or self.ticks != ticks or self.idle:
                    return
                self.idle = True
                log.info("topic %s: no turn after a background task ended", self.thread)
            self.maybe_close()
        tm = threading.Timer(self.TURN_GRACE, fallback)
        tm.daemon = True
        tm.start()

    TURN_GRACE = 60  # s: a notification turn starts (system/init) well within this after its task ends

    def maybe_close(self):
        """Close stdin once nothing is left to answer: the turn ended (`idle`: a `result`, and no notification
        turn pending after a background task ended - `expect_turn`), no background task runs, no message is on
        its way in. claude then exits (it would still finish helpers first); later messages start a new process."""
        with self.lock:
            run = self.run
            if run and run.open and self.idle and not self.bg and not self.sent and not self.preparing:
                run.close_input()

    # ---------- one process ----------
    def process(self, msgs):
        b, chat, thread, mid = self.b, self.chat, self.thread, msgs[-1]["message_id"]
        prompt = self.build(msgs)
        if prompt is None:
            return
        b.react(chat, mid, "✍")  # 👀 accepted -> ✍ working -> 👍 done
        rx = msgs[-1].get("_rx") or time.time()
        lag, wait = rx - msgs[-1].get("date", rx), time.time() - rx
        self.renamed = False
        left, lost = self.execute([Batch(msgs, prompt)])
        if lost and "No conversation found" in "".join(self.last_stderr) and not (self.closed or b.stopping):
            b.store.update(self.key, session_id=None)  # session file gone (other machine, cleaned up): start over
            b.say(chat, thread, b.s("session_lost"))
            left, lost = self.execute(left)
        tm = self.timing
        log.info("run topic %s: tg-lag %.0fs queue %.1fs | %s | results %s model %s%s", thread, lag, wait,
                 " ".join(f"{k} {v:.1f}" for k, v in tm["marks"].items()), tm["results"], tm["model"] or "?",
                 " resume" if tm["resume"] else "")
        if self.closed or b.stopping or not left:
            return
        for bt in left:
            b.react(chat, bt.key, "👌" if self.stopped else "💔")
            b.store.unpend(self.pk(bt.key))
        if self.stopped:
            return
        if lost:
            b.fail(chat, thread, ui.reason(lost.text) or b.s("why.claude"), f"claude error: {lost.text}")
        else:
            tail = "".join(self.last_stderr[-5:]).strip()[-800:] or "no output"
            b.fail(chat, thread, b.s("why.no_result"), f"claude exited without a result: {tail}")

    def execute(self, batches):
        """Run one process with these batches as its first input; returns (batches left unanswered, the
        deferred error result of a failed --resume or None)."""
        if not batches:  # a process without input would wait on stdin forever
            return [], None
        b, chat, thread = self.b, self.chat, self.thread
        if b.guard:
            b.guard.refresh()  # protected files changed (skill update) -> rebuild the index
        t = b.store.topic(self.key)
        cwd = t["cwd"] if os.path.isdir(t["cwd"]) else os.path.expanduser("~")
        settings = t.get("settings")
        if settings and not runner.settings_ok(settings):  # fail closed: never run this topic without its settings
            self.timing = {"marks": {}, "model": "", "resume": False, "results": 0}
            for bt in batches:
                b.react(chat, bt.key, "💔")
                b.store.unpend(self.pk(bt.key))
            b.fail(chat, thread, b.s("why.settings", path=settings), f"settings file missing or not JSON: {settings}")
            return [], None
        if thread == GENERAL:  # General: a fresh, short-lived session per mention (big work moves to a topic)
            b.store.update(self.key, session_id=None)
            t = b.store.topic(self.key)
            role = notify.general_prompt(None if config.home(b.cfg, chat) else b.chat_name(chat), b.s("general_handoff"))
        else:
            role = notify.board_prompt(b.chat_name(chat), b.topic_url(chat, thread))
        system = "\n\n".join(x for x in (t.get("system"), notify.people_prompt(b.people(), b.group is not None),
                                         role) if x)
        if b.dl:  # step-up PreToolUse hook, merged with the topic's own settings
            settings = devicelock.hook_settings(settings)
        if warm_resume(t, time.time(), b.handoff) and not self.silent and thread != GENERAL:
            # the save turn re-warmed the old session's cache: resuming it is cheaper than a fresh start
            log.info("topic %s: message within the warm window after a handoff: resuming %s",
                     self.key, t["prev_session"])
            t = b.store.update(self.key, session_id=t["prev_session"], handoff=None)
        if t["session_id"] and t.get("save_orphan") == t["session_id"] and not self.silent:
            batches[0].prompt = ORPHAN_NOTE + batches[0].prompt
            t = b.store.update(self.key, save_orphan=None)
        note = not t["session_id"] and t.get("handoff") and not self.silent and thread != GENERAL
        if note:  # first run after a cache handoff: the fresh session starts from the saved doc
            batches[0].prompt = HANDOFF_NOTE.format(path=t["handoff"], sid=t.get("prev_session") or "?") + \
                batches[0].prompt
        argv = runner.build_argv(b.claude, t["session_id"], b.cfg["claude_args"], b.cfg.get("permission_mode"),
                                 system or None, settings, t.get("model"))
        run = runner.Run(argv, cwd, dict(b.env, **{config.RUN_TOPIC_ENV: str(thread), config.RUN_CHAT_ENV: str(chat)}))
        self.stopped, self.last_stderr = False, run.stderr
        unsent = []
        with self.lock:
            self.run, self.sent, self.seen, self.bg, self.idle = run, {}, [], 0, False
            self.ticks = 0
            for bt in batches:
                uid = run.send(bt.prompt)
                if uid:
                    self.sent[uid] = bt
                else:
                    unsent.append(bt)
        t0 = time.monotonic()
        marks = {}  # seconds since spawn of the first event of each kind -> one log line per process
        self.timing = {"marks": marks, "model": "", "resume": bool(t["session_id"]), "results": 0}
        lost = None
        try:
            for ev in run.events():
                now = time.monotonic()
                marks.setdefault(ev.kind, now - t0)
                if self.silent and ev.kind in ("turn", "thinking", "tool", "denied", "text", "text_end"):
                    continue  # a handoff save shows nothing in the topic
                if ev.kind in ("session", "turn", "thinking", "tool", "text", "text_end") and self.st is None \
                        and not self.silent:
                    self.turn_begin()
                if ev.kind in ("turn", "thinking", "tool", "text"):
                    self.post_interim()  # the run went on: the ended block was a message, not the answer
                if ev.kind in ("session", "user", "result"):
                    self.ticks += 1  # the run moved on: a pending expect_turn fallback is void
                if ev.kind == "session":  # once per turn
                    self.timing["model"] = ev.text
                    with self.lock:
                        self.idle = False
                    if ev.session_id and ev.session_id != b.store.topic(self.key)["session_id"]:
                        b.store.update(self.key, session_id=ev.session_id)
                elif ev.kind == "user":
                    with self.lock:
                        bt = self.sent.pop(ev.text, None)
                        if bt:
                            self.seen.append(bt)
                            self.reply_to = (mention_target(bt.msgs) if thread == GENERAL
                                             else bot_target(bt.msgs, self.thread)) or self.reply_to
                        self.idle = False
                elif ev.kind == "bg":
                    with self.lock:
                        if ev.count < self.bg:
                            self.expect_turn()
                        self.bg = ev.count
                    self.maybe_close()
                elif ev.kind == "done":
                    with self.lock:
                        self.expect_turn()
                elif ev.kind == "thinking":
                    self.st.thinking(ev.text)
                elif ev.kind == "tool":
                    self.st.tool(ev)
                elif ev.kind == "denied":
                    self.denied(ev)
                elif ev.kind == "text":
                    self.st.set("write")
                    if now - self.last_draft >= 1.0 and ev.text.strip() and self.b.calm(self.chat):
                        self.last_draft = now
                        self.stream_id = self._stream(ev.text, self.stream_id)
                elif ev.kind == "text_end":
                    with self.ilock:
                        self.interim = ev.text
                    self.st.text_end()
                    if ev.text.strip():  # the throttle may have dropped the tail: flush the full block
                        self.last_draft = now
                        self.stream_id = self._stream(ev.text, self.stream_id)
                elif ev.kind == "result":
                    self.turn_end()
                    with self.lock:
                        for uid in ev.uuids:  # lines answered without a replay (blocked by a hook)
                            bt = self.sent.pop(uid, None)
                            if bt:
                                self.seen.append(bt)
                        answered, self.seen, self.idle = self.seen, [], True
                    sid = {"session_id": ev.session_id} if ev.session_id else {}
                    if self.silent:  # a save turn: last_result stays the user's, it keys handoff_failed
                        b.store.update(self.key, **sid)
                    else:
                        b.store.update(self.key, last_result=time.time(), ctx=ev.ctx or t.get("ctx") or 0, **sid)
                    if note and not ev.is_error:
                        note = False
                        b.store.update(self.key, handoff=None)
                    if self.silent:
                        self.handed(ev)
                        self.maybe_close()
                        continue
                    if ev.count:
                        log.info("topic %s: %d permission denial(s) this turn", thread, ev.count)
                    if not self.timing["results"] and t["session_id"] and ev.is_error and ev.num_turns == 0:
                        lost = ev  # likely a failed --resume: decided after exit, once stderr is in
                        unsent += answered
                        run.close_input()
                        continue
                    self.timing["results"] += 1
                    try:
                        self.deliver(ev, answered)
                    except Exception:  # never leave the process running unread
                        log.exception("topic %s: delivering an answer failed", thread)
                        for bt in answered:
                            b.react(chat, bt.key, "💔")
                    self.maybe_close()
            marks["exit"] = time.monotonic() - t0
        finally:
            self.turn_end()
            with self.lock:
                run.close_input()
                left = unsent + self.seen + list(self.sent.values())
                self.sent, self.seen = {}, []
            self.stopped = run.stopped
        return left, lost

    def deliver(self, ev, answered):
        """One `result`: the answer to every batch claude took in since the previous one (none for a turn
        started by a finished background task)."""
        b, chat, thread = self.b, self.chat, self.thread
        log.info("result topic %s: answers %s turns %s api %.1fs%s", thread, [bt.key for bt in answered] or "-",
                 ev.num_turns, ev.api_ms / 1000, " error" if ev.is_error else "")
        if self.closed:
            return
        if ev.is_error:
            for bt in answered:
                b.react(chat, bt.key, "💔")
            b.fail(chat, thread, ui.reason(ev.text) or b.s("why.claude"), f"claude error: {ev.text}")
        else:
            if (answered or ev.text.strip()) and ev.text.strip() != self.posted.strip():
                self.answer(ev.text)  # skipped if the idle ticker posted it already
            for bt in answered:
                b.react(chat, bt.key, "👍")
            if thread != GENERAL and not ev.hook and ev.text.strip():
                # waits on nobody: a forgotten Needs Human gets nudged; waits on a person: an untracked topic too
                b.turn_end(chat, thread, notify.waits_on(ev.text, b.people()))
            if answered and not ev.hook and not self.renamed and b.store.topic(self.key).get("implicit"):
                self.renamed = True
                threading.Thread(target=self.rename, args=(general.title_part(answered[0].prompt), ev.text), daemon=True).start()
        for bt in answered:
            b.store.unpend(self.pk(bt.key))

    def turn_begin(self):
        """A turn started: fresh status message, typing, draft."""
        self.draft_id = random.randint(1, 2**31 - 1)
        with self.ilock:
            self.interim = self.posted = ""
        self.stream_id, self.last_draft = None, 0.0
        self.tripped = self.noticed = False
        self.denials = set()
        self.typing = threading.Event()
        threading.Thread(target=self._typing, args=(self.typing,), daemon=True).start()
        self.st = Status(self, self.b.detailed(self.key), self.b.lang)

    def turn_end(self):
        if self.typing:
            self.typing.set()
            self.typing = None
        if self.st:
            self.st.close()
            self.st = None
        with self.ilock:
            self.interim = ""
        if self.stream_id:
            self.b.quiet("deleteMessage", chat_id=self.chat, message_id=self.stream_id)
            self.stream_id = None

    def post_interim(self):
        """A text block between tool calls (or before a wait for background helpers) is a real message:
        the draft preview dies in 30 s and `result` carries only the last block, so it would be lost."""
        with self.ilock:
            text, self.interim = self.interim, ""
            if not text.strip():
                return
            if self.stream_id:
                self.b.quiet("deleteMessage", chat_id=self.chat, message_id=self.stream_id)
                self.stream_id = None
            if self.b.hushed(self.key):  # quiet topic: one progress line in the status, gone with it
                if self.st:
                    self.st.note(text)
                self.tripped = False
                return
            try:
                self.answer(text)
                self.posted = text
            except TgError as e:
                log.warning("interim message: %s", e.description)
            self.tripped = False  # the next block streams again
        if self.st:
            self.st.below()

    def denied(self, ev):
        """A tool call refused by the permission mode (auto classifier): one short line per tool per turn."""
        log.info("topic %s: permission denied: %s%s", self.thread, ev.name, " (subagent)" if ev.sub else "")
        if ev.name in self.denials:
            return
        self.denials.add(ev.name)
        self.b.quiet("sendMessage", chat_id=self.chat, message_thread_id=self.thread or None,
                     text=self.b.s("denied", tool=ev.name))
        if self.st:
            self.st.below()

    def answer(self, text):
        """A real answer message; one quoting a protected file becomes one notice per turn."""
        b = self.b
        if not (b.guard and b.leak(text, self.thread)):
            kw, self.reply_to = ({"reply_to": self.reply_to} if self.reply_to else {}), None
            return b.send_answer(self.chat, self.thread, text, **kw)
        if not self.noticed:
            self.noticed = True
            b.say(self.chat, self.thread, b.s("leak"))

    def _stream(self, text, stream_id):
        """Partial answer: sendMessageDraft (Bot API 9.3+); if the API refuses it, one edited message.
        A draft quoting a protected file shows the notice once; the rest of that block is not streamed."""
        b = self.b
        if self.tripped:
            return stream_id
        if b.guard and b.leak(text, self.thread):
            self.tripped, text = True, b.s("leak")
        tail = text[-fmt.LIMIT:]
        if b.draft_ok and self.chat > 0:  # drafts are private-chat only: owner groups stream by edits
            try:
                b.bot.call("sendMessageDraft", _retries=0, chat_id=self.chat, message_thread_id=self.thread,
                           draft_id=self.draft_id, text=tail, can_stop=True)
                return stream_id
            except TgError as e:
                if e.code == 429:
                    return stream_id
                b.draft_ok = False
                log.warning("sendMessageDraft unavailable (%s); falling back to message edits", e.description)
        if stream_id:
            b.quiet("editMessageText", chat_id=self.chat, message_id=stream_id, text=tail)
            return stream_id
        sent = b.quiet("sendMessage", chat_id=self.chat, message_thread_id=self.thread or None, text=tail)
        return sent and sent["message_id"]

    DRAFT_TTL = 25  # a sendMessageDraft preview stays up ~30 s

    def shows_progress(self) -> bool:
        """A status message, an edit-mode stream message or a fresh draft is on screen: typing adds nothing."""
        st = self.st
        return bool((st and st.id) or self.stream_id
                    or (self.last_draft and time.monotonic() - self.last_draft < self.DRAFT_TTL))

    def _typing(self, done: threading.Event):
        """Once at turn start (covers the status DELAY), then every 4 s only while nothing else shows progress."""
        first = True
        while not done.is_set():
            if first or not self.shows_progress():
                self.b.quiet("sendChatAction", chat_id=self.chat, message_thread_id=self.thread or None, action="typing")
            first = False
            done.wait(4)

    def rename(self, question, answer):
        b = self.b
        try:
            icons = notify.icon_emojis(b.bot)
            hint = titles.ICONS_HINT.format(" ".join(icons)) if icons else ""
            raw = runner.one_shot(b.claude, TITLE_PROMPT.format(q=question[:1500], a=answer[:1500], icons=hint),
                                  b.env, str(config.STATE_DIR), b.cfg["title_model"])
        except Exception as e:
            return log.warning("title: %s", e)
        title = titles.clean(raw)  # the prompt asks for <= TITLE_MAX; clean() cuts on a word boundary if not
        if not title:
            return
        # a leading topic-icon emoji becomes the icon (like notify topics) and leaves the name: no double emoji
        emoji, rest = titles.split_icon(title)
        cid = notify.icon_id(b.bot, emoji, quiet=True) if emoji else None
        extra, name = ({"icon_custom_emoji_id": cid}, rest) if cid else ({}, title)
        try:
            b.bot.call("editForumTopic", chat_id=self.chat, message_thread_id=self.thread, name=name, **extra)
            b.store.update(self.key, title=name, implicit=False, **({"icon": cid} if cid else {}))
            log.info("topic %s renamed: %r%s", self.thread, name, f" icon {emoji}" if cid else "")
        except TgError as e:
            log.warning("editForumTopic: %s", e)


class Status:
    """The run's one in-place status message, rendered by a ticker thread (so elapsed time moves while a
    tool runs silently). friendly: one short phase line; detailed (/verbose): tool calls + thinking.
    Nothing is sent if the answer starts within DELAY. friendly: a phase / memo change edits at once, anything
    else (the elapsed timer) waits MIN_EDIT; detailed: every change waits VERBOSE_EDIT (one edit per tool burst)."""
    DELAY, MIN_EDIT, VERBOSE_EDIT, TICK, IDLE, MEMO = 2.0, 10.0, 6.0, 0.5, 3.0, 300

    def __init__(self, worker, detailed: bool, lang: str, clock=time.monotonic, ticker=True):
        self.w, self.detailed, self.lang, self.clock = worker, detailed, lang, clock
        self.t0 = clock()
        self.phase, self.tools, self.snippet = "think", [], ""
        self.agents = False  # a helper was launched: silence after text = waiting for it
        self.memo = ""  # quiet topic: the last interim text block, shown above the phase line
        self.text_done = None  # clock when a text block ended with nothing after it yet
        self.id = self.shown = self.shown_phase = self.shown_memo = None
        self.at = 0.0
        self.lock, self.done = threading.Lock(), threading.Event()
        if ticker:
            threading.Thread(target=self._loop, daemon=True).start()

    # event side: plain attribute writes, never blocks the stdout reader
    def set(self, phase):
        self.phase, self.text_done = phase, None

    def thinking(self, text):
        # thinking text is often omitted by the model: the indicator alone still beats silence
        self.snippet = " ".join(text.split())[-300:]
        self.phase, self.text_done = "think", None

    def tool(self, ev):
        self.tools.append(ev.text)
        self.text_done = None
        if ev.sub:  # a subagent's tools stay under "bringing in a helper"
            self.phase = "agent"
            return
        self.phase = ui.tool_phase(ev.name)
        self.agents = self.agents or self.phase == "agent"

    def text_end(self):
        self.text_done = self.clock()

    def note(self, text):
        """Quiet topic: an interim text block becomes the top line of this message (edited, deleted at the end)."""
        line = " ".join(text.split())
        self.memo = line if len(line) <= self.MEMO else line[:self.MEMO - 1] + "…"

    def below(self):
        """A message was posted under the status: drop it so the next tick re-sends it at the bottom."""
        with self.lock:
            if self.id:
                self.w.b.quiet("deleteMessage", chat_id=self.w.chat, message_id=self.id)
            self.id = self.shown = None

    def render(self, now) -> str:
        body = self._render(now)
        return f"{self.memo}\n\n{body}" if self.memo and body else body

    def _render(self, now) -> str:
        if self.detailed:
            tools = self.tools
            body = "\n".join(tools[-8:])
            if len(tools) > 8:
                body = f"… {len(tools) - 8}\n" + body
            if self.phase == "think":
                body += ("\n" if body else "") + ui.t(self.lang, "ph.think") + (f"\n{self.snippet}" if self.snippet else "")
            return body
        if self.phase == "write" and self.id is None:
            return ""  # the streamed draft already shows progress
        return ui.status_line(self.lang, self.phase, now - self.t0)

    def tick(self):
        done = self.text_done
        if done is not None and not self.done.is_set() and self.clock() - done >= self.IDLE:
            # text ended, run goes on silently (a long tool input, or background helpers after Agent):
            # post the block as a message and leave "writing" - a final answer ends the run within IDLE
            self.phase, self.text_done = "agent" if self.agents else "think", None
            self.w.post_interim()
        with self.lock:
            now = self.clock()
            if self.done.is_set() or now - self.t0 < self.DELAY:
                return
            phase, memo, body = self.phase, self.memo, self.render(now)
            if body == self.shown:
                return
            gap = now - self.at
            if self.id is not None and not (gap >= self.VERBOSE_EDIT if self.detailed else
                                            phase != self.shown_phase or memo != self.shown_memo
                                            or gap >= self.MIN_EDIT):
                return
            b, chat = self.w.b, self.w.chat
            if not b.calm(chat):  # chat over budget / flood wait: keep the change, a later tick sends the latest
                return
            raw = body
            if (self.detailed or memo) and b.guard and b.leak(body, self.w.thread):  # snippets/memo = model text
                body = b.s("leak")
            if not body:
                if self.id:
                    b.quiet("deleteMessage", chat_id=chat, message_id=self.id)
                self.id = None
            else:  # every edit repeats the keyboard: editMessageText without reply_markup drops it
                kb = {"inline_keyboard": [[{"text": ui.t(self.lang, "btn.stop"), "callback_data": "stop"}]]}
                if self.id:
                    b.quiet("editMessageText", chat_id=chat, message_id=self.id, text=body, reply_markup=kb)
                else:
                    sent = b.quiet("sendMessage", chat_id=chat, message_thread_id=self.w.thread or None, text=body,
                                   reply_markup=kb)
                    self.id = sent and sent["message_id"]
            self.shown, self.shown_phase, self.shown_memo, self.at = raw, phase, memo, now

    def _loop(self):
        while not self.done.wait(self.TICK):
            self.tick()

    def close(self):
        with self.lock:
            self.done.set()
            if self.id:
                self.w.b.quiet("deleteMessage", chat_id=self.w.chat, message_id=self.id)
                self.id = None
