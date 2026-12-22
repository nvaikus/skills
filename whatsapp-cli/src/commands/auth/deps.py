"""deps: private venv with neonize (+ its QR renderer segno). Checks Python 3.10+ and libmagic."""
import os
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

from ...core import config
from ...core.errors import CliError, UsageError

PACKAGES = ["neonize"]
FIELDS = ["venv", "python", "neonize"]
PYTHONS = ("python3.13", "python3.12", "python3.11", "python3.10")
GUARD = "WA_CLI_AUTO_UPGRADED"  # set for the re-run after an auto-upgrade: never upgrade twice in a row
ENTRY = Path(__file__).resolve().parents[3] / "wa-cli.py"
EPILOG = """examples:
  wa-cli deps              # once per machine; wa-cli then re-runs itself under this venv
  wa-cli deps --upgrade    # newer neonize/whatsmeow (WhatsApp says "client outdated", protocol changes)

needs: Python 3.10+ (picks python3.13..3.10 from PATH when this one is older) and the system
libmagic - macOS: brew install libmagic · Debian/Ubuntu: sudo apt install libmagic1 python3-venv.
neonize ships whatsmeow (Go) as a native library inside the wheel - no Go toolchain needed.
"""


def add_args(p):
    p.add_argument("--upgrade", action="store_true", help="upgrade the packages if already installed")


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        tail = (r.stderr or r.stdout).strip().splitlines()[-5:]
        raise CliError(f"{' '.join(cmd[:3])} failed:\n" + "\n".join(tail))
    return r.stdout.strip()


def _base_python():
    if sys.version_info >= (3, 10):
        return sys.executable
    for name in PYTHONS:
        if shutil.which(name):
            return shutil.which(name)
    raise UsageError(f"neonize needs Python 3.10+, found {sys.version.split()[0]} only - install a newer python3")


def _py(venv):
    return Path(venv) / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def install(note, upgrade=False):
    """venv + packages -> {venv, python, neonize}; `deps` and the auto-upgrade on "client outdated" (`heal`)."""
    venv = config.HOME / "venv"
    py = _py(venv)
    if py.exists():
        ver = _run([str(py), "-c", "import sys; print(sys.version_info >= (3, 10))"])
        if ver != "True":
            note(f"{venv} has Python < 3.10 - recreating it")
            shutil.rmtree(venv)
    if not py.exists():
        note(f"creating {venv}")
        _run([_base_python(), "-m", "venv", str(venv)])
    note("installing " + " ".join(PACKAGES) + " (first time: ~1 min, ~100 MB)")
    _run([str(py), "-m", "pip", "install", "-q", *(["-U"] if upgrade else []), *PACKAGES])
    r = subprocess.run([str(py), "-c", "import logging, sys; logging.disable(logging.CRITICAL); import neonize.client; "
                        "from importlib.metadata import version; print(version('neonize')); "
                        "print(sys.version.split()[0])"], capture_output=True, text=True)
    if r.returncode:
        err = (r.stderr or "").strip().splitlines()[-1:] or ["?"]
        if "magic" in err[0]:
            raise UsageError("neonize installed, but the system libmagic is missing - macOS: brew install libmagic · "
                             "Debian/Ubuntu: sudo apt install libmagic1; then: wa-cli deps")
        raise CliError(f"neonize installed but does not import: {err[0]}")
    neo, pyver = r.stdout.strip().splitlines()[-2:]
    return {"venv": str(venv), "python": pyver, "neonize": neo}


def run(ctx, args):
    ctx.write([install(ctx.note, args.upgrade)], FIELDS, receipt=True)


def _installed():
    try:
        return metadata.version("neonize")
    except metadata.PackageNotFoundError:
        return None


def heal(argv, note):
    """WhatsApp said "client outdated": `deps --upgrade` once, then re-run the same command under the venv.
    Returns None when it cannot help (already tried, upgrade failed, no newer neonize) - the caller shows the error."""
    if os.environ.get(GUARD):
        note("still outdated right after the auto-upgrade")
        return None
    old = _installed()
    note(f"WhatsApp says this client is outdated - upgrading neonize {old or '?'}")
    try:
        new = install(note, upgrade=True)
    except CliError as e:
        note(f"auto-upgrade failed: {e}")
        return None
    if new["neonize"] == old:
        note(f"neonize {old} is the newest release - nothing to upgrade to yet")
        return None
    note(f"neonize {old or '?'} -> {new['neonize']}; re-running the command")
    os.environ[GUARD] = "1"
    cmd = [str(_py(new["venv"])), str(ENTRY), *argv]
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":  # no real exec on Windows (same as wa-cli.py)
        return subprocess.call(cmd)
    os.execv(cmd[0], cmd)
