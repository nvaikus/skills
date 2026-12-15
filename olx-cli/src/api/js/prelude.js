  // ---- prelude: shared by every action. In scope: page, P (params: host, dumpDir, T timeouts ms, ...).
  // Scope is fixed: sign-in check, read conversations, send one chat message. Never posts an ad, buys or pays
  // (dev/tests rail test greps js/ for those controls).
  const T = P.T;
  const LOGIN = {login: true};
  const CAPTCHA = {captcha: true};
  const WWW = 'https://' + P.host;
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  // live 2026-11-15 olx.pt: signed out, /myaccount/* redirects (client side) to login.olx.<tld>/?client_id=...
  // live 2026-12-15 olx.pt: the sign-in form itself is on auth.olx.<tld>/u/login/identifier (Auth0 universal login)
  const LOGIN_HOST = /^https?:\/\/(login|auth)\.olx\./;
  const onLogin = () => LOGIN_HOST.test(page.url());
  // live 2026-11-15: access_token lives 24 h, the login.olx.<tld> session (SID) 29 days; an expired token bounces
  // through login.* and back by itself. Signed out = still on login.* after LOGIN_SETTLE ms.
  const LOGIN_SETTLE = 6000;
  let loginSince = 0;
  const signedOut = () => {
    if (!onLogin()) { loginSince = 0; return false; }
    if (!loginSince) loginSince = Date.now();
    return Date.now() - loginSince >= LOGIN_SETTLE;
  };
  // the account pages answer under /myaccount/answer[s]/ on every OLX EU site (one shared frontend, olxeuweb).
  // live 2026-11-15 signed in: two tabs, "A comprar" ?my_ads=0 (buyer chats) and "A anunciar" ?my_ads=1 (own ads);
  // the bare URL opens the last used one (seen: ?my_ads=1), so pin the buyer tab
  const INBOX = WWW + '/myaccount/answers/?my_ads=0';
  const SEL = {
    // live 2026-11-15 (ad page + chat bundles): data-testid attributes, the same in every site language
    adChat: '[data-testid=ad-contact-message-button], [data-testid=chat-button]',
    input: 'textarea[name="message.text"]',
    form: '[data-testid=chat-form-container] form',
    bubble: '[data-testid=sent-message], [data-testid=received-message]',
    inboxPage: '[data-testid=active-conversations-list-page], [data-testid=conversations-list-header], [data-testid=empty-list], [data-testid^=conversations-list-item-]',
  };

  async function tap(loc) {
    // live 2026-11-19 olx.pt: buttons are visible but ad iframes keep shifting the layout, so Playwright's
    // actionability wait ("visible, enabled and stable") never settles and click() times out -> DOM click.
    // A click() timeout dispatched nothing, so the fallback never double-clicks; callers verify the outcome.
    await loc.click({timeout: 5000}).catch(() => loc.evaluate(b => b.click()));
  }

  async function dismissCookies() {
    // live 2026-11-15: OneTrust banner on the first load (www and login.*); "necessary only" closes it
    for (const b of [page.locator('#onetrust-reject-all-handler'), page.getByRole('button', {name: /Aceitar necessários|Reject all|Rejeitar/i})]) {
      if (await b.first().isVisible().catch(() => false)) { await b.first().click({timeout: 5000}).catch(() => {}); return; }
    }
  }

  async function checkCaptcha() {
    // not seen live yet: a CloudFront/captcha wall instead of the page -> a human step, never a loop
    const title = await page.title().catch(() => '');
    if (/captcha|are you a robot|verify you are human|security check/i.test(title)) throw CAPTCHA;
    if (await page.locator('iframe[src*="captcha"]').first().isVisible().catch(() => false)) throw CAPTCHA;
  }

  async function go(url) {
    await page.goto(url, {timeout: T.nav, waitUntil: 'domcontentloaded'});
    await page.waitForLoadState('load', {timeout: T.nav}).catch(() => {});
    if (onLogin()) {  // maybe a token refresh bouncing back
      await page.waitForURL(u => !LOGIN_HOST.test(String(u)), {timeout: LOGIN_SETTLE}).catch(() => {});
      if (onLogin()) throw LOGIN;
    }
    await checkCaptcha();
    await dismissCookies();
  }

  async function waitFor(check, ms, what) {
    // poll a condition, bounded; check() returns a truthy value when done
    for (const until = Date.now() + ms; ;) {
      const v = await check();
      if (v) return v;
      if (Date.now() > until) throw new Error(`${what}: not there within ${ms / 1000} s`);
      await page.waitForTimeout(500);
    }
  }

  async function openInbox() {
    // the redirect to login.* happens after the page loads: wait for the list or the sign-in page
    await go(INBOX);
    const r = await waitFor(async () => signedOut() ? 'login'
      : (!onLogin() && await page.locator(SEL.inboxPage).first().count()) ? 'inbox' : null, T.el + LOGIN_SETTLE, 'conversation list');
    if (r === 'login') throw LOGIN;
  }

  async function fail(stepName, error) {
    const ts = new Date().toISOString().replace(/[:.]/g, '-');
    const png = `${P.dumpDir}/${stepName}-${ts}.png`;
    const r = {status: 'fail', step: stepName, error: error.slice(0, 400), url: page.url(), png: null};
    try { await page.screenshot({path: png, timeout: 15000}); r.png = png; } catch (e) {}
    try { r.title = await page.title(); } catch (e) {}
    try { r.aria = await page.locator('body').ariaSnapshot({timeout: 15000}); }
    catch (e) { try { r.aria = await page.locator('body').innerText({timeout: 5000}); } catch (e2) { r.aria = 'no page text: ' + e2; } }
    return r;
  }

  // ---- conversation (chat bundle 2026-11-15: bubbles carry data-testid sent-message | received-message with an
  // aria-label naming the sender; text in [data-testid=message]; [data-testid=message-status-label] = the time,
  // or a sending / undelivered / read note on own messages). live 2026-11-29: DOM order = oldest first.
  // live 2026-11-29 photo bubble: a grid of up to 4 tiles img[data-testid=image-attachment] (src = full-size signed
  // apollo URL .../v1/files/<jwt>/image, no cookies needed, JWT exp ~1 h after page load; data-filename) inside
  // [data-testid=message], text after it; more than 4 -> the 4th tile carries h4[data-testid=show-more-images] "+N"
  // (total = 3 + N) and the rest exist only in the gallery its click opens: [data-testid=gallery] with
  // img[data-testid=gallery-image] per photo of that message, [data-testid=gallery-total-items]; Escape does not
  // close it, its first button (X) does. The time label is empty on a photo bubble.
  async function readThread(allPhotos) {
    const msgs = await page.evaluate(sel => [...document.querySelectorAll(sel)].map(b => {
      const t = b.querySelector('[data-testid=message]') || b;
      const label = b.querySelector('[data-testid=message-status-label]');
      const imgs = [...b.querySelectorAll('[data-testid=image-attachment]')];
      const more = b.querySelector('[data-testid=show-more-images]');
      let text = t.innerText;
      const grid = imgs.length && imgs[0].parentElement && imgs[0].parentElement.parentElement;
      if (grid && t.contains(grid)) text = text.replace(grid.innerText, '');
      const extra = more ? parseInt(more.textContent.replace(/\D/g, ''), 10) || 0 : 0;
      return {mine: b.getAttribute('data-testid') === 'sent-message', who: (b.getAttribute('aria-label') || '').trim(),
              time: label ? label.textContent.replace(/\s+/g, ' ').trim() : '', text: text.trim(),
              photos: imgs.map(i => i.src), total: more ? imgs.length - 1 + extra : imgs.length};
    }), SEL.bubble);
    if (!allPhotos) return msgs;
    for (let i = 0; i < msgs.length; i++) {
      if (msgs[i].photos.length >= msgs[i].total) continue;
      msgs[i].photos = await galleryPhotos(page.locator(SEL.bubble).nth(i), msgs[i].total);
    }
    return msgs;
  }

  async function galleryPhotos(bubble, total) {
    step = 'open-gallery';
    await tap(bubble.locator('[data-testid=show-more-images]').first());
    const gal = page.locator('[data-testid=gallery]').first();
    const srcs = await waitFor(async () => {
      const s = await page.locator('[data-testid=gallery] [data-testid=gallery-image]').evaluateAll(es => es.map(e => e.src));
      return s.length >= total ? s : null;
    }, T.el, `gallery with ${total} photos`);
    step = 'close-gallery';
    await tap(gal.locator('button').first());
    await waitFor(async () => !(await gal.count()), 5000, 'gallery closed');
    return srcs;
  }

  function conversationId() {
    const m = page.url().match(/\/myaccount\/answer\/([^/?#]+)/);
    return m && m[1] !== 'new' ? m[1] : null;
  }

  async function openChat() {
    // P.conversation -> straight to it; else the ad page's own "Enviar mensagem" button, which routes to the
    // existing conversation (/myaccount/answer/<id>/) or a new one (/myaccount/answer/new/?ad_id=..&user_uuid=..)
    if (P.conversation) {
      step = 'open-conversation';
      await go(`${WWW}/myaccount/answer/${encodeURIComponent(P.conversation)}/`);
    } else {
      step = 'open-listing';
      await go(P.url);
      const btn = page.locator(SEL.adChat).filter({visible: true}).first();
      try { await btn.waitFor({state: 'visible', timeout: T.el}); }
      catch (e) { return {status: 'usage', error: `listing ${P.id} shows no "send message" button (inactive listing, or the seller takes no chat)`}; }
      step = 'click-message';
      await tap(btn);
    }
    step = 'wait-chat';
    // a desktop ad page may open the chat in a popup instead of routing: the composer is the proof either way
    const r = await waitFor(async () => signedOut() ? 'login'
      : (await page.locator(SEL.input).first().isVisible().catch(() => false)) ? 'chat' : null, T.nav, 'chat composer');
    if (r === 'login') throw LOGIN;
    await checkCaptcha();
    // existing conversations load their messages after the composer
    await page.locator(SEL.bubble).first().waitFor({state: 'attached', timeout: 5000}).catch(() => {});
    await page.waitForTimeout(800);
    return null;
  }
  // ---- end prelude
