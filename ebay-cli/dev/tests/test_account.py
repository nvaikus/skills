"""Account commands (cart, msg, login) with a mocked playwright-cli. Run: python3 -m unittest discover -s dev/tests"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT, fixture, run, write_config  # noqa: E402  (sets the test environment first)
from test_cli import Base  # noqa: E402

from src.api import browser  # noqa: E402
from src.core.errors import UsageError  # noqa: E402

LINE = {"id": "111111111111", "title": "ThinkPad", "price": "EUR 10,00", "shipping": "+ EUR 5,00", "qty": 1,
        "variation": "", "seller": "shop"}


class FakePw:
    """Replaces browser._call: answers `list`, `attach`, `detach`, `run-code` (reads the generated script)."""

    def __init__(self, results=None, is_open=True):
        self.results = results or {}
        self.open = is_open
        self.name = "ebay"
        self.calls, self.scripts = [], {}
        self.detach_error = False

    def __call__(self, args, timeout):
        self.calls.append(args)
        ok = lambda out: subprocess.CompletedProcess(args, 0, out, "")  # noqa: E731
        if args[0] == "list":
            return ok(json.dumps({"browsers": [{"name": self.name, "status": "open"}] if self.open else []}))
        if args[1] == "attach":
            self.open, self.name = True, args[0].removeprefix("-s=")
            return ok("attached")
        if args[1] == "detach":
            if self.detach_error:
                raise browser.CliError("playwright-cli detach gave no answer in 20 s")
            self.open = False
            return ok("detached")
        script = Path(args[-1].split("=", 1)[1])
        action = re.match(r"run-(\w+?)-\d+\.js", script.name).group(1)
        text = script.read_text()
        self.scripts[action] = text
        params = json.loads(re.search(r"const P = (.*);\n", text).group(1))
        res = self.results.get(action, {"status": "ok"})
        res = res(params) if callable(res) else res
        return ok(json.dumps({"result": json.dumps(res)}))

    def params(self, action):
        return json.loads(re.search(r"const P = (.*);\n", self.scripts[action]).group(1))


NODE_PAGE = r"""
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
(async () => {
  const out = [];
  for (const c of cases) {
    const fn = eval(c.script);  // a syntax error fails here
    if (!c.url) { out.push(null); continue; }
    const page = {u: c.url, gotos: [], url() { return this.u; }, isClosed() { return false; },
                  async goto(u) { this.gotos.push(u); this.u = u; }};
    out.push({res: await fn(page), gotos: page.gotos});
  }
  console.log(JSON.stringify(out));
})();
"""


def node_run(cases):
    """Generated run-code scripts in one node process: (script, start url or None = only parse) -> [{res, gotos}]."""
    d = Path(tempfile.mkdtemp())
    (d / "cases.json").write_text(json.dumps([{"script": s, "url": u} for s, u in cases]))
    (d / "h.js").write_text(NODE_PAGE)
    r = subprocess.run([shutil.which("node"), str(d / "h.js"), str(d / "cases.json")], capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)

class AccountBase(Base):
    def pw(self, up=True, **kw):
        fake = FakePw(**kw)
        self.started = []
        for obj, name, val in ((browser, "_call", fake), (browser.shutil, "which", lambda n: "/bin/playwright-cli"),
                               (browser, "debug_up", lambda cfg: up), (browser, "port_holders", lambda n: []),
                               (browser, "start_chrome", lambda cfg, name, url: self.started.append(name))):
            p = mock.patch.object(obj, name, val)
            p.start()
            self.addCleanup(p.stop)
        return fake


class TestBrowser(AccountBase):
    def test_help(self):
        for cmd in ("login", "cart list", "cart add", "cart rm", "msg send", "msg list"):
            rc, out, _ = run(*cmd.split(), "-h")
            self.assertEqual(rc, 0, cmd)
            self.assertIn("usage: ebay", out)

    def test_starts_plain_chrome_and_attaches_over_cdp(self):
        fake = self.pw(up=False, is_open=False, results={"cart_list": {"status": "ok", "lines": [LINE]}})
        rc, out, _ = run("cart", "list")
        self.assertEqual(rc, 0)
        self.assertEqual(self.started, ["ebay"])
        self.assertIn(["-s=ebay", "attach", "--cdp=http://127.0.0.1:9336"], fake.calls)
        self.assertFalse([c for c in fake.calls if len(c) > 1 and c[1] == "open"])
        p = fake.params("cart_list")
        self.assertEqual(p["domain"], "ebay.de")
        self.assertEqual(self.tsv(out)[0]["id"], "111111111111")

    def test_session_and_market(self):
        fake = self.pw(results={"cart_list": {"status": "ok", "lines": []}})
        with mock.patch.dict("os.environ", {"EBAY_BROWSER_SESSION": "other"}):
            rc, _, err = run("cart", "list", "--market", "EBAY_GB")
        self.assertEqual(rc, 0)
        self.assertIn("cart is empty", err)
        self.assertEqual(fake.calls[-1][0], "-s=other")
        self.assertEqual(fake.params("cart_list")["domain"], "ebay.co.uk")

    def test_not_logged_in_exit_5(self):
        self.pw(results={"cart_list": {"status": "login"}})
        rc, out, err = run("cart", "list")
        self.assertEqual((rc, out), (5, ""))
        self.assertIn("ebay login", err)

    def test_captcha_exit_5(self):
        self.pw(results={"msg_list": {"status": "captcha"}})
        rc, _, err = run("msg", "list")
        self.assertEqual(rc, 5)
        self.assertIn("captcha", err)

    def test_failure_dumps(self):
        self.pw(results={"msg_list": {"status": "fail", "step": "open-inbox", "error": "Timeout", "url": "https://x",
                                      "title": "T", "aria": "- main", "png": None}})
        rc, _, err = run("msg", "list")
        self.assertEqual(rc, 1)
        m = re.search(r"dump: (\S+\.txt)", err)
        self.assertIsNotNone(m, err)
        self.assertIn("- main", Path(m.group(1)).read_text())

    def test_script_error_and_missing_cli(self):
        self.pw()
        with mock.patch.object(browser, "_call", lambda a, t: subprocess.CompletedProcess(a, 0, '{"isError": true, "error": "x"}', "")):
            with mock.patch.object(browser, "attached", lambda n: True):
                self.assertEqual(run("cart", "list")[0], 1)
        with mock.patch.object(browser.shutil, "which", lambda n: None):
            with self.assertRaisesRegex(UsageError, "playwright-cli not found"):
                browser._cli()

    def test_keepalive_fresh_tab_and_busy_skip(self):
        fake = self.pw(results={"login": {"status": "ok", "logged_in": True}})
        rc, _, _ = run("login", "--keepalive")
        self.assertEqual(rc, 0)
        self.assertTrue(fake.params("login")["keepalive"])
        import fcntl
        from src.core import paths
        with open(paths.sub("browser") / "ebay.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            rc, out, err = run("login", "--keepalive")
        self.assertEqual((rc, out), (0, ""))
        self.assertIn("keep-alive skipped", err)

    def test_foreign_chrome_on_port_refused(self):
        self.pw()
        with mock.patch.object(browser, "port_holders", lambda n: ["/tmp/other"]):
            rc, _, err = run("login")
        self.assertEqual(rc, 1)
        self.assertIn("belongs to another Chrome", err)

    def test_profile_copied_from_old_playwright_profile(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            old = Path(t) / "ms-playwright" / "daemon" / "h" / "ud-zz-chrome"
            (old / "Default").mkdir(parents=True)
            (old / "Default" / "Cookies").write_text("c")
            (old / "SingletonLock").write_text("x")
            with mock.patch.dict("os.environ", {"XDG_CACHE_HOME": t}), mock.patch.object(browser.sys, "platform", "linux"):
                d = browser.profile_dir("zz")
            self.assertEqual((d / "Default" / "Cookies").read_text(), "c")
            self.assertFalse((d / "SingletonLock").exists())

    def test_login(self):
        self.pw(results={"login": {"status": "ok", "logged_in": False}})
        rc, _, err = run("login")
        self.assertEqual(rc, 5)
        self.assertIn("Chrome window", err)
        self.pw(results={"login": {"status": "ok", "logged_in": True}})
        rc, out, _ = run("login", "-j")
        self.assertEqual((rc, json.loads(out)["logged_in"]), (0, True))

    def test_remote_display_and_view_url(self):
        write_config(market="EBAY_DE", browser_display=":99", browser_view_url="https://box.ts.net/vnc.html")
        self.pw(results={"cart_list": {"status": "login"}, "login": {"status": "ok", "logged_in": False}})
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(browser.sys, "platform", "linux"):
            rc, _, err = run("cart", "list")
            self.assertEqual(os.environ.get("DISPLAY"), ":99")
        self.assertEqual(rc, 5)
        self.assertIn("https://box.ts.net/vnc.html", err)
        rc, _, err = run("login")
        self.assertEqual(rc, 5)
        self.assertIn("https://box.ts.net/vnc.html", err)
        with mock.patch.dict("os.environ", {"DISPLAY": ":0"}):
            run("cart", "list")
            self.assertEqual(os.environ["DISPLAY"], ":0")


class TestCart(AccountBase):
    def test_add(self):
        fake = self.pw(results={"cart_add": {"status": "ok", "added": True, "lines": [LINE]}})
        rc, out, _ = run("cart", "add", "https://www.ebay.de/itm/111111111111?var=77", "--qty", "2", "-j")
        self.assertEqual(rc, 0)
        self.assertEqual(fake.params("cart_add")["id"], "111111111111")
        self.assertEqual(fake.params("cart_add")["var"], "77")
        self.assertEqual(fake.params("cart_add")["qty"], 2)
        self.assertTrue(json.loads(out)["added"])

    def test_add_variation_by_aspects(self):
        fake = self.pw(results={"cart_add": {"status": "ok", "added": True, "lines": [LINE]}})
        self.assertEqual(run("cart", "add", "444444444444", "--variation", "size=m")[0], 0)
        self.assertEqual(fake.params("cart_add")["var"], "502")
        rc, _, err = run("cart", "add", "444444444444", "--variation", "Size=XXL")
        self.assertEqual(rc, 2)
        self.assertIn("matches 0 of 2", err)
        self.assertEqual(run("cart", "add", "v1|444444444444|501")[0], 0)
        self.assertEqual(fake.params("cart_add")["var"], "501")

    def test_add_already_and_usage(self):
        self.pw(results={"cart_add": {"status": "ok", "added": False, "already": True, "lines": [LINE]}})
        rc, out, err = run("cart", "add", "111111111111")
        self.assertEqual(rc, 0)
        self.assertIn("already in the cart", err)
        self.pw(results={"cart_add": {"status": "usage", "error": "listing has variations: pass --variation"}})
        self.assertEqual(run("cart", "add", "111111111111")[0], 2)
        self.assertEqual(run("cart", "add", "111111111111", "--qty", "0")[0], 2)
        self.assertEqual(run("cart", "add", "not-an-id")[0], 2)

    def test_rm(self):
        fake = self.pw(results={"cart_rm": {"status": "ok", "results": [{"id": "111111111111", "removed": 1}], "lines": []}})
        rc, out, err = run("cart", "rm", "https://www.ebay.de/itm/111111111111")
        self.assertEqual(rc, 0)
        self.assertEqual(fake.params("cart_rm")["ids"], ["111111111111"])
        self.assertEqual(self.tsv(out)[0]["removed"], "1")
        self.assertIn("0 line(s)", err)


class TestMsg(AccountBase):
    def test_send_seller_from_api_and_stdin(self):
        sent = lambda p: {"status": "ok", "seller": p["seller"], "count": 2,  # noqa: E731
                          "message": {"who": "Sie", "day": "Heute", "time": "18:41", "text": p["text"]}}
        fake = self.pw(results={"msg_send": sent})
        rc, out, _ = run("msg", "send", "111111111111", "-j", stdin="Is it tested?\n")
        self.assertEqual(rc, 0)
        self.assertEqual(fake.params("msg_send")["seller"], "laptopshop")
        r = json.loads(out)
        self.assertEqual((r["from"], r["time"], r["text"]), ("me", "18:41", "Is it tested?"))
        run("msg", "send", "111111111111", "hi", "--seller", "bob")
        self.assertEqual(fake.params("msg_send")["seller"], "bob")

    def test_send_usage(self):
        self.pw()
        self.assertEqual(run("msg", "send", "111111111111")[0], 2)  # tty, no text
        self.assertEqual(run("msg", "send", "111111111111", "  ")[0], 2)
        self.assertEqual(run("msg", "send", "111111111111", "x" * 2001)[0], 2)

    def test_list_inbox_and_thread(self):
        row = {"conversation": "1", "kind": "member", "from": "shop", "subject": "S", "last": "yes",
               "last_by": "them", "unread": True, "when": "2 Min"}
        msgs = [{"who": "Sie", "day": "Heute", "time": "18:41", "text": "q\nline2"},
                {"who": "laptopshop", "day": "Heute", "time": "19:00", "text": "a"}]
        fake = self.pw(results={"msg_list": lambda p: {"status": "ok", "rows": [row]} if not p["id"]
                                else {"status": "ok", "seller": p["seller"], "messages": msgs}})
        rc, out, _ = run("msg", "list")
        self.assertEqual((rc, self.tsv(out)[0]["last_by"]), (0, "them"))
        rc, out, _ = run("msg", "list", "--item", "111111111111")
        rows = self.tsv(out)
        self.assertEqual([r["from"] for r in rows], ["me", "laptopshop"])
        self.assertEqual(rows[0]["text"], "q ↵ line2")
        self.assertEqual(fake.params("msg_list")["seller"], "laptopshop")

    def test_thread_translated_seller_reply(self):
        self.pw(results={"msg_list": fixture("msg_thread_translated.json")})
        rc, out, _ = run("msg", "list", "--item", "377528863273", "--seller", "ttz0422")
        rows = self.tsv(out)
        self.assertEqual(rc, 0)
        self.assertEqual([(r["from"], r["day"], r["time"]) for r in rows], [("me", "Heute", "18:41"), ("ttz0422", "Heute", "18:59")])
        self.assertTrue(rows[1]["text"].startswith("Sehr geehrter Kunde, ↵ Unser"))
        rc, out, _ = run("msg", "list", "--item", "377528863273", "--seller", "ttz0422", "-j")
        m = json.loads(out)[1]
        self.assertEqual((m["translated"], m["original"].splitlines()[0]), (True, "Dear Customer,"))
        self.assertIsNone(json.loads(out)[0]["original"])

    def test_thread_js_reads_time_span_and_avatar(self):
        # live 2026-10-10: posted-time also holds the "Übersetzt" label; the other side's aria-label has no colon
        js = (ROOT / "src" / "api" / "js" / "prelude.js").read_text()
        self.assertIn("message-bubble_posted-time] > .ux-textspans", js)
        self.assertIn("message-bubble__avatar] [role=img]", js)
        self.assertIn("app-conversation]')].reverse()", js)


class TestRailsBrowser(unittest.TestCase):
    def test_js_never_touches_checkout_pay_bid_offer(self):
        pat = re.compile(r"checkout|kasse|x-bin|buy-it-now|bin-action|pay|bid|offer|sofort", re.I)
        for p in (ROOT / "src" / "api" / "js").glob("*.js"):
            for n, line in enumerate(p.read_text().splitlines(), 1):
                self.assertIsNone(pat.search(line), f"{p.name}:{n}: {line.strip()}")


class TestDetach(AccountBase):
    """Every command that drove the browser detaches the playwright-cli daemon (it otherwise lives on and grows)."""

    def test_detach_after_ok_human_step_and_failure(self):
        for res, rc in (({"status": "ok", "lines": [], "rows": []}, 0), ({"status": "login"}, 5),
                        ({"status": "fail", "step": "x", "error": "Timeout"}, 1)):
            fake = self.pw(is_open=False, results={"cart_list": res})
            self.assertEqual(run(*('cart', 'list'))[0], rc, res)
            self.assertEqual(fake.calls[-1], ["-s=ebay", "detach"], res)
            self.assertFalse(fake.open)

    def test_detach_when_run_code_hangs(self):
        fake = self.pw()
        real = fake.__call__

        def hang(args, timeout):
            if "run-code" in args:
                fake.calls.append(args)
                raise browser.CliError("playwright-cli run-code gave no answer")
            return real(args, timeout)
        with mock.patch.object(browser, "_call", hang):
            self.assertEqual(run(*('cart', 'list'))[0], 1)
        self.assertEqual(fake.calls[-1], ["-s=ebay", "detach"])

    def test_detach_failure_never_fails_the_command(self):
        fake = self.pw(results={"cart_list": {"status": "ok", "lines": [], "rows": []}})
        fake.detach_error = True
        self.assertEqual(run(*('cart', 'list'))[0], 0)
        self.assertEqual(fake.calls[-1], ["-s=ebay", "detach"])

    def test_busy_session_is_not_detached(self):
        import fcntl
        from src.core import paths
        fake = self.pw()
        with open(paths.sub("browser") / "ebay.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(browser.Busy):
                with browser.hold({}, 0):
                    pass
        self.assertNotIn(["-s=ebay", "detach"], fake.calls)

    def test_hold_is_reentrant_one_detach(self):
        fake = self.pw()
        with browser.hold({}):
            with browser.hold({}):
                pass
            self.assertEqual(fake.calls, [])
        self.assertEqual(fake.calls, [["-s=ebay", "detach"]])


class TestBlankTab(unittest.TestCase):
    """The working tab ends on about:blank after a done action; kept for a human step and on a failure."""

    def script(self, body):
        d = Path(tempfile.mkdtemp())
        (d / "prelude.js").write_text((browser.JS / "prelude.js").read_text())
        (d / "probe.js").write_text(body)
        with mock.patch.object(browser, "JS", d):
            return browser._script("probe", {"T": browser.TIMEOUTS})

    def test_blank_only_when_done_and_every_action_parses(self):
        if not shutil.which("node"):
            self.skipTest("node not on PATH")
        cases = [("return {status: 'ok', rows: []};", True), ("return {status: 'ok', logged_in: true};", True),
                 ("return {status: 'ok', logged_in: false};", False), ("throw LOGIN;", False),
                 ("throw CAPTCHA;", False), ("return {status: 'fail', step: 'x'};", False)]
        actions = [js.stem for js in sorted(browser.JS.glob("*.js")) if js.stem != "prelude"]
        out = node_run([(self.script(b), "https://www.example.com/") for b, _ in cases]
                       + [(self.script("return {status: 'ok'};"), "about:blank")]
                       + [(browser._script(a, {}), None) for a in actions])
        for (body, blank), o in zip(cases, out):
            self.assertEqual(o["gotos"], ["about:blank"] if blank else [], body)
            self.assertIn(o["res"]["status"], ("ok", "login", "captcha", "fail"))
        self.assertEqual(out[len(cases)]["gotos"], [])  # already blank: no extra navigation
        self.assertTrue(actions)


NODE_SIGNIN = r"""
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
(async () => {
  const out = [];
  for (const c of cases) {
    const fn = eval(c.script);
    // headers: url -> markers the #gh header holds (a selector containing one of them matches)
    const page = {u: c.url, gotos: [], url() { return this.u; }, isClosed() { return false; },
      async goto(u) { this.gotos.push(u); this.u = (c.redirect || {})[u] || u; },
      async waitForLoadState() {}, async bringToFront() {}, async close() {},
      locator() { const l = {first: () => l, async waitFor() {}, async isVisible() { return false; }, async click() {}}; return l; },
      async evaluate(f) {
        const m = (c.headers || {})[this.u];
        global.document = {querySelector: s => s === '#gh' && m ? {querySelector: q => m.some(x => q.includes(x)) ? {} : null} : null};
        return f();
      },
      context() { return {cookies: async () => c.cookies, pages: () => [page], newPage: async () => page}; }};
    const res = await fn(page);
    out.push({res, gotos: page.gotos.filter(u => u !== 'about:blank')});
  }
  console.log(JSON.stringify(out));
})();
"""


class TestSignedInCheck(unittest.TestCase):
    """live 2027-01-01: signed in on ebay.de, cookie `ebay` without `sin=in` -> `ebay login` said exit 5."""
    IN = [".gh-identity__greeting"]
    OUT = ["gh-identity-signed-out", "//signin."]
    NEW = [{"name": "ebay", "value": "%5Ejs%3D1%5Esbf%3D%23000000%5E"}, {"name": "ebaysid", "value": "x"}]
    HOME = "https://www.ebay.de/"

    def script(self, body, d=None):
        if d is None:
            d = Path(tempfile.mkdtemp())
            (d / "prelude.js").write_text((browser.JS / "prelude.js").read_text())
            (d / "probe.js").write_text(body)
        with mock.patch.object(browser, "JS", d):
            return browser._script("probe", {"T": browser.TIMEOUTS, "domain": "ebay.de"})

    def node(self, cases):
        d = Path(tempfile.mkdtemp())
        (d / "cases.json").write_text(json.dumps(cases))
        (d / "h.js").write_text(NODE_SIGNIN)
        r = subprocess.run([shutil.which("node"), str(d / "h.js"), str(d / "cases.json")], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_logged_in_signals(self):
        if not shutil.which("node"):
            self.skipTest("node not on PATH")
        probe = self.script("return {status: 'ok', v: await loggedIn()};")
        mye = "https://www.ebay.de/mye/myebay/summary"
        cases = [  # (start url, cookies, headers, redirect) -> (logged in, pages loaded)
            ((mye, self.NEW, {mye: self.IN}, {}), (True, [])),  # the live case: header says yes
            (("about:blank", self.NEW, {self.HOME: self.IN}, {}), (True, [self.HOME])),
            (("about:blank", self.NEW[:1], {self.HOME: self.IN}, {}), (False, [])),  # never signed in: no page load
            (("about:blank", [{"name": "ebay", "value": "%5Esin%3Din%5E"}], {}, {}), (True, [])),  # legacy cookie
            ((self.HOME, self.NEW, {self.HOME: self.OUT}, {}), (False, [])),  # header says no, cookie left over
            (("about:blank", self.NEW, {self.HOME: self.OUT}, {}), (False, [self.HOME])),
            (("about:blank", self.NEW, {}, {self.HOME: "https://signin.ebay.de/x"}), (False, [self.HOME])),
        ]
        out = self.node([{"script": probe, "url": u, "cookies": ck, "headers": h, "redirect": r}
                         for (u, ck, h, r), _ in cases])
        for ((u, *_), want), o in zip(cases, out):
            self.assertEqual((o["res"].get("v"), o["gotos"]), want, (u, o))

    def test_login_signin_redirect_to_my_ebay_is_logged_in(self):
        if not shutil.which("node"):
            self.skipTest("node not on PATH")
        mye = "https://www.ebay.de/mye/myebay/summary"
        login = browser._script("login", {"T": browser.TIMEOUTS, "domain": "ebay.de"})
        out = self.node([{"script": login, "url": "about:blank", "cookies": [], "headers": {mye: self.IN},
                          "redirect": {"https://signin.ebay.de/": mye}},
                         {"script": login, "url": "about:blank", "cookies": [], "headers": {}, "redirect": {}}])
        self.assertEqual(out[0]["res"], {"status": "ok", "logged_in": True})
        self.assertEqual((out[1]["res"]["logged_in"], out[1]["gotos"]), (False, ["https://signin.ebay.de/"]))


if __name__ == "__main__":
    unittest.main()
