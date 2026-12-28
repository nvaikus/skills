"""Login QR drawing. Run: python3 -m unittest discover -s dev/tests
Tests against the real qrcode package skip without it; ~/.tg-cli/venv/bin/python has it."""
import io
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.api import auth  # noqa: E402
from src.core.errors import CliError  # noqa: E402

try:
    import qrcode
except ImportError:
    qrcode = None

URL = "tg://login?token=" + "A1b2-_C3" * 5 + "xyz"  # dummy, 60 chars like the real one


def decode(text):
    """Drawn lines -> matrix (True = dark); fails on anything but coloured two-space modules."""
    rows = []
    for line in text.splitlines():
        assert re.fullmatch(r"(\x1b\[4[07]m  )+\x1b\[0m", line), repr(line)
        rows.append([c == "0" for c in re.findall(r"\x1b\[4([07])m  ", line)])
    return rows


def show(term, url=URL):
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"TERM": term}):
        auth._show_qr(url, out)
    return out.getvalue()


class ConsoleQr(unittest.TestCase):
    MATRIX = [[False] * 4, [False, True, False, False], [False, False, True, False], [False] * 4]

    def draw(self, size):
        out = io.StringIO()
        out.fileno = lambda: 2
        with mock.patch.object(auth.os, "get_terminal_size", return_value=os.terminal_size(size)):
            auth._console_qr(self.MATRIX, out)
        return out.getvalue()

    def test_round_trip_and_exact_fit(self):
        self.assertEqual(decode(self.draw((8, 5))), self.MATRIX)

    def test_unknown_size_draws(self):
        self.assertEqual(decode(self.draw((0, 0))), self.MATRIX)

    def test_too_small_hints_phone(self):
        for size in ((8, 4), (7, 5)):
            with self.assertRaises(CliError) as e:
                self.draw(size)
            self.assertIn("tg-cli login --phone", str(e.exception))
            self.assertNotIn("\n", str(e.exception))


@unittest.skipUnless(qrcode, "qrcode not installed")
class RealQr(unittest.TestCase):
    def test_linux_console(self):
        text = show("linux")
        self.assertFalse(set(text) & {"\u2580", "\u2584"})
        self.assertLessEqual(len(text.splitlines()), 45)
        self.assertNotIn(URL, text)
        got = decode(text)
        q = qrcode.QRCode(border=0)
        q.add_data(URL)
        want = q.get_matrix()
        self.assertEqual([r[2:-2] for r in got[2:-2]], want)
        edge = got[:2] + got[-2:] + [r[:2] + r[-2:] for r in got]
        self.assertFalse(any(any(r) for r in edge), "border must be light")

    def test_other_terminals_unchanged(self):
        q = qrcode.QRCode(border=1)
        q.add_data(URL)
        want = io.StringIO()
        q.print_ascii(out=want, invert=True)
        self.assertEqual(show("xterm-256color"), want.getvalue())


if __name__ == "__main__":
    unittest.main()
