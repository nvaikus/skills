"""Device lock (opt-in, config `device_lock`): Telegram input reaches claude only after a Face ID unlock in a
tailnet-only Telegram Mini App; dangerous tool calls need a fresh Face ID (step-up hook); a new Telegram login
locks at once. Pure state + checks here; the bot wires them in (bridge.py), the Mini App + kill switch are served
by `Web` (a thread of the bot), `claude-tg lock` is `main`. Threat model and limits: docs/devicelock.md."""
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from . import config

log = logging.getLogger("claude-tg")

DEFAULTS = {
    "enabled": False,
    "url": None,               # https Mini App URL served on the tailnet (Tailscale Serve -> listen port)
    "port": 8796,              # 127.0.0.1 port of the Mini App / kill switch server
    "unlock_hours": 12,        # a Face ID unlock lasts this long
    "stepup_minutes": 5,       # a Face ID approves step-up actions for this long
    "init_max_age": 600,       # seconds a Mini App initData stays valid
    "watch_only": False,       # no Face ID planned: no enrollment codes in Telegram, only the new-login hold
    "watch_account": "default",  # tg-cli account watched for new logins; "" = no watcher
    "watch_interval": 30,
    "alert_email": None,       # address mailed (gmail-cli default profile) on a new login / watcher trouble
    "stepup_extra": [],        # regexes added to STEPUP (matched against "<tool> <tool_input json>")
}
# Step-up patterns, matched case-insensitively against the call's subject (stepup_subject): a Bash command, a file
# tool's path, any other tool's input as JSON. Never the content a tool writes (a doc mentioning "sudo" is fine).
CMD = r"(?:^|[\s;&|(`])"  # a word starts here
# a command starts here: line start, after ; & | ( ` or a quote (ssh host 'sudo ...'), past env / nohup / xargs prefixes
HEAD = r"(?:^|[;&|(`\n'\"])\s*(?:(?:\w+=\S*|env|nohup|time|exec|nice|xargs(?:\s+-\S+)*)\s+)*"
STEPUP = [
    HEAD + r"(sudo|su|pkexec|doas)\s", CMD + r"rm\s+(-\w+\s+)*-\w*(r\w*f|f\w*r)",
    CMD + r"rm\s+[^;&|]*--recursive[^;&|]*--force|" + CMD + r"rm\s+[^;&|]*--force[^;&|]*--recursive",
    r"\bgit\b[^|;&]*\bpush\b[^|;&]*(--force(?!-with-lease)|\s-f\b|--mirror|--delete|\s\+\S)",
    CMD + r"(gmail|gmail-cli|gmail\.py)\s[^|;&]*\bsend\b", CMD + r"(tg-cli|telegram-cli)\s[^|;&]*\b(send|edit|logout)\b",
    CMD + r"(wa-cli|whatsapp-cli)\s[^|;&]*\bsend\b", CMD + r"(finance|bean-\w+|fava)(\s|$)",
    r"\.secrets\.env", r"authorized_keys", r"\.ssh/id_", r"/etc/(sudoers|shadow|ssh/)", r"\.config/claude-tg/",
    r"devicelock\.(json|lock)", CMD + r"claude-tg\s+(lock\s+(enroll|unlock|trust|devices)|bots|group)\b",
    r"/home/(?!{user}\b)[\w.-]+",
]
NOT_IN_CLAUDE = ("CLAUDECODE", config.RUN_TOPIC_ENV)  # enroll / unlock / trust refuse inside a claude session


class Denied(Exception):
    """A request the lock refuses; the message is safe to show the caller."""


def settings(cfg: dict):
    """Merged device_lock settings, or None when the lock is off."""
    s = dict(DEFAULTS, **(cfg.get("device_lock") or {}))
    return s if s.get("enabled") else None


def _h(x: str) -> str:
    return hashlib.sha256(x.encode()).hexdigest()


# ---------- state (STATE_DIR/devicelock.json, flock'd: CLI and bot write it) ----------
class State:
    def __init__(self, d: Path = None):
        d = d or config.STATE_DIR
        self.path, self.lockf = d / "devicelock.json", d / "devicelock.lock"

    def read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def update(self, fn):
        """fn(state dict) mutates it (may raise Denied: nothing written); returns fn's result."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lockf, "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            st = self.read()
            out = fn(st)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(st, f, indent=1)
            os.replace(tmp, self.path)
            return out

    # --- lock / unlock ---
    def locked(self, now=None) -> bool:
        """The Face ID unlock window is closed (raw; the gate asks `gated`)."""
        return (now or time.time()) >= self.read().get("unlocked_until", 0)

    @staticmethod
    def pending(st: dict) -> bool:
        """Enabled but no device enrolled yet: not protected, the gate stays open (a Telegram hijacker would have
        full control anyway), the bot hands out enrollment codes in Telegram. Protection starts at the first enroll."""
        return not st.get("devices")

    def gated(self, now=None) -> bool:
        """Telegram input is refused: locked with ≥1 device, or pending but held (new login seen before any enroll)."""
        st = self.read()
        if self.pending(st):
            return bool(st.get("hold"))
        return (now or time.time()) >= st.get("unlocked_until", 0)

    def stepup_ok(self, now=None) -> bool:
        return (now or time.time()) < self.read().get("stepup_until", 0)

    def lock(self, reason: str, hard=True, now=None, evidence=False):
        """Lock now. hard (kill switch, new login): the bot also stops every run in flight. evidence (new login, lost
        watcher login) while pending: hold - the gate closes, Telegram codes stop, any open code is burnt; only the
        host lifts it (`lock unlock | trust`, or an enroll with a host code)."""
        def f(st):
            st.update(unlocked_until=0, stepup_until=0, reason=reason, locked_at=now or time.time())
            if hard:
                st["kill_seq"] = st.get("kill_seq", 0) + 1
            if evidence and self.pending(st):
                st["hold"] = reason
                st.pop("enroll", None)
        self.update(f)

    def grant(self, hours, minutes, now=None) -> float:
        now = now or time.time()

        def f(st):
            st["unlocked_until"] = max(st.get("unlocked_until", 0), now + hours * 3600)
            st["stepup_until"] = now + minutes * 60
            st["reason"] = st["hold"] = None
            return st["unlocked_until"]
        return self.update(f)

    # --- enrollment: a one-time code (host CLI; Telegram only while pending; Mini App "Add device" behind Face ID),
    # then a biometric token from the Mini App ---
    def new_code(self, ttl=600, now=None, telegram=False) -> str:
        """telegram: a code the bot posts in the chat - refused (Denied) once a device is enrolled or while held."""
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        now = now or time.time()

        def f(st):
            if telegram and not (self.pending(st) and not st.get("hold")):
                raise Denied("enrollment codes go to Telegram only before the first device is enrolled")
            st["enroll"] = {"hash": _h(code), "expires": now + ttl, "tries": 0, "telegram": telegram}
        self.update(f)
        return code

    def code_open(self, now=None) -> bool:
        e = self.read().get("enroll") or {}
        return bool(e) and (now or time.time()) < e.get("expires", 0) and e.get("tries", 0) < 5

    def enroll(self, code: str, token: str, device: str, now=None):
        now = now or time.time()
        if not re.fullmatch(r"[0-9a-f]{64}", token or ""):
            raise Denied("bad biometric token")

        def f(st):
            e = st.get("enroll") or {}
            if not e or now > e.get("expires", 0) or e.get("tries", 0) >= 5:
                st.pop("enroll", None)
                raise Denied("no valid enrollment code: get a new one (/unlock before the first device, "
                             "Add device on an enrolled phone, or `claude-tg lock enroll` on the host)")
            if not hmac.compare_digest(e["hash"], _h((code or "").strip().upper().replace("-", "").replace(" ", ""))):
                e["tries"] = e.get("tries", 0) + 1
                return False
            st.pop("enroll")
            devs = [x for x in st.get("devices", []) if x.get("device") != device]
            st["devices"] = devs + [{"hash": _h(token), "device": device or "?", "at": now}]
            st["hold"] = None
            return True
        if not self.update(f):  # a wrong try is counted (written), then refused
            raise Denied("wrong enrollment code")

    def token_ok(self, token: str) -> bool:
        h = _h(token or "")
        return any(hmac.compare_digest(h, d.get("hash", "")) for d in self.read().get("devices", []))

    # --- Telegram sessions (watcher) ---
    def observe(self, rows, now=None) -> list:
        """rows of `tg-cli sessions -j`; returns the rows new since the last look (never on the first look: that
        is the baseline). Unknown rows stay in `unknown` until trusted or gone."""
        def f(st):
            s = st.setdefault("sessions", {})
            cur = {r["hash"]: r for r in rows}
            first = "known" not in s
            known = set(s.get("known", []))
            new = [] if first else [r for h, r in cur.items() if h not in known and h not in
                                    {u["hash"] for u in s.get("unknown", [])}]
            if first:
                s["known"] = sorted(cur)
            else:
                s["known"] = sorted(known & set(cur))
            s["unknown"] = [r for r in s.get("unknown", []) + new if r["hash"] in cur]
            s.update(checked=now or time.time(), error=None, fail_since=None)
            return new
        return self.update(f)

    def unknown(self) -> list:
        return (self.read().get("sessions") or {}).get("unknown", [])

    def trust(self):
        def f(st):
            st["hold"] = None
            s = st.setdefault("sessions", {})
            s["known"] = sorted(set(s.get("known", [])) | {u["hash"] for u in s.get("unknown", [])})
            s["unknown"] = []
        self.update(f)


# ---------- Telegram Mini App initData ----------
def webapp_secret(bot_token: str) -> bytes:
    """HMAC key for initData, derived once: the bot never keeps the token itself outside botapi.Bot."""
    return hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()


def check_init_data(init_data: str, secret: bytes, owner, max_age=600, now=None) -> dict:
    """Validate Telegram.WebApp.initData (HMAC keyed by webapp_secret, fresh auth_date, user == owner). Returns the
    user dict; raises Denied."""
    pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
    got = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    if not got or not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), got):
        raise Denied("initData signature invalid (open the button from the bot)")
    now = now or time.time()
    try:
        age = now - int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user") or "{}")
    except ValueError:
        raise Denied("initData malformed") from None
    if not -60 <= age <= max_age:
        raise Denied("initData too old: close and reopen the button")
    if owner is None or user.get("id") != int(owner):
        raise Denied("not the bot owner")
    return user


# ---------- step-up (PreToolUse hook in bot-run sessions) ----------
def patterns(s: dict) -> list:
    user = re.escape(Path.home().name)
    return [p.replace("{user}", user) for p in STEPUP] + list(s.get("stepup_extra") or [])


def stepup_subject(tool: str, tool_input) -> str:
    """What the patterns look at: Bash -> the command; file tools -> their path / pattern fields; else the JSON."""
    i = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash":
        return str(i.get("command", ""))
    keys = [k for k in ("file_path", "notebook_path", "path", "pattern", "glob") if i.get(k)]
    if keys or tool in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Grep", "Glob", "LS"):
        return " ".join(str(i[k]) for k in keys)
    return json.dumps(tool_input, ensure_ascii=False)


def stepup_match(pats, tool: str, tool_input) -> str:
    """The text the first matching pattern hit in this tool call (what the user is shown), or ''."""
    text = stepup_subject(tool, tool_input)
    for p in pats:
        try:
            m = re.search(p, text, re.I)
            if m:
                return m.group(0).strip(" ;&|(`'\"\n") or p
        except re.error:
            log.warning("device_lock: bad step-up pattern %r", p)
    return ""


def hook_settings(topic_settings=None) -> str:
    """--settings JSON for a bot run: the topic's own settings file (if any) + our PreToolUse hook."""
    base = json.loads(Path(topic_settings).read_text()) if topic_settings else {}
    me = Path(__file__).resolve().parents[1] / "claude-tg.py"
    entry = {"matcher": "*", "hooks": [{"type": "command", "timeout": 15,
                                        "command": f"{sys.executable} {me} lock hook"}]}
    hooks = dict(base.get("hooks") or {})
    hooks["PreToolUse"] = list(hooks.get("PreToolUse") or []) + [entry]
    return json.dumps(dict(base, hooks=hooks), ensure_ascii=False)


def hook(cfg: dict, stdin=sys.stdin, env=os.environ, out=sys.stdout, now=None) -> int:
    """`claude-tg lock hook`: deny a matching tool call unless a step-up approval is fresh; ask the bot (inbox op
    `stepup`) to post the Face ID button in this run's topic. Never fails a run on its own errors (exit 0)."""
    s = settings(cfg)
    if not s:
        return 0
    try:
        ev = json.load(stdin)
    except ValueError:
        return 0
    hit = stepup_match(patterns(s), ev.get("tool_name", ""), ev.get("tool_input"))
    st = State()
    if not hit or st.stepup_ok(now) or State.pending(st.read()):  # pending: nothing to approve with, no protection
        return 0
    what = f"{ev.get('tool_name', '')}: {stepup_subject(ev.get('tool_name', ''), ev.get('tool_input'))}"
    thread, chat = env.get(config.RUN_TOPIC_ENV), env.get(config.RUN_CHAT_ENV)
    if thread and chat:
        from . import inbox
        inbox.enqueue({"op": "stepup", "chat": int(chat), "thread": int(thread), "what": what[:300]})
    ask = ("A Face ID button was posted in this topic. Stop here: tell the user in one line what you want to run and "
           "ask them to approve; they get {m} min after approving, and you will be told to retry."
           if thread and chat else "Not a bot topic run: the owner approves with /unlock in the bot ({m} min), "
           "then retry.").format(m=s["stepup_minutes"])
    json.dump({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": (
            f"claude-tg device lock: this action needs a fresh Face ID (step-up: {hit!r}). {ask} Never work around "
            f"this check.")}}, out)
    return 0


# ---------- Telegram session watcher ----------
def tg_sessions(account: str, timeout=60):
    """`tg-cli sessions -j` rows; raises RuntimeError(code, text). Exit 2 = auth lost / not set up."""
    exe = shutil.which("tg-cli") or str(Path("~/.local/bin/tg-cli").expanduser())
    argv = [exe, *(["--account", account] if account else []), "sessions", "-j", "--fields", "hash,current,device,"
            "platform,app,ip,country,created"]
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                       env=dict(os.environ, TG_CLI_LOCK_TIMEOUT="20"))
    if r.returncode:
        raise RuntimeError(r.returncode, (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1])
    return json.loads(r.stdout)


def describe(r: dict) -> str:
    return (f"{r.get('device') or '?'} · {r.get('app') or '?'} · {r.get('platform') or ''} · {r.get('ip') or '?'} "
            f"{r.get('country') or ''} · {r.get('created') or ''}").replace(" ·  ·", " ·")


def email(addr, subject, body, timeout=60):
    """Alert outside Telegram (an attacker can delete Telegram messages): gmail-cli default profile."""
    exe = addr and shutil.which("gmail")
    if not exe:
        return
    try:
        r = subprocess.run([exe, "send", "--to", addr, "--subject", subject, "--body", "-"], input=body,
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode:
            log.warning("device_lock: alert mail failed: %s", r.stderr.strip()[-300:])
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("device_lock: alert mail failed: %s", e)


# ---------- Mini App + kill switch server (tailnet only via Tailscale Serve) ----------
PAGE = (Path(__file__).with_name("devicelock.html"))


class Web:
    """Routes: GET / (Mini App), POST /api/auth, POST /api/enroll, POST /api/addcode (Face ID of an enrolled phone ->
    a one-time code for a new phone), GET /lock (kill switch page), POST /api/lock, GET /api/state. Callbacks into
    the bot: on_auth(req id or None), on_lock()."""

    def __init__(self, s: dict, secret: bytes, owner, on_auth, on_lock, state: State = None):
        """owner: a callable (the bot learns it late when owner_id is unset)."""
        self.s, self.secret, self.owner, self.on_auth, self.on_lock = s, secret, owner, on_auth, on_lock
        self.state = state or State()
        self.httpd = None

    def start(self):
        web = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def do_GET(self):
                web.get(self)

            def do_POST(self):
                web.post(self)
        ThreadingHTTPServer.allow_reuse_address = True
        self.httpd = ThreadingHTTPServer(("127.0.0.1", int(self.s["port"])), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="devicelock-web").start()
        log.info("device lock: Mini App on 127.0.0.1:%s (%s)", self.s["port"], self.s.get("url") or "url not set")

    @staticmethod
    def reply(h, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        h.send_response(code)
        h.send_header("Content-Type", ctype + "; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def status(self) -> dict:
        st, now = self.state.read(), time.time()
        return {"locked": now >= st.get("unlocked_until", 0), "until": st.get("unlocked_until", 0),
                "pending": State.pending(st), "hold": st.get("hold"),
                "reason": st.get("reason"), "enrolled": len(st.get("devices", [])),
                "unknown": [describe(r) for r in (st.get("sessions") or {}).get("unknown", [])]}

    def get(self, h):
        path = urlparse(h.path).path
        if path == "/api/state":
            return self.reply(h, 200, self.status())
        if path in ("/", "/lock"):
            return self.reply(h, 200, PAGE.read_text(), "text/html")
        return self.reply(h, 404, {"error": "not found"})

    def post(self, h):
        path = urlparse(h.path).path
        try:
            n = min(int(h.headers.get("Content-Length") or 0), 16384)
            body = json.loads(h.rfile.read(n) or b"{}") if n else {}
            if path == "/api/lock":  # kill switch: tailnet reach is the only auth (locking can't hurt)
                self.state.lock("kill switch (web)")
                self.on_lock()
                return self.reply(h, 200, self.status())
            if path not in ("/api/auth", "/api/enroll", "/api/addcode"):
                return self.reply(h, 404, {"error": "not found"})
            check_init_data(body.get("initData"), self.secret, self.owner(), self.s["init_max_age"])
            if path == "/api/addcode":  # a fresh Face ID of an enrolled phone; unknown sessions must be settled first
                if not self.state.token_ok(body.get("token")):
                    raise Denied("biometric token not recognized: only an enrolled phone can add a device")
                if self.state.unknown():
                    return self.reply(h, 409, dict(self.status(), error="unknown Telegram sessions: unlock and "
                                                                        "trust (or terminate) them first"))
                code = self.state.new_code()
                log.warning("device lock: add-device code issued by Face ID")
                return self.reply(h, 200, dict(self.status(), code=f"{code[:4]}-{code[4:]}"))
            if path == "/api/enroll":
                self.state.enroll(body.get("code"), body.get("token"), str(body.get("device") or "")[:80])
                log.warning("device lock: new device enrolled (%s)", body.get("device"))
            elif not self.state.token_ok(body.get("token")):
                raise Denied("biometric token not recognized: enroll this device again")
            unknown = self.state.unknown()
            if unknown and not body.get("trust"):
                return self.reply(h, 409, dict(self.status(), error="unknown Telegram sessions: trust them only "
                                                                    "if they are yours"))
            if unknown:
                self.state.trust()
                log.warning("device lock: unknown sessions trusted by Face ID: %s", "; ".join(map(describe, unknown)))
            self.state.grant(self.s["unlock_hours"], self.s["stepup_minutes"])
            log.info("device lock: unlocked by Face ID")
            self.on_auth(str(body.get("req") or "") or None)
            return self.reply(h, 200, self.status())
        except Denied as e:
            log.warning("device lock: %s %s refused: %s", path, h.headers.get("X-Forwarded-For", ""), e)
            return self.reply(h, 403, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 - one bad request never kills the server
            log.exception("device lock: %s failed", path)
            return self.reply(h, 500, {"error": type(e).__name__})


# ---------- CLI: claude-tg lock ----------
def main(cfg: dict, a) -> int:
    act = a.action or "now"
    if act == "hook":
        return hook(cfg)
    s = settings(cfg)
    if act != "status" and not s:
        print("claude-tg lock: device_lock is off (config device_lock.enabled)", file=sys.stderr)
        return 2
    st = State()
    if act in ("enroll", "unlock", "trust") and any(os.environ.get(k) for k in NOT_IN_CLAUDE):
        print(f"claude-tg lock {act}: refused inside a Claude session - type it yourself in a terminal on this host",
              file=sys.stderr)
        return 3
    if act == "now":
        st.lock("kill switch (cli)")
        print("locked; runs in flight are stopped by the bot")
    elif act == "enroll":
        code = st.new_code()
        print(f"enrollment code: {code[:4]}-{code[4:]}  (one use, 10 min)\n"
              f"Telegram on the phone: /unlock to the bot -> 🔓 button -> enter the code -> Face ID.")
    elif act == "unlock":
        until = st.grant(a.hours if a.hours is not None else s["unlock_hours"], 0)
        print("unlocked until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(until)))
    elif act == "trust":
        st.trust()
        print("current Telegram sessions trusted")
    elif act == "devices":
        if a.reset:  # back to pending: the bot offers a Telegram code again (unless held)
            st.update(lambda x: x.__setitem__("devices", []))
            print("all devices removed: not protected until a phone enrolls (the bot sends a code to the owner chat)",
                  file=sys.stderr)
        for d in st.read().get("devices", []):
            print(f"{d.get('device')}\t{time.strftime('%Y-%m-%d %H:%M', time.localtime(d.get('at', 0)))}")
    else:  # status
        x = st.read()
        now = time.time()
        pend = State.pending(x)
        out = {"enabled": bool(s), "pending": pend, "hold": x.get("hold"),
               "gated": bool(x.get("hold")) if pend else now >= x.get("unlocked_until", 0),
               "locked": now >= x.get("unlocked_until", 0), "reason": x.get("reason"),
               "unlocked_until": time.strftime("%Y-%m-%d %H:%M", time.localtime(x["unlocked_until"]))
               if x.get("unlocked_until", 0) > now else None,
               "stepup_left_s": max(0, int(x.get("stepup_until", 0) - now)), "devices": len(x.get("devices", [])),
               "sessions_known": len((x.get("sessions") or {}).get("known", [])),
               "sessions_unknown": [describe(r) for r in (x.get("sessions") or {}).get("unknown", [])],
               "watch_checked": time.strftime("%H:%M:%S", time.localtime((x.get("sessions") or {}).get("checked") or 0)),
               "watch_error": (x.get("sessions") or {}).get("error"), "url": s and s.get("url")}
        print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0
