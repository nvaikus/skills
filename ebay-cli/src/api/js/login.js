    step = 'check-login';
    if (P.keepalive) {
      // scheduled touch: load the site in a fresh tab (refreshes the session cookies), the user's tab stays as it is
      step = 'keepalive-tab';
      // keep-alive leaves its tab open when signed out or on error: drop leftovers first, so at most one stays (live 2026-11-19: 25 stale ebay tabs, ~8 GB)
      for (const p of page.context().pages().slice(1)) await p.close().catch(() => {});
      page = await page.context().newPage();
      await page.goto(WWW + '/', {timeout: T.nav, waitUntil: 'domcontentloaded'});
      await page.waitForLoadState('load', {timeout: T.nav}).catch(() => {});
      if (await loggedIn()) { await page.close().catch(() => {}); return {status: 'ok', logged_in: true}; }
    }
    if (await loggedIn()) return {status: 'ok', logged_in: true};
    step = 'open-signin';
    // go() would treat the sign-in page as "not logged in": plain goto here
    await page.goto('https://signin.' + P.domain + '/', {timeout: T.nav, waitUntil: 'domcontentloaded'});
    // live 2027-01-01: signed in, signin.* redirects to My eBay (/mye/myebay/summary): that is a yes, not a human step
    if (!/^https?:\/\/signin\./.test(page.url()) && (await headerSignedIn()) === true) return {status: 'ok', logged_in: true};
    await page.bringToFront().catch(() => {});
    return {status: 'ok', logged_in: false, url: page.url()};
