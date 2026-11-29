"""Login check and seller chat in the user's logged-in browser (api/browser): refs in, rows out.
Scope is fixed: sign-in, read conversations, send a chat message. Never posts, buys or pays."""
import re

from ..core.errors import UsageError
from . import browser, offers, olx, photos

MAX_TEXT = 5000  # chat bundle 2026-11: "You can only write up to 5000 characters per message"


def login(cfg, s, keepalive=False):
    """keepalive: the scheduled session touch - checks in a fresh tab, skips (Busy) when another command runs."""
    r = browser.run(cfg, "login", {"keepalive": keepalive}, olx.SITES[s], lock_wait=0 if keepalive else browser.LOCK_WAIT)
    if not r.get("logged_in"):
        raise browser.human_step(cfg, f"sign in to OLX in the Chrome window (browser session '{browser.session(cfg)}'): its sign-in page"
                      f" is open{browser.view_hint(cfg)}; email + password or Google/Apple/Facebook. Then rerun `olx login`")
    return {"logged_in": True, "session": browser.session(cfg), "site": olx.SITES[s]}


def listing(ref, s):
    """id | URL -> (offer, site). The page needs the listing URL; chat-disabled listings fail before the browser."""
    o, s = offers.lookup(ref, s)
    if not (o.get("contact") or {}).get("chat", True):
        raise UsageError(f"listing {o.get('id')}: the seller does not take OLX chat messages (phone only: olx show {o.get('id')})")
    return o, s


def message_text(text, stdin):
    if text in (None, "-"):
        if stdin.isatty():
            raise UsageError('message text missing: olx msg send ID "text" (or pipe it on stdin)')
        text = stdin.read()
    text = text.strip()
    if not text:
        raise UsageError("message text is empty")
    if len(text) > MAX_TEXT:
        raise UsageError(f"message is {len(text)} chars; OLX chat takes at most {MAX_TEXT}")
    return text


PHOTO = "\U0001F4F7"  # TSV marker: PHOTO<n> in a thread row's text = n photos in that bubble
_SENT_BY = re.compile(r"^(?:mensagem (?:enviada por|de)|message (?:sent by|from)|wiadomość (?:wysłana przez|od))\s+", re.I)


def _who(m, seller):
    if m.get("mine"):
        return "me"
    # no listing lookup (--conversation): the bubble's aria text, e.g. "Mensagem enviada por Diogo"
    return seller or _SENT_BY.sub("", m.get("who") or "") or "?"


def msg_send(cfg, ref, text, s):
    o, s = listing(ref, s)
    r = browser.run(cfg, "msg_send", {"id": o["id"], "url": o["url"], "text": text}, olx.SITES[s])
    m = r["message"]
    return {"id": o["id"], "seller": (o.get("user") or {}).get("name"), "conversation": r.get("conversation"),
            "time": m.get("time"), "text": m.get("text"), "messages": r.get("count")}


def msg_thread(cfg, s, ref=None, conversation=None):
    return _thread(cfg, s, ref, conversation)[1:]


def _thread(cfg, s, ref, conversation):
    """-> (listing offer or {}, conversation id, rows)."""
    o, seller = {}, None
    if ref:
        o, s = listing(ref, s)
        seller = (o.get("user") or {}).get("name")
    r = browser.run(cfg, "msg_list", {"id": o.get("id"), "url": o.get("url"), "conversation": conversation}, olx.SITES[s])
    conv = r.get("conversation") or conversation
    return o, conv, [{"conversation": conv, "from": _who(m, seller), "time": m.get("time"), "text": _text(m),
                       "photos": m.get("photos") or [], "label": m.get("who")} for m in r.get("messages") or []]


def _text(m):
    """Photo bubbles: 'PHOTO<n> text' (the bubble's own '+N' overflow tile is not text)."""
    n = len(m.get("photos") or [])
    text = (m.get("text") or "").strip()
    return " ".join(x for x in (f"{PHOTO}{n}" if n else "", text) if x)


def msg_photos(cfg, s, ref=None, conversation=None, out_dir=None):
    """Photos the other side sent in one thread, oldest first -> (dir, rows {n, path, bytes, skipped, time, url}).
    The CDN links are signed for ~1 h from the page load: fetched right after the thread is read."""
    o, conv, rows = _thread(cfg, s, ref, conversation)
    key = o.get("id") or conv
    got = [(m, u) for m in rows if m["from"] != "me" for u in m["photos"]]
    d = out_dir or f"olx-chat-{key}"
    files = photos.save([(n, u) for n, (_, u) in enumerate(got, 1)], d, key)
    return d, [{**f, "time": m["time"]} for f, (m, _) in zip(files, got)]


def msg_inbox(cfg, s, limit=25):
    if limit < 1:
        raise UsageError("--limit must be 1 or more")
    return browser.run(cfg, "msg_list", {"id": None, "conversation": None, "limit": limit}, olx.SITES[s])["rows"]
