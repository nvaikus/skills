"""sessions: every authorization (device / app) logged in to the account - Settings > Devices."""
from ...core import tg

FIELDS = ["hash", "current", "device", "platform", "system", "app", "official", "ip", "country", "region",
          "created", "active", "unconfirmed"]
EPILOG = """examples:
  tg-cli sessions
  tg-cli sessions -j --fields hash,device,app,created     # e.g. a watcher diffing hashes for new logins

Read-only (no terminate). hash = Telegram's id of the session, stable while it lives; the current one (this
tg-cli session) is 0. unconfirmed = a fresh login Telegram itself asks you to confirm. Dates UTC ISO.
"""


def add_args(p):
    pass


def _iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ") if d else ""


def row(a):
    return {"hash": str(a.hash), "current": "yes" if a.current else "no", "device": a.device_model or "",
            "platform": a.platform or "", "system": a.system_version or "",
            "app": f"{a.app_name or ''} {a.app_version or ''}".strip(), "official": "yes" if a.official_app else "no",
            "ip": a.ip or "", "country": a.country or "", "region": a.region or "", "created": _iso(a.date_created),
            "active": _iso(a.date_active), "unconfirmed": "yes" if getattr(a, "unconfirmed", False) else "no"}


def run(ctx, args):
    ctx.write([row(a) for a in tg.authorizations(ctx.client())], FIELDS)
