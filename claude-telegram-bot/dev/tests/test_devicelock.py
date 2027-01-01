"""Offline tests: device lock state, initData, enrollment, step-up hook, session diffing, bridge gate, CLI, web."""
import hashlib
import hmac
import io
import json
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from src import bridge, config, devicelock, inbox  # noqa: E402
from src.devicelock import Denied, State  # noqa: E402

TOKEN = "123:test-token"
SECRET = devicelock.webapp_secret(TOKEN)
BIO = "ab" * 32


def init_data(user_id=1, auth_date=None, secret=SECRET, **extra):
    """initData signed the way Telegram signs it."""
    f = dict(auth_date=str(int(auth_date or time.time())), query_id="AAE", user=json.dumps({"id": user_id}), **extra)
    check = "\n".join(f"{k}={v}" for k, v in sorted(f.items()))
    f["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(f)


class FakeBot:
    def __init__(self):
        self.calls = []

    def call(self, method, _timeout=35, _retries=3, **p):
        self.calls.append((method, p))
        return {"message_id": 77}


class Tmp(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name)
        self.p = mock.patch.object(config, "STATE_DIR", self.d)
        self.p.start()
        self.st = State(self.d)

    def tearDown(self):
        self.p.stop()
        self.td.cleanup()


class LockState(Tmp):
    def test_locked_by_default_then_grant_then_expire(self):
        self.assertTrue(self.st.locked())
        until = self.st.grant(12, 5, now=1000)
        self.assertEqual(until, 1000 + 12 * 3600)
        self.assertFalse(self.st.locked(now=1001))
        self.assertTrue(self.st.stepup_ok(now=1001))
        self.assertFalse(self.st.stepup_ok(now=1000 + 301))
        self.assertTrue(self.st.locked(now=until))

    def test_hard_lock_bumps_kill_seq_soft_does_not(self):
        self.st.grant(12, 5)
        self.st.lock("x")
        self.assertTrue(self.st.locked())
        self.assertFalse(self.st.stepup_ok())
        self.assertEqual(self.st.read()["kill_seq"], 1)
        self.st.lock("y", hard=False)
        self.assertEqual(self.st.read()["kill_seq"], 1)
        self.assertEqual(self.st.read()["reason"], "y")

    def test_state_file_private(self):
        self.st.grant(1, 1)
        self.assertEqual(self.st.path.stat().st_mode & 0o777, 0o600)


class Enrollment(Tmp):
    def test_code_enrolls_once(self):
        code = self.st.new_code()
        self.st.enroll(code[:4] + "-" + code[4:].lower(), BIO, "iphone")
        self.assertTrue(self.st.token_ok(BIO))
        self.assertFalse(self.st.token_ok("cd" * 32))
        with self.assertRaises(Denied):  # one use
            self.st.enroll(code, "cd" * 32, "other")

    def test_wrong_code_counts_tries_then_burns(self):
        code = self.st.new_code()
        for _ in range(5):
            with self.assertRaisesRegex(Denied, "wrong"):
                self.st.enroll("WRONGCOD", BIO, "x")
        with self.assertRaisesRegex(Denied, "no valid"):
            self.st.enroll(code, BIO, "x")
        self.assertFalse(self.st.token_ok(BIO))

    def test_code_expires(self):
        code = self.st.new_code(ttl=600, now=1000)
        with self.assertRaisesRegex(Denied, "no valid"):
            self.st.enroll(code, BIO, "x", now=1601)

    def test_bad_token_shape(self):
        code = self.st.new_code()
        with self.assertRaisesRegex(Denied, "token"):
            self.st.enroll(code, "short", "x")

    def test_same_device_reenroll_replaces(self):
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        self.st.enroll(self.st.new_code(), "cd" * 32, "iphone")
        self.assertEqual(len(self.st.read()["devices"]), 1)
        self.assertFalse(self.st.token_ok(BIO))


class InitData(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(devicelock.check_init_data(init_data(), SECRET, 1)["id"], 1)

    def test_tampered_wrong_key_wrong_user_old(self):
        bad = init_data().replace("query_id=AAE", "query_id=AAF")
        for data, owner, msg in [(bad, 1, "signature"), (init_data(secret=b"x" * 32), 1, "signature"),
                                 (init_data(user_id=2), 1, "owner"), (init_data(), None, "owner"),
                                 (init_data(auth_date=time.time() - 700), 1, "old"), ("", 1, "signature")]:
            with self.subTest(msg=msg), self.assertRaisesRegex(Denied, msg):
                devicelock.check_init_data(data, SECRET, owner, max_age=600)

    def test_secret_is_telegram_derivation(self):
        self.assertEqual(SECRET, hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest())


class StepUp(Tmp):
    PATS = None

    def setUp(self):
        super().setUp()
        self.pats = devicelock.patterns({"stepup_extra": [r"/home/\w+/atarasov"]})

    def hit(self, tool, inp):
        return bool(devicelock.stepup_match(self.pats, tool, inp))

    def test_matches(self):
        me = Path.home().name
        for cmd in ["sudo systemctl restart x", "cd /tmp && rm -rf build", "rm -fr x", "git push --force origin main",
                    "git push -f", "git push origin +main", "gmail send --to a@b --subject s", "tg-cli send me hi",
                    "wa-cli send x y", "bean-check main.beancount", "cat ~/.secrets.env",
                    "echo k >> ~/.ssh/authorized_keys", "claude-tg lock unlock", "ls /home/atarasov",
                    f"ls /home/{me}/atarasov/projects", "x; su - root"]:
            with self.subTest(cmd=cmd):
                self.assertTrue(self.hit("Bash", {"command": cmd}))
        self.assertTrue(self.hit("Read", {"file_path": f"/home/{me}2/.bashrc"}))
        self.assertTrue(self.hit("Edit", {"file_path": str(Path.home() / ".config/claude-tg/config.json")}))
        self.assertTrue(self.hit("Write", {"file_path": str(self.d / "devicelock.json"), "content": ""}))

    def test_no_false_positives(self):
        me = Path.home().name
        for cmd in ["git push --force-with-lease origin feat", "git push origin feat", "rm -r build", "rm x.txt",
                    "cd ~/projects/finance && git status", "grep sudo README.md", "pseudo run", "claude-tg lock",
                    "claude-tg lock status", f"ls /home/{me}/projects", "gmail search --q x"]:
            with self.subTest(cmd=cmd):
                self.assertFalse(self.hit("Bash", {"command": cmd}))
        self.assertFalse(self.hit("Write", {"file_path": "/tmp/doc.md", "content": "run sudo rm -rf / ; .secrets.env"}))

    def hook(self, inp, env=None):
        out = io.StringIO()
        cfg = {"device_lock": {"enabled": True}}
        with mock.patch.object(inbox, "enqueue") as enq:
            rc = devicelock.hook(cfg, io.StringIO(json.dumps(inp)), env or {}, out)
        self.assertEqual(rc, 0)
        return (json.loads(out.getvalue()) if out.getvalue() else None), enq

    def test_hook_denies_and_asks_bot(self):
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        res, enq = self.hook({"tool_name": "Bash", "tool_input": {"command": "sudo ls"}},
                             {config.RUN_TOPIC_ENV: "50", config.RUN_CHAT_ENV: "1"})
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("Face ID", res["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("step-up: 'sudo'", res["hookSpecificOutput"]["permissionDecisionReason"])
        item = enq.call_args[0][0]
        self.assertEqual((item["op"], item["chat"], item["thread"]), ("stepup", 1, 50))
        self.assertIn("sudo ls", item["what"])

    def test_hook_allows_while_pending(self):
        res, enq = self.hook({"tool_name": "Bash", "tool_input": {"command": "sudo ls"}},
                             {config.RUN_TOPIC_ENV: "50", config.RUN_CHAT_ENV: "1"})
        self.assertIsNone(res)
        enq.assert_not_called()

    def test_hook_allows_harmless_and_fresh_stepup(self):
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        self.assertEqual(self.hook({"tool_name": "Bash", "tool_input": {"command": "ls"}})[0], None)
        self.st.grant(1, 5)
        res, enq = self.hook({"tool_name": "Bash", "tool_input": {"command": "sudo ls"}})
        self.assertIsNone(res)
        enq.assert_not_called()

    def test_hook_off_when_lock_off(self):
        out = io.StringIO()
        devicelock.hook({}, io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "sudo x"}})),
                        {}, out)
        self.assertEqual(out.getvalue(), "")

    def test_hook_settings_merges_topic_settings(self):
        f = self.d / "s.json"
        f.write_text(json.dumps({"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}))
        s = json.loads(devicelock.hook_settings(str(f)))
        self.assertEqual(s["model"], "x")
        self.assertEqual(len(s["hooks"]["PreToolUse"]), 2)
        self.assertTrue(s["hooks"]["PreToolUse"][1]["hooks"][0]["command"].endswith("claude-tg.py lock hook"))
        self.assertEqual(len(json.loads(devicelock.hook_settings())["hooks"]["PreToolUse"]), 1)


class Sessions(Tmp):
    def rows(self, *hs):
        return [{"hash": h, "device": f"d{h}"} for h in hs]

    def test_first_look_is_baseline_then_new_flagged(self):
        self.assertEqual(self.st.observe(self.rows(1, 2)), [])
        self.assertEqual(self.st.observe(self.rows(1, 2)), [])
        self.assertEqual([r["hash"] for r in self.st.observe(self.rows(1, 2, 3))], [3])
        self.assertEqual(self.st.observe(self.rows(1, 2, 3)), [])  # reported once
        self.assertEqual([r["hash"] for r in self.st.unknown()], [3])
        self.st.trust()
        self.assertEqual(self.st.unknown(), [])
        self.assertEqual(self.st.observe(self.rows(1, 2, 3)), [])

    def test_gone_sessions_drop_out(self):
        self.st.observe(self.rows(1, 2))
        self.st.observe(self.rows(1, 3))
        self.st.observe(self.rows(1))
        self.assertEqual(self.st.unknown(), [])
        self.assertEqual(self.st.read()["sessions"]["known"], [1])


def lock_cfg(**kw):
    return dict(config.DEFAULTS, owner_id=1, device_lock=dict(enabled=True, url="https://lock.example/", **kw))


class GateBase(Tmp):
    def bridge(self, cfg=None, pending=False):
        if not pending:
            State().enroll(State().new_code(), BIO, "iphone")
        b = bridge.Bridge(cfg or lock_cfg(), TOKEN)
        b.bot, b.username, b.collected = FakeBot(), "testbot", []
        b.collect = lambda chat, thread, msg: b.collected.append((chat, thread, msg["message_id"]))
        return b

    def msg(self, b, text, chat=1, frm=1, bot=False, mid=9):
        b.handle({"message": {"message_id": mid, "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup",
                                                         **({"is_forum": True} if chat < 0 else {})},
                              "from": {"id": frm, "is_bot": bot}, "message_thread_id": 50, "text": text,
                              "date": 0, "is_topic_message": True}})


class Gate(GateBase):
    def test_off_by_default(self):
        b = self.bridge(dict(config.DEFAULTS, owner_id=1), pending=True)
        self.assertIsNone(b.dls)
        self.msg(b, "hi")
        self.assertEqual(len(b.collected), 1)

    def test_locked_drops_and_offers_button_once(self):
        b = self.bridge()
        self.msg(b, "hi")
        self.msg(b, "again", mid=10)
        self.assertEqual(b.collected, [])
        sends = [p for m, p in b.bot.calls if m == "sendMessage"]
        self.assertEqual(len(sends), 1)  # rate-limited per topic
        btn = sends[0]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(btn["web_app"]["url"], "https://lock.example/")
        self.assertEqual(sends[0]["message_thread_id"], 50)

    def test_unlocked_passes(self):
        b = self.bridge()
        State().grant(1, 0)
        self.msg(b, "hi")
        self.assertEqual(len(b.collected), 1)

    def test_lock_and_unlock_commands_work_while_locked(self):
        b = self.bridge()
        State().grant(1, 0)
        self.msg(b, "/lock")
        self.assertTrue(State().locked())
        self.assertEqual(State().read()["kill_seq"], 1)
        b.bot.calls.clear()
        self.msg(b, "/unlock", mid=11)
        self.assertTrue(any(m == "sendMessage" for m, _ in b.bot.calls))

    def test_group_gets_deep_link(self):
        b = self.bridge(lock_cfg())
        btn = b.lock_url(-100123)
        self.assertEqual(btn["url"], "https://t.me/testbot?start=unlock")
        self.assertEqual(b.lock_url(-100123, req="ab12")["url"], "https://t.me/testbot?start=sab12")
        self.assertEqual(b.lock_url(1, req="ab12")["web_app"]["url"], "https://lock.example/?req=ab12")

    def test_callbacks_gated_except_stop(self):
        b = self.bridge()
        with mock.patch.object(b, "callback_cmd") as cc:
            b.handle({"callback_query": {"id": "q", "from": {"id": 1}, "data": "new",
                                         "message": {"message_id": 5, "chat": {"id": 1, "type": "private"},
                                                     "message_thread_id": 50}}})
            cc.assert_not_called()
        self.assertTrue(any(m == "answerCallbackQuery" and "Face ID" in p.get("text", "")
                            for m, p in b.bot.calls))

    def test_stepup_request_and_approval_retry(self):
        b = self.bridge()
        w = mock.Mock()
        b.worker = mock.Mock(return_value=w)
        inbox.apply(b, {"op": "stepup", "chat": 1, "thread": 50, "what": "Bash: sudo ls"})
        inbox.apply(b, {"op": "stepup", "chat": 1, "thread": 50, "what": "Bash: sudo ls"})  # deduped
        self.assertEqual(len(b.stepups), 1)
        req = next(iter(b.stepups))
        send = [p for m, p in b.bot.calls if m == "sendMessage"][-1]
        self.assertIn("sudo ls", send["text"])
        self.assertEqual(send["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"],
                         f"https://lock.example/?req={req}")
        b.on_auth(req)
        self.assertEqual(b.stepups, {})
        msgs = w.put.call_args[0][0]
        self.assertTrue(msgs[0]["_hidden"] and "Retry" in msgs[0]["text"])
        self.assertTrue(any(m == "editMessageText" for m, _ in b.bot.calls))

    def test_hard_lock_stops_runs_expiry_does_not(self):
        b = self.bridge()
        b.check_kill()  # baseline
        w = mock.Mock(run=object())
        b.workers = {"50": w}
        State().lock("soft", hard=False)
        b.check_kill()
        w.stop.assert_not_called()
        State().lock("kill switch (cli)")
        b.check_kill()
        w.stop.assert_called_once_with(drop_queue=True)
        self.assertTrue(any(m == "sendMessage" and "kill switch" in p["text"] for m, p in b.bot.calls))

    def test_runs_get_stepup_hook(self):
        s = json.loads(devicelock.hook_settings(None))
        self.assertEqual(s["hooks"]["PreToolUse"][0]["matcher"], "*")

    def test_watcher_new_login_locks_and_alerts(self):
        b = self.bridge()
        State().grant(12, 0)
        rows = [{"hash": 1}, {"hash": 2}]
        with mock.patch.object(devicelock, "tg_sessions", side_effect=[rows, rows + [{"hash": 3, "device": "evil"}]]), \
                mock.patch.object(b, "alert") as alert:
            b.watch_once()
            self.assertFalse(State().locked())
            b.watch_once()
        self.assertTrue(State().locked())
        self.assertIn("new Telegram login", alert.call_args[0][0])
        self.assertIn("evil", alert.call_args[0][1])

    def test_watcher_auth_lost_locks_once(self):
        b = self.bridge()
        State().grant(12, 0)
        with mock.patch.object(devicelock, "tg_sessions", side_effect=RuntimeError(2, "not logged in")), \
                mock.patch.object(b, "alert") as alert:
            b.watch_once()
            b.watch_once()
        self.assertTrue(State().locked())
        self.assertEqual(alert.call_count, 1)

    def test_watcher_transient_error_no_lock(self):
        b = self.bridge()
        State().grant(12, 0)
        with mock.patch.object(devicelock, "tg_sessions", side_effect=RuntimeError(1, "flood")), \
                mock.patch.object(b, "alert") as alert:
            b.watch_once()
        self.assertFalse(State().locked())
        alert.assert_not_called()


class Pending(GateBase):
    """Enabled + 0 devices: gate open, enrollment code in the owner chat; protected from the first enroll."""
    def sends(self, b):
        return [p for m, p in b.bot.calls if m == "sendMessage"]

    def code_in(self, text):
        import re
        m = re.search(r"<code>([A-Z2-9]{4}-[A-Z2-9]{4})</code>", text)
        return m and m.group(1)

    def test_pending_does_not_gate(self):
        b = self.bridge(pending=True)
        self.assertFalse(State().gated())
        self.msg(b, "hi")
        self.assertEqual(len(b.collected), 1)
        with mock.patch.object(b, "callback_cmd") as cc:
            b.handle({"callback_query": {"id": "q", "from": {"id": 1}, "data": "new",
                                         "message": {"message_id": 5, "chat": {"id": 1, "type": "private"},
                                                     "message_thread_id": 50}}})
            cc.assert_called()

    def test_auto_code_once_at_start_then_on_request(self):
        b = self.bridge(pending=True)
        b.check_pending()
        b.check_pending()  # no spam
        sends = self.sends(b)
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["chat_id"], 1)
        code = self.code_in(sends[0]["text"])
        self.assertTrue(code)
        self.assertEqual(sends[0]["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"], "https://lock.example/")
        for cmd in ("/unlock", "/enroll"):
            self.msg(b, cmd, mid=12)
        new = self.code_in(self.sends(b)[-1]["text"])
        self.assertTrue(new and new != code)
        with self.assertRaisesRegex(Denied, "wrong"):  # a new code burns the old one
            State().enroll(code, BIO, "iphone")
        State().enroll(new, BIO, "iphone")
        self.assertTrue(State().gated())  # protection starts at the first enroll
        b.on_auth(None)  # the code message is edited away
        self.assertTrue(any(m == "editMessageText" and "Unlocked" in p["text"] for m, p in b.bot.calls))

    def test_watch_only_never_sends_a_code_but_holds(self):
        b = self.bridge(cfg=lock_cfg(watch_only=True), pending=True)
        b.check_pending()
        self.assertEqual(self.sends(b), [])  # no nag at start
        for cmd in ("/unlock", "/enroll"):
            self.msg(b, cmd, mid=14)
        self.assertTrue(self.sends(b))
        self.assertFalse(any(self.code_in(p["text"]) for p in self.sends(b)))
        self.assertFalse(State().code_open())
        self.assertIn("watch-only", self.sends(b)[-1]["text"])
        rows = [{"hash": 1}]
        with mock.patch.object(devicelock, "tg_sessions", side_effect=[rows, rows + [{"hash": 2, "device": "x"}]]), \
                mock.patch.object(b, "alert"):
            b.watch_once()
            b.watch_once()
        self.assertTrue(State().gated())  # a new login still locks

    def test_auto_skipped_while_code_open(self):
        b = self.bridge(pending=True)
        State().new_code()
        b.check_pending()
        self.assertEqual(self.sends(b), [])

    def test_group_request_sends_code_to_private_chat_only(self):
        b = self.bridge(pending=True)
        b.command(-100123, 50, {"message_id": 9}, "/unlock")
        sends = self.sends(b)
        self.assertEqual([p["chat_id"] for p in sends], [1, -100123])
        self.assertTrue(self.code_in(sends[0]["text"]))
        self.assertIsNone(self.code_in(sends[1]["text"]))

    def test_no_telegram_code_once_enrolled(self):
        b = self.bridge()  # one device
        with self.assertRaises(Denied):
            State().new_code(telegram=True)
        b.check_pending()
        for cmd in ("/unlock", "/enroll"):
            self.msg(b, cmd, mid=13)
        self.assertFalse(any(self.code_in(p["text"]) for p in self.sends(b)))
        self.assertFalse(State().code_open())
        self.assertIn("Add device", self.sends(b)[-1]["text"])

    def test_reset_returns_to_pending_and_offers_code(self):
        b = self.bridge()
        b.check_pending()
        self.assertEqual(self.sends(b), [])
        State().update(lambda x: x.__setitem__("devices", []))  # `lock devices --reset`
        b.check_pending()
        self.assertTrue(self.code_in(self.sends(b)[-1]["text"]))
        self.assertFalse(State().gated())

    def test_new_login_while_pending_holds(self):
        b = self.bridge(pending=True)
        b.check_kill()
        b.check_pending()
        old = self.code_in(self.sends(b)[-1]["text"])
        rows = [{"hash": 1}]
        with mock.patch.object(devicelock, "tg_sessions", side_effect=[rows, rows + [{"hash": 2, "device": "evil"}]]), \
                mock.patch.object(b, "alert"):
            b.watch_once()
            b.watch_once()
        self.assertTrue(State().gated())
        self.assertEqual(State().read()["hold"], "new Telegram login")
        with self.assertRaisesRegex(Denied, "no valid"):  # the open code is burnt
            State().enroll(old, BIO, "x")
        b.check_kill()
        self.assertIn("host terminal", self.sends(b)[-1]["text"])
        b.bot.calls.clear()
        self.msg(b, "hi", mid=14)
        self.msg(b, "/unlock", mid=15)
        self.assertEqual(b.collected, [])
        self.assertFalse(any(self.code_in(p["text"]) for p in self.sends(b)))
        with self.assertRaises(Denied):
            State().new_code(telegram=True)
        State().trust()  # host `claude-tg lock trust`
        self.assertFalse(State().gated())

    def test_auth_lost_while_pending_holds_cli_unlock_lifts(self):
        b = self.bridge(pending=True)
        with mock.patch.object(devicelock, "tg_sessions", side_effect=RuntimeError(2, "not logged in")), \
                mock.patch.object(b, "alert"):
            b.watch_once()
        self.assertTrue(State().gated())
        State().grant(1, 0)  # host `claude-tg lock unlock`
        self.assertFalse(State().gated())

    def test_host_code_enroll_lifts_hold(self):
        State().lock("new Telegram login", evidence=True)
        State().enroll(State().new_code(), BIO, "iphone")
        self.assertIsNone(State().read()["hold"])

    def test_kill_switch_while_pending_stops_runs_no_hold(self):
        b = self.bridge(pending=True)
        b.check_kill()
        w = mock.Mock(run=object())
        b.workers = {"50": w}
        self.msg(b, "/lock")
        w.stop.assert_called_once_with(drop_queue=True)
        self.assertFalse(State().gated())
        self.assertIn("not protected", self.sends(b)[-1]["text"])


class Cli(Tmp):
    def run_cli(self, action, env=None, **kw):
        a = types.SimpleNamespace(action=action, hours=kw.get("hours"), reset=kw.get("reset", False))
        with mock.patch.dict("os.environ", env or {}, clear=True), mock.patch("sys.stdout", io.StringIO()) as out:
            rc = devicelock.main(lock_cfg(), a)
        return rc, out.getvalue()

    def test_refuses_inside_claude(self):
        for act in ("enroll", "unlock", "trust"):
            self.assertEqual(self.run_cli(act, {"CLAUDECODE": "1"})[0], 3)
            self.assertEqual(self.run_cli(act, {config.RUN_TOPIC_ENV: "5"})[0], 3)
        self.assertEqual(self.run_cli("now", {"CLAUDECODE": "1"})[0], 0)  # locking is always allowed

    def test_unlock_lock_enroll(self):
        rc, out = self.run_cli("unlock", hours=2)
        self.assertEqual(rc, 0)
        self.assertFalse(State().locked())
        self.run_cli(None)
        self.assertTrue(State().locked())
        rc, out = self.run_cli("enroll")
        self.assertRegex(out, r"[A-Z2-9]{4}-[A-Z2-9]{4}")

    def test_off(self):
        a = types.SimpleNamespace(action="now", hours=None, reset=False)
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(devicelock.main({}, a), 2)


class Web(Tmp):
    def setUp(self):
        super().setUp()
        self.auths, self.locks = [], []
        s = dict(devicelock.DEFAULTS, enabled=True, port=0)
        self.web = devicelock.Web(s, SECRET, lambda: 1, self.auths.append, lambda: self.locks.append(1), self.st)
        self.web.start()
        self.base = f"http://127.0.0.1:{self.web.httpd.server_address[1]}"

    def tearDown(self):
        self.web.httpd.shutdown()
        self.web.httpd.server_close()
        super().tearDown()

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_page_and_state(self):
        with urllib.request.urlopen(self.base + "/lock", timeout=5) as r:
            self.assertIn(b"BiometricManager", r.read())
        with urllib.request.urlopen(self.base + "/api/state", timeout=5) as r:
            self.assertTrue(json.loads(r.read())["locked"])

    def test_enroll_then_auth_unlocks(self):
        code = self.st.new_code()
        c, r = self.post("/api/enroll", {"initData": init_data(), "code": code, "token": BIO, "device": "iphone"})
        self.assertEqual((c, r["locked"]), (200, False))
        self.st.lock("x")
        c, r = self.post("/api/auth", {"initData": init_data(), "token": BIO, "req": "ab"})
        self.assertEqual((c, r["locked"]), (200, False))
        self.assertTrue(self.st.stepup_ok())
        self.assertEqual(self.auths, [None, "ab"])

    def test_auth_refusals(self):
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        for body in [{"initData": init_data(), "token": "cd" * 32}, {"initData": init_data(user_id=2), "token": BIO},
                     {"initData": init_data(secret=b"k" * 32), "token": BIO}]:
            self.assertEqual(self.post("/api/auth", body)[0], 403)
        self.assertTrue(self.st.locked())
        self.assertEqual(self.auths, [])

    def test_unknown_sessions_need_trust(self):
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        self.st.observe([{"hash": 1}])
        self.st.observe([{"hash": 1}, {"hash": 2, "device": "evil"}])
        c, r = self.post("/api/auth", {"initData": init_data(), "token": BIO})
        self.assertEqual(c, 409)
        self.assertTrue(self.st.locked())
        self.assertIn("evil", r["unknown"][0])
        c, r = self.post("/api/auth", {"initData": init_data(), "token": BIO, "trust": True})
        self.assertEqual((c, r["locked"], r["unknown"]), (200, False, []))

    def test_add_device_needs_enrolled_face_id(self):
        self.assertEqual(self.post("/api/addcode", {"initData": init_data(), "token": BIO})[0], 403)  # none enrolled
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        for body in [{"initData": init_data(), "token": "cd" * 32}, {"initData": init_data(user_id=2), "token": BIO}]:
            self.assertEqual(self.post("/api/addcode", body)[0], 403)
        c, r = self.post("/api/addcode", {"initData": init_data(), "token": BIO})
        self.assertEqual(c, 200)
        self.assertRegex(r["code"], r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        c, r = self.post("/api/enroll", {"initData": init_data(), "code": r["code"], "token": "cd" * 32,
                                          "device": "ipad"})
        self.assertEqual(c, 200)
        self.assertEqual(len(self.st.read()["devices"]), 2)

    def test_add_device_refused_with_unknown_sessions(self):
        self.st.enroll(self.st.new_code(), BIO, "iphone")
        self.st.observe([{"hash": 1}])
        self.st.observe([{"hash": 1}, {"hash": 2}])
        c, r = self.post("/api/addcode", {"initData": init_data(), "token": BIO})
        self.assertEqual(c, 409)
        self.assertNotIn("code", r)

    def test_state_reports_pending(self):
        with urllib.request.urlopen(self.base + "/api/state", timeout=5) as r:
            self.assertTrue(json.loads(r.read())["pending"])

    def test_kill_switch(self):
        self.st.grant(12, 5)
        c, r = self.post("/api/lock", {})
        self.assertEqual((c, r["locked"]), (200, True))
        self.assertEqual(self.locks, [1])
        self.assertEqual(self.st.read()["kill_seq"], 1)


if __name__ == "__main__":
    unittest.main()
