"""Default attachment dir: per-user, private, never someone else's dir."""
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401  (sys.path, env)
from src.core import paths

POSIX = hasattr(os, "getuid")


class TestDownloads(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gmail-dl-test-"))
        self.env = mock.patch.dict(os.environ, {"GMAIL_DOWNLOADS": ""})
        self.env.start()
        self.td = mock.patch.object(tempfile, "gettempdir", return_value=str(self.tmp))
        self.td.start()
        self.user = mock.patch.object(paths, "_user", return_value="alice")
        self.user.start()

    def tearDown(self):
        self.user.stop(); self.td.stop(); self.env.stop()

    def mode(self, p):
        return stat.S_IMODE(p.stat().st_mode)

    def test_default_is_per_user_and_private(self):
        p = paths.downloads()
        self.assertEqual(p, self.tmp / "gmail-alice")
        self.assertTrue(p.is_dir())
        if POSIX:
            self.assertEqual(self.mode(p), 0o700)
            self.assertEqual(p.stat().st_uid, os.getuid())
        self.assertEqual(paths.downloads(), p)  # reused

    @unittest.skipUnless(POSIX, "modes")
    def test_own_loose_dir_is_tightened(self):
        p = self.tmp / "gmail-alice"
        p.mkdir(); os.chmod(p, 0o775)
        self.assertEqual(paths.downloads(), p)
        self.assertEqual(self.mode(p), 0o700)

    @unittest.skipUnless(POSIX, "uid")
    def test_foreign_owned_dir_is_not_written_into(self):
        p = self.tmp / "gmail-alice"
        p.mkdir(); os.chmod(p, 0o775)
        notes = []
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 4242):
            got = paths.downloads(notes.append)
        self.assertNotEqual(got, p)
        self.assertEqual(got.parent, self.tmp)
        self.assertTrue(got.name.startswith("gmail-alice-"))
        self.assertEqual(self.mode(got), 0o700)
        self.assertEqual(self.mode(p), 0o775)  # the foreign dir is left alone
        self.assertIn("not a private dir", notes[0])

    @unittest.skipUnless(POSIX, "symlink")
    def test_symlink_is_not_followed(self):
        other = self.tmp / "elsewhere"; other.mkdir()
        (self.tmp / "gmail-alice").symlink_to(other)
        got = paths.downloads()
        self.assertNotEqual(got.resolve(), other.resolve())
        self.assertEqual(self.mode(got), 0o700)

    def test_env_override_used_as_is(self):
        d = self.tmp / "mine"
        with mock.patch.dict(os.environ, {"GMAIL_DOWNLOADS": str(d)}):
            self.assertEqual(paths.downloads(), d)

    def test_user_name_sanitized(self):
        self.user.stop()
        with mock.patch("getpass.getuser", return_value="DOM\\bob smith"):
            self.assertEqual(paths._user(), "DOM_bob_smith")
        self.user.start()


if __name__ == "__main__":
    unittest.main()
