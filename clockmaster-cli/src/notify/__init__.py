"""Finished-run notifications. Pluggable: every module in CHANNELS exposes
`send(msg) -> None` and decides for itself whether it is configured. The task's
gate (`notify: off | on | failure` + `notify_after`) is applied ONCE, here, for all channels.

Streaks: a failure (STREAK statuses) notifies only when the run of failures in a
row, counted from run history, reaches exactly `notify_after`; that run's meta
gets `notified: true`. The first success after a streak that notified sends one
"recovered" message (it replaces the success message under notify: on).

Best effort by contract: the run is already recorded; nothing here may change
its outcome. Failures that leave no other trace go to <data>/notify.log.

Adding a channel: write notify/<name>.py with send(msg), add
the name to CHANNELS. Config lives in <data>/notify.yaml (flat `key: value`).
"""
import importlib
import sys
from datetime import datetime
from pathlib import Path

import identity
import store
import taskdef

LABELS = {"success": "✅ success", "failed": "❌ failed", "timeout": "⏱️ timeout",
          "killed": "💀 killed", "stopped": "⏹️ stopped"}
LOG_MAX = 256_000
CHANNELS = ("desktop", "teams", "telegram")
EXTRA_KEYS = ("telegram", "telegram_topic", "claude_tg")  # notify.yaml keys teams.py must not flag


STREAK = store.FAILED  # extend a failure streak; success ends it; stopped/live runs are neutral


class Message:
    """What every channel gets. `recovered` = (failed runs, iso start of the first,
    history ran out first) turns it into the short recovery notice; `with_output` =
    channels attach the log."""

    def __init__(self, task, meta, log_path, recovered=None):
        self.task, self.meta, self.log_path = task, meta, log_path
        self.status = meta.get("status", "?")
        self.duration = meta.get("durationSec") or 0
        self.run_id = meta.get("runId")
        self.title = task.name
        self.body = f"{LABELS.get(self.status, self.status)} in {store.fmt_dur(self.duration)}"
        self.with_output = True
        if recovered:
            n, since, partial = recovered  # partial: older runs of the streak were pruned
            self.body = (f"✅ recovered after {n}{'+' if partial else ''} failed run{'' if n == 1 else 's'}"
                         f" (since {when(since)}{' or earlier' if partial else ''})")
            self.with_output = task.notify == "on"  # it stands in for that run's success message
        self.sound = task.sound  # "off" or a validated sound name


def wanted(mode, status):
    return mode == "on" or (mode == "failure" and status != "success")


def when(iso):
    """Local HH:MM, with the date when not today."""
    dt = store.stamp(iso)
    if dt is None:
        return "?"
    dt = dt.astimezone()
    return dt.strftime("%H:%M" if dt.date() == store.now().date() else "%Y-%m-%d %H:%M")


def streak(name, meta):
    """The failure streak up to and including the run `meta` (runs newer than it
    are ignored; it counts even before it is on disk) -> (failed runs, iso start of
    the first, any of them notified, history ran out inside the streak)."""
    run_id = meta.get("runId") or ""
    count = 1 if meta.get("status") in STREAK else 0
    since, notified = meta.get("start"), bool(meta.get("notified"))
    for rdir in store.run_dirs(name):
        if run_id and rdir.name >= run_id:
            continue
        m = store.read(rdir) or {}
        status = m.get("status")
        if status == "success":
            return count, since, notified, False
        if status in STREAK:
            count += 1
            since = m.get("start") or since
            notified = notified or bool(m.get("notified"))
    return count, since, notified, True


def _mark_notified(meta, log_file):
    """Record on the run that its streak has notified (read by the recovery check)."""
    meta["notified"] = True
    rdir = Path(log_file).parent if log_file else None
    if rdir and (rdir / "meta.json").is_file():
        try:
            store.write(rdir, meta)
        except OSError as e:
            note(f"{meta.get('task')} {meta.get('runId')}: could not mark the run notified ({e})")


def log_path():
    return identity.data_dir() / "notify.log"


def config_path():
    return identity.data_dir() / "notify.yaml"


def note(line):
    """One stamped line in notify.log; truncated in place past LOG_MAX."""
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX:
            path.write_bytes(b"")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


def config():
    """notify.yaml as a dict ({} when absent or broken — logged, never raised)."""
    path = config_path()
    if not path.exists():
        return {}
    try:
        return taskdef.parse_flat(path.read_text(encoding="utf-8"), path.name)
    except Exception as e:  # a typo here may not cost a banner
        note(f"{path.name}: unreadable ({e}); channels that need it are skipped")
        return {}


def desktop_module():
    name = {"darwin": "desktop_mac", "win32": "desktop_win"}.get(sys.platform, "desktop_linux")
    return importlib.import_module(f"notify.{name}")


def channel(name):
    return desktop_module() if name == "desktop" else importlib.import_module(f"notify.{name}")


def gate(task, meta, log_file=None):
    """None = stay silent; else the Message every channel gets."""
    mode, status = task.notify, meta.get("status")
    if mode == "off":
        return None
    if status in STREAK:
        if streak(task.name, meta)[0] != task.notify_after:
            return None  # below the threshold, or the streak already notified
        _mark_notified(meta, log_file)
        return Message(task, meta, log_file)
    if status == "success":
        count, since, notified, exhausted = streak(task.name, meta)
        # history ran out inside the streak AND is full: pruned, maybe past the notified run
        pruned = exhausted and task.keep is not None and len(store.run_dirs(task.name)) >= task.keep
        if count and (notified or (pruned and count >= task.notify_after)):
            return Message(task, meta, log_file, recovered=(count, since, pruned))
    return Message(task, meta, log_file) if wanted(mode, status) else None


def dispatch(task, meta, log_file=None):
    msg = gate(task, meta, log_file)
    if msg is None:
        return
    for name in CHANNELS:  # desktop first: a slow network channel may not delay it
        try:
            channel(name).send(msg)
        except Exception as e:
            note(f"{task.name} {msg.run_id}: {name} channel crashed ({type(e).__name__}: {e})")


def channels():
    """Plain names of the channels a finished run reaches right now (shown in the UI)."""
    cfg = config()
    out = []
    try:
        mod = desktop_module()
        if sys.platform in ("darwin", "win32") or mod.display_env():
            out.append("Desktop")
    except Exception:
        pass
    for name, label in (("teams", "Teams"), ("telegram", "Telegram")):
        try:
            if importlib.import_module(f"notify.{name}").settings(cfg):
                out.append(label)
        except Exception:
            pass
    return out
