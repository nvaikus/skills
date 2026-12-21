import os
import plistlib
import shlex
from unittest import mock

import base
import identity
import notify
import store
import taskdef
from notify import desktop_linux, desktop_mac, desktop_win, teams, telegram


def msg(status="failed", sound="Blow"):
    t = taskdef.from_text("job", f'schedule: "0 9 * * *"\ncommand: x\nsound: {sound}\n')
    return notify.Message(t, {"status": status, "durationSec": 3.2, "runId": "20260101-090000-1"}, None)


class Gate(base.Case):
    def test_wanted(self):
        self.assertFalse(notify.wanted("off", "failed"))
        self.assertTrue(notify.wanted("on", "success"))
        self.assertTrue(notify.wanted("failure", "killed"))
        self.assertFalse(notify.wanted("failure", "success"))

    def test_dispatch_isolates_channel_crash(self):
        t = taskdef.from_text("job", 'schedule: "0 9 * * *"\ncommand: x\nnotify: on\n')
        boom = mock.Mock(send=mock.Mock(side_effect=RuntimeError("x")))
        ok = mock.Mock()
        with mock.patch.object(notify, "channel", side_effect=lambda n: boom if n == "desktop" else ok):
            notify.dispatch(t, {"status": "success", "runId": "r"})
        self.assertEqual(ok.send.call_count, len(notify.CHANNELS) - 1)  # every other channel still ran
        self.assertIn("desktop channel crashed", notify.log_path().read_text())


class Linux(base.Case):
    def test_argv(self):
        self.assertEqual(desktop_linux.argv(msg()),
                         ["notify-send", "--app-name", identity.TITLE, "--urgency", "critical", "--", "job",
                          msg().body])
        self.assertNotIn("--urgency", desktop_linux.argv(msg("success")))

    def test_headless_is_a_noop_with_note(self):
        self.fake_bin("systemctl", "echo LANG=C\n")
        self.fake_bin("notify-send", f"touch {self.tmp}/sent\n")
        desktop_linux.send(msg())
        self.assertFalse((self.tmp / "sent").exists())
        self.assertIn("no desktop session", notify.log_path().read_text())

    def test_display_from_user_manager(self):
        self.fake_bin("systemctl", "echo WAYLAND_DISPLAY=wayland-0; echo XDG_RUNTIME_DIR=/run/user/1\n")
        self.fake_bin("notify-send", f'echo "$WAYLAND_DISPLAY $*" > {self.tmp}/sent\n')
        desktop_linux.send(msg())
        self.assertTrue((self.tmp / "sent").read_text().startswith("wayland-0 --app-name"))


class Mac(base.Case):
    def test_argv(self):
        a = desktop_mac.argv("/x/notifier", msg(sound="Glass"))
        self.assertEqual(a[0], "/x/notifier")
        self.assertEqual(a[-4:], ["--", "job", msg().body, "Glass"])
        self.assertEqual(desktop_mac.argv("/x", msg(sound="off"))[-1], "")

    def test_conf_and_crumb(self):
        conf = desktop_mac.conf_text()
        self.assertIn(f"CM_ENTRY={shlex.quote(str(identity.ENTRY))}", conf)
        self.assertIn(f"CM_PORT={identity.UI_PORT}", conf)
        self.assertIn("last-notify.json", conf)
        self.assertIn("notify-click.json", conf)
        desktop_mac.write_crumb("job", "r1")
        self.assertIn('"runId": "r1"', desktop_mac.crumb_path().read_text())

    def test_marker_and_plist(self):
        mark = desktop_mac.marker()
        self.assertRegex(mark, r"^\d+\.([0-9a-f]{12}|noicon)$")
        d = plistlib.loads(desktop_mac.info_plist(mark))
        self.assertEqual(d["CFBundleIdentifier"], identity.NOTIFIER_ID)
        self.assertEqual(d["CFBundleVersion"], mark)
        self.assertTrue(d["LSUIElement"])
        self.assertFalse(identity.NOTIFIER_ID.startswith(identity.LAUNCHD_PREFIX))


class Win(base.Case):
    def test_argv_env(self):
        argv, env = desktop_win.argv_env(msg())
        self.assertEqual(argv[0].lower().rstrip(".exe")[-10:], "powershell")
        self.assertEqual((env["CM_TITLE"], env["CM_BODY"]), ("job", msg().body))


class Teams(base.Case):
    def test_off_without_config(self):
        self.assertFalse(teams.settings({}))

    def test_argv(self):
        cfg = {"teams": "on", "teams_team": "T", "teams_channel": "C"}
        s = teams.settings(cfg)
        self.assertTrue(s)
        a = teams.argv(s, msg())
        self.assertIn("channel-post", " ".join(a))
        self.assertIn("job", " ".join(a))


class Telegram(base.Case):
    def test_off_unless_on(self):
        self.assertFalse(telegram.settings({}))
        self.assertFalse(telegram.settings({"teams": "on"}))

    def test_argv_and_text(self):
        s = telegram.settings({"telegram": "on", "telegram_topic": "Jobs", "claude_tg": "/x/claude-tg"})
        self.assertEqual(telegram.argv(s), ["/x/claude-tg", "notify", "--html", "--topic", "Jobs"])
        s = telegram.settings({"telegram": "on", "claude_tg": "/x/claude-tg"})
        self.assertEqual(telegram.argv(s), ["/x/claude-tg", "notify", "--html"])
        t = telegram.text(msg())
        self.assertIn("<b>job</b>", t)
        self.assertIn("exit", t)

    def test_task_topic_wins(self):
        t = taskdef.from_text("job", 'schedule: "0 9 * * *"\ncommand: x\ntelegram_topic: finance\n')
        m = notify.Message(t, {"status": "failed", "durationSec": 1, "runId": "r"}, None)
        cfg = {"telegram": "on", "telegram_topic": "system", "claude_tg": "/x/claude-tg"}
        with mock.patch.object(notify, "config", return_value=cfg), \
                mock.patch.object(telegram.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            telegram.send(m)
            telegram.send(msg())
        self.assertEqual(run.call_args_list[0].args[0][-2:], ["--topic", "finance"])
        self.assertEqual(run.call_args_list[1].args[0][-2:], ["--topic", "system"])


class Streak(base.Case):
    """notify_after: one notice when a failure streak reaches it, one on recovery."""

    def setUp(self):
        super().setUp()
        self.sent, self.n = [], 0

    def task(self, extra="", name="job"):
        self.write_task(name, f'schedule: "*/5 * * * *"\ncommand: x\n{extra}')
        return taskdef.load(name)

    def finish(self, task, status):
        """One finished run on disk, then dispatch; returns the bodies sent to the desktop channel."""
        self.n += 1
        rid = f"20261221-12{self.n:02d}00-1"
        rdir = store.run_dir(task.name, rid)
        rdir.mkdir(parents=True)
        (rdir / "output.log").write_text("boom\n", encoding="utf-8")
        meta = {"task": task.name, "runId": rid, "trigger": "schedule", "status": status,
                "start": f"2026-12-21T12:{self.n:02d}:00+00:00", "durationSec": 1.0,
                "exitCode": 0 if status == "success" else 1}
        store.write(rdir, meta)
        store.prune(task.name, task.keep)  # as the runner does, before it notifies
        before = len(self.sent)
        rec = mock.Mock(send=lambda m: self.sent.append(m))
        with mock.patch.object(notify, "channel", side_effect=lambda n: rec if n == "desktop" else mock.Mock()):
            notify.dispatch(task, meta, rdir / "output.log")
        return [m.body for m in self.sent[before:]]

    def test_default_1_notifies_first_failure_once(self):
        t = self.task()
        self.assertEqual(t.notify_after, 1)
        self.assertEqual(self.finish(t, "failed"), ["❌ failed in 1.0s"])
        self.assertEqual(self.finish(t, "timeout"), [])
        self.assertEqual(self.finish(t, "failed"), [])
        self.assertEqual(len(self.finish(t, "success")), 1)

    def test_below_threshold_is_silent(self):
        t = self.task("notify_after: 3\n")
        self.assertEqual(self.finish(t, "failed") + self.finish(t, "failed"), [])

    def test_threshold_notifies_once_then_silent(self):
        t = self.task("notify_after: 3\n")
        out = [self.finish(t, s) for s in ("failed", "failed", "timeout", "failed", "skipped", "failed")]
        self.assertEqual(out, [[], [], ["⏱️ timeout in 1.0s"], [], [], []])
        notified = [m.get("notified") for m in store.recent("job")]
        self.assertEqual(notified, [None, None, None, True, None, None])  # newest first: the 3rd run

    def test_success_after_notified_streak_recovers_once(self):
        t = self.task("notify_after: 3\n")
        for _ in range(4):
            self.finish(t, "failed")
        out = self.finish(t, "success")
        self.assertEqual(len(out), 1)
        self.assertRegex(out[0], r"^✅ recovered after 4 failed runs \(since (2026-12-21 )?\d\d:\d\d\)$")
        self.assertFalse(self.sent[-1].with_output)
        self.assertEqual(self.finish(t, "success"), [])               # no streak any more
        self.assertEqual(self.finish(t, "failed"), [])                # a new streak counts from 1
        self.assertEqual(self.finish(t, "failed"), [])
        self.assertEqual(self.finish(t, "failed"), ["❌ failed in 1.0s"])

    def test_success_after_silent_streak_is_silent(self):
        t = self.task("notify_after: 3\n")
        self.assertEqual([self.finish(t, s) for s in ("failed", "failed", "success", "success")], [[], [], [], []])

    def test_streak_ignores_stopped_and_counts_killed(self):
        t = self.task("notify_after: 3\n")
        out = [self.finish(t, s) for s in ("failed", "stopped", "killed", "failed")]
        self.assertEqual([out[0], out[2], out[3]], [[], [], ["❌ failed in 1.0s"]])  # stopped: gate unchanged

    def test_notify_on_recovery_replaces_success_message(self):
        t = self.task("notify: on\nnotify_after: 2\n")
        out = [self.finish(t, s) for s in ("success", "failed", "failed", "failed", "success", "success")]
        self.assertEqual(out[0], ["✅ success in 1.0s"])
        self.assertEqual(out[1:4], [[], ["❌ failed in 1.0s"], []])
        self.assertTrue(out[4][0].startswith("✅ recovered after 3 failed runs"))
        self.assertTrue(self.sent[-2].with_output)                     # stands in for the success message
        self.assertEqual(out[5], ["✅ success in 1.0s"])

    def test_off_stays_silent_and_unmarked(self):
        t = self.task("notify: off\nnotify_after: 2\n")
        self.assertEqual([self.finish(t, s) for s in ("failed", "failed", "success")], [[], [], []])
        self.assertFalse(any(m.get("notified") for m in store.recent("job")))

    def test_recovery_when_history_pruned_past_the_notice(self):
        t = self.task("notify_after: 2\nkeep: 3\n")
        self.assertEqual([len(self.finish(t, "failed")) for _ in range(5)], [0, 1, 0, 0, 0])
        self.assertFalse(any(m.get("notified") for m in store.recent("job")))  # pruned with the oldest runs
        self.assertRegex(self.finish(t, "success")[0], r"^✅ recovered after 2\+ failed runs \(since .* or earlier\)$")

    def test_channels_render_recovery_short(self):
        t = self.task("notify_after: 1\ntelegram_topic: ops\n")
        self.finish(t, "failed")
        self.finish(t, "success")
        rec = self.sent[-1]
        tg = telegram.text(rec)
        self.assertTrue(tg.startswith("<b>job</b> — ✅ recovered after 1 failed run (since"))
        self.assertNotIn("<pre>", tg)
        self.assertIn("exit 0", tg)
        self.assertTrue(teams.subject(rec).startswith("job — ✅ recovered"))
        self.assertNotIn("codeblock", teams.body(rec))
        fail = self.sent[0]
        self.assertIn("<pre>boom</pre>", telegram.text(fail))         # failures keep output first
        self.assertEqual(telegram.text(fail).split("\n")[0], "<b>job</b> — ❌ failed in 1.0s")

    def test_runner_marks_the_notified_run(self):
        import runner
        self.write_task("real", 'schedule: "0 9 * * *"\ncommand: echo boom; exit 3\n')
        rec = mock.Mock()
        with mock.patch.object(notify, "channel", side_effect=lambda n: rec if n == "desktop" else mock.Mock()):
            runner.exec_task("real")
        self.assertEqual(rec.send.call_count, 1)
        self.assertTrue(store.recent("real", 1)[0]["notified"])


if __name__ == "__main__":
    import unittest
    unittest.main()
