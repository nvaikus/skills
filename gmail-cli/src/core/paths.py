"""Where gmail keeps things. Env overrides exist for tests and relocation; read at call time.

~/.claude/gmail/                 user-local, never touched by skill updates
  config.json                    {default_profile}
  memory.md                      skill memory
  <profile>/config.json          OAuth client, project, account (chmod 600: holds the client secret)
  <profile>/token.json           the OAuth token (chmod 600)
~/.claude/gdrive/<profile>/config.json   read only: a gdrive profile's OAuth client is reused"""
import getpass
import os
import re
import stat
import tempfile
from pathlib import Path


def _dir(env, default):
    p = Path(os.environ.get(env) or default).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def root():
    """~/.claude/gmail: profiles, root config, memory."""
    return _dir("GMAIL_ROOT", "~/.claude/gmail")


def root_peek():
    """root() without creating it (read-only callers: listing profiles)."""
    return Path(os.environ.get("GMAIL_ROOT") or "~/.claude/gmail").expanduser()


def gdrive_root():
    """The google-drive-cli skill's profiles (their OAuth clients are reused, never written)."""
    return Path(os.environ.get("GDRIVE_ROOT") or "~/.claude/gdrive").expanduser()


def _user():
    """Login name safe for a dir name; uid (or "user") when there is none."""
    try:
        name = getpass.getuser()
    except Exception:  # no env vars and no passwd entry
        name = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "user"


def _own_private(p):
    """True if p is a real dir (not a symlink) owned by this user; its mode is then forced to 0700.
    Windows: the temp dir is already per-user, there is no uid to check."""
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode):
        return False
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid():
            return False
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(p, 0o700)
    return True


def downloads(note=None):
    """Default target of `attachment get`: a private per-user temp dir, never the skill or the cwd.
    <tmp>/gmail-<user>/ (0700). Never writes into someone else's dir: if that path is taken by
    another user, a symlink or a file, a fresh private mkdtemp dir is used instead (note printed).
    GMAIL_DOWNLOADS: the user's own choice, used as is."""
    if os.environ.get("GMAIL_DOWNLOADS"):
        return _dir("GMAIL_DOWNLOADS", None)
    tmp = Path(tempfile.gettempdir())
    p = tmp / f"gmail-{_user()}"
    try:
        p.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if _own_private(p):
        return p
    fresh = Path(tempfile.mkdtemp(prefix=f"gmail-{_user()}-", dir=tmp))  # 0700 by contract
    if note:
        note(f"{p} is not a private dir of this user; saving to {fresh} instead")
    return fresh


def sub(base, *parts):
    p = base.joinpath(*parts)
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_private(path, text):
    """Atomic write, chmod 600 (tokens, secrets): a half-written file is impossible."""
    path = Path(path)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
