// Offline protocol fixtures for the JS patch. The release ZIP and a live
// Xiaomi account are not dependencies of the repository's offline CI.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../adapters/songloft/patches/miot-qr-login.js"), "utf8");
const account = "https://account.xiaomi.com";
const service = "https://api2.mina.mi.com/sts";
const grant = { code: 0, userId: 123, passToken: "fixture" };
const reply = (body, status = 200, headers) =>
  new Response(typeof body === "string" ? body : "&&&START&&&" + JSON.stringify(body), { status, headers });

function fixture(...steps) {
  const calls = [], cookies = new Map();
  const jar = {
    addFromHeaders() {}, clear: () => cookies.clear(), purgeExpired() {},
    add: items => items.forEach(item => cookies.set(item.name, item)), getValue: name => cookies.get(name)?.value,
    getCookieHeader: () => "", export: () => [...cookies.values()],
  };
  const ctx = {
    URL, URLSearchParams, btoa, setTimeout, clearTimeout,
    // Only supply the SDK interfaces used by the patch. Cookie fixtures are
    // all for the same scope, and signing is verified at the request boundary.
    hubParseSetCookie([raw], url) {
      const [name, value] = raw.split(";")[0].split("=");
      return [{ name, value, domain: new URL(url).hostname, path: "/" }];
    },
    hubExtractNumber: () => "123", hubClientSign: () => "fixture-sign",
    hubAppendQuery: (url, params) => url + "?" + new URLSearchParams(params),
    hubResolveUrl: (url, next) => new URL(next, url).href,
    async fetch(url, { headers }) {
      calls.push({ url, headers });
      const step = steps.shift();
      if (step instanceof Error) throw step;
      return step;
    },
  };
  vm.runInNewContext(source, ctx);
  const qr = {
    pollUrl: account + "/poll", cookieJar: jar, state: "waiting", expiresAt: Date.now() + 300000,
    updateState(state) { this.state = state; },
    isTerminalState: state => ["confirmed", "expired", "failed"].includes(state),
    poll() { return ctx.hubPollQR(this); },
    sid: "micoapi",
    exchangeToken(pass, id, cUserId) {
      const mina = {
        cookieJar: jar, tokenInfo: { services: {} },
        refreshByPassToken(p, uid, sid) { return ctx.hubExchangeServiceToken(this, p, uid, sid, 12, 10, new URL(service).origin, "https://api.io.mi.com/app"); },
      };
      class Client {
        constructor(info) { this.info = info; }
        buildApiCookies() { return "serviceToken=" + this.info.services.micoapi.service_token; }
      }
      return ctx.hubExchangeQr(this, mina, Client, new URL(service).origin, pass, id, cUserId);
    },
  };
  const saved = [];
  const auth = { qrLogins: new Map([["flow", qr]]), startTokenRefresh() {},
    async setupMinaClient(...args) { saved.push(args); return true; } };
  // Mirror hubStartQr's first background poll. Drain synthetic fetch promises
  // before simulating the next workbench request.
  const poll = async () => {
    if (!qr.progress) {
      qr.progress = { state: "waiting", message: "" };
      void ctx.hubAdvanceQr(qr);
    }
    await new Promise(resolve => setImmediate(resolve));
    return ctx.hubPollQrLogin(auth, "flow");
  };
  return { ctx, calls, qr, auth, saved, cookies, poll };
}

test("normal waits and scans never count as consecutive expiry errors", async () => {
  const f = fixture(reply({ code: 70016 }), reply({ code: "70002" }), new Error("deadline exceeded"),
    reply(grant, 503), reply({ code: 0, userId: 123 }), reply({ code: 70016 }));
  for (const expected of ["waiting", "scanned", "scanned", "scanned", "scanned"]) {
    assert.equal((await f.poll()).state, expected);
  }
  f.qr.expiresAt = Date.now() - 1;
  assert.equal((await f.poll()).state, "scanned");
  assert.equal((await f.poll()).message, "QR_TIMEOUT");
  assert.equal(f.calls.length, 6);
  for (const code of [70008, 70024, 70031]) {
    const expired = fixture(reply({ ...grant, code }));
    assert.equal((await expired.poll()).state, "expired");
    assert.equal(expired.auth.qrLogins.size, 0);
  }
});

test("refusals and additional verification cannot authorize even with credentials in the body", async () => {
  for (const [response, reason] of [
    [reply(grant, 401), "QR_HTTP_401"], [reply(grant, 403), "QR_HTTP_403"], [reply(grant, 429), "QR_LIMIT"],
    [reply({ ...grant, notificationUrl: account }), "QR_CHALLENGE"], [reply({ ...grant, code: 991 }), "QR_REJECTED"],
    [reply({ ...grant, code: 350008 }), "QR_FROZEN"], [reply({ ...grant, code: 20024 }), "QR_LIMIT"],
    [reply({ ...grant, code: 21317 }), "QR_SESSION"], [reply({ ...grant, code: 10003 }), "QR_UNAVAILABLE"],
    [reply({ ...grant, code: false }), "QR_INVALID"], [reply("<html>"), "QR_INVALID"], [reply([]), "QR_INVALID"],
    [reply({ ...grant, passToken: "EXPIRED" }), "QR_INVALID"], [new Error("private error"), "QR_NETWORK"],
  ]) {
    const f = fixture(response);
    assert.equal((await f.poll()).message, reason);
    assert.equal(f.calls.length, 1);
    assert.equal(f.saved.length, 0);
    assert.equal(f.auth.qrLogins.size, 0);
  }
});

test("only a fresh signed speaker grant can be saved, never a refused or incomplete redirect", async () => {
  const exchange = { code: 0, location: service, ssecurity: "fixture", nonce: "123" };
  const ticket = { "Set-Cookie": "serviceToken=fresh; Path=/" };
  for (const [first, last] of [
    [reply(exchange, 403), undefined],
    [reply({ ...exchange, notificationUrl: account }), undefined],
    [reply({ ...exchange, userId: 456 }), undefined],
    [reply(exchange), reply({}, 401, ticket)],
    [reply(exchange), reply({}, 302, { ...ticket, Location: "https://other.invalid/sts" })],
    [reply(exchange), reply({}, 200, { "Set-Cookie": "serviceToken=stale; Max-Age=0" })],
  ]) {
    const f = fixture(reply(grant), first, last);
    assert.equal((await f.poll()).state, "scanned");
    assert.equal((await f.poll()).state, "failed");
    assert.equal(f.calls.length, last ? 3 : 2);
    assert.equal(f.saved.length, 0);
  }
  const ok = fixture(reply({ code: 0, userId: "123", location: account + "/unsigned" }, 200,
    { "Set-Cookie": "passToken=fixture; Path=/" }), reply(exchange, 200, { "Set-Cookie": "passToken=rotated" }),
    reply({}, 302, { Location: "/next" }), reply({}, 200, ticket), reply({ code: 0, data: [] }));
  assert.equal((await ok.poll()).state, "scanned");
  assert.equal((await ok.poll()).state, "confirmed");
  assert.match(ok.calls[1].url, /sid=micoapi/);
  assert.match(ok.calls[2].url, /clientSign=fixture-sign/);
  assert.ok(!ok.calls[2].headers.Cookie);
  assert.match(ok.calls[4].url, /\/admin\/v2\/device_list/);
  assert.equal(ok.calls[4].headers.Cookie, "serviceToken=fresh");
  assert.equal(ok.saved[0][1].services.micoapi.service_token, "fresh");
  assert.equal(ok.saved[0][2], "rotated");
  assert.equal(ok.auth.qrLogins.size, 0);
  for (const probe of [reply({ code: 0 }, 403), reply({ code: 1 }), reply({})]) {
    const f = fixture(reply(grant), reply(exchange), reply({}, 200, ticket), probe);
    await f.poll();
    assert.equal((await f.poll()).state, "failed");
    assert.equal(f.saved.length, 0);
  }
});

test("a failed storage write preserves the bound speaker and does not report success", async () => {
  const f = fixture(reply(grant));
  const original = [{ id: "123", devices: ["speaker"], pass_token: "previous" }];
  const config = {
    async getAccounts() { return original; },
    async saveAccounts() { throw new Error("private error"); },
  };
  f.auth.setupMinaClient = (...args) => f.ctx.hubSaveQrAccount(config, ...args);
  f.qr.exchangeToken = async () => ({ state: "success", tokenInfo: { services: {} }, passToken: "new" });
  await f.poll();
  assert.equal((await f.poll()).message, "QR_SAVE");
  assert.equal(original[0].pass_token, "previous");
  let stored;
  config.saveAccounts = async accounts => { stored = accounts; };
  await f.ctx.hubSaveQrAccount(config, "123", { services: {} }, "new");
  assert.equal(stored.length, 1);
  assert.equal(stored[0].pass_token, "new");
  assert.deepEqual(stored[0].devices, ["speaker"]);
});

test("a rejected QR or token credential renews before local expiry and cannot overwrite a newer binding", async () => {
  for (const method of ["qrcode", "token"]) {
    const { ctx, auth, saved } = fixture();
    const client = { buildApiCookies: () => "fixture" };
    const account = { login_method: method, user_id: "123", pass_token: "previous" };
    auth.configManager = { async getAccount() { return account; } };
    auth.accountManager = { getMinaClient: () => client };
    auth.refreshToken = () => assert.fail("scheduled refresh ignores an early 401");
    auth.refreshServiceTokenByPassToken = async (id, pass, uid) => {
      assert.deepEqual([id, pass, uid], ["123", "previous", "123"]);
      return false;
    };
    assert.equal(ctx.hubMarkRejected(client, client, "fixture"), true);
    assert.equal(await ctx.hubRefreshRejected(auth, "123"), false);
    assert.equal(client.hubRejected, true);
    assert.equal(account.pass_token, "previous");
    assert.equal(await ctx.hubColdRejected(auth, "123", "123", undefined, 0), false);
    const result = { tokenInfo: { user_id: "123", services: {} }, passToken: "rotated" };
    assert.equal(await ctx.hubCommitRenewal(auth, "123", "previous", result, 0), true);
    assert.deepEqual(saved[0].slice(0, 3), ["123", result.tokenInfo, "rotated"]);
    assert.equal(saved[0][3].epoch, 0);
    account.pass_token = "rebound";
    assert.equal(await ctx.hubCommitRenewal(auth, "123", "previous", result, 0), false);
    assert.equal(saved.length, 1);
  }
});

test("hubSetToken validates input, exchanges micoapi, verifies speaker, and saves with method=token", async () => {
  const origin = new URL(service).origin;
  const makeHarness = (exchangeResult, verifyResponse, saveImpl) => {
    const { ctx, auth, saved } = fixture(...(verifyResponse ? [verifyResponse] : []));
    const addedHeaders = [];
    const started = [];
    const mina = {
      deviceId: "default-dev",
      tokenInfo: { device_id: "default-dev", services: {} },
      cookieJar: {
        addFromHeaders(headers, url) { addedHeaders.push({ headers, url }); },
      },
      async refreshByPassToken(pt, uid, sid) {
        return typeof exchangeResult === "function" ? exchangeResult(pt, uid, sid) : exchangeResult;
      },
    };
    class Client {
      constructor(info) { this.info = info; this.userAgent = "ua"; }
      buildApiCookies() { return "serviceToken=" + this.info.services.micoapi.service_token; }
    }
    auth.startTokenRefresh = uid => started.push(uid);
    if (saveImpl) auth.setupMinaClient = saveImpl;
    return { ctx, auth, saved, mina, Client, addedHeaders, started };
  };

  // Invalid inputs never exchange or save.
  for (const [pt, uid] of [["", "123"], ["EXPIRED", "123"], ["a;b", "123"], ["valid", "abc"], ["valid", ""]]) {
    const h = makeHarness(() => assert.fail("should not exchange"));
    const res = await h.ctx.hubSetToken(h.auth, h.mina, h.Client, origin, pt, uid, "c-id", "dev-1");
    assert.deepEqual({ ...res }, { state: "failed", message: "QR_INVALID" });
    assert.equal(h.saved.length, 0);
    assert.equal(h.started.length, 0);
  }

  // Exchange refusal does not save.
  const refused = makeHarness({ state: "failed", error: "QR_HTTP_403" });
  assert.deepEqual(
    { ...(await refused.ctx.hubSetToken(refused.auth, refused.mina, refused.Client, origin, "pt", "123", "", "")) },
    { state: "failed", message: "QR_HTTP_403" },
  );
  assert.equal(refused.saved.length, 0);

  // Speaker verify refusal does not save.
  const badVerify = makeHarness(
    { state: "success", passToken: "rot", tokenInfo: { user_id: "123", services: { micoapi: { service_token: "st" } } } },
    reply({ code: 0 }, 403),
  );
  assert.deepEqual(
    { ...(await badVerify.ctx.hubSetToken(badVerify.auth, badVerify.mina, badVerify.Client, origin, "pt", "123", "", "")) },
    { state: "failed", message: "QR_HTTP_403" },
  );
  assert.equal(badVerify.saved.length, 0);

  // Storage failure preserves accounts.json and reports QR_SAVE.
  const original = [{ id: "123", devices: ["speaker"], pass_token: "previous" }];
  const failConfig = {
    async getAccounts() { return original; },
    async saveAccounts() { throw new Error("disk full"); },
  };
  const saveFail = makeHarness(
    { state: "success", passToken: "rot", tokenInfo: { user_id: "123", services: { micoapi: { service_token: "st" } } } },
    reply({ code: 0, data: [] }),
    (id, info, pass, expected, method) => saveFail.ctx.hubSaveQrAccount(failConfig, id, info, pass, expected, undefined, method),
  );
  assert.deepEqual(
    { ...(await saveFail.ctx.hubSetToken(saveFail.auth, saveFail.mina, saveFail.Client, origin, "pt", "123", "cuid", "dev-9")) },
    { state: "failed", message: "QR_SAVE" },
  );
  assert.equal(original[0].pass_token, "previous");
  assert.equal(saveFail.started.length, 0);

  // Happy path exchanges, verifies, saves with login_method="token", and starts refresh.
  let stored = [];
  const okConfig = {
    async getAccounts() { return stored; },
    async saveAccounts(rows) { stored = rows; },
  };
  const ok = makeHarness(
    (pt, uid, sid) => {
      assert.deepEqual([pt, uid, sid], ["pt-ok", "123456", "micoapi"]);
      return { state: "success", passToken: "rot-ok", tokenInfo: { user_id: "123456", services: { micoapi: { service_token: "st-ok" } } } };
    },
    reply({ code: 0, data: [] }),
    (id, info, pass, expected, method) => ok.ctx.hubSaveQrAccount(okConfig, id, info, pass, expected, undefined, method),
  );
  const okRes = await ok.ctx.hubSetToken(ok.auth, ok.mina, ok.Client, origin, "pt-ok", "123456", "cuid-ok", "dev-ok");
  assert.deepEqual({ ...okRes }, { state: "success", account_id: "123456", message: "" });
  assert.equal(ok.mina.deviceId, "dev-ok");
  assert.equal(ok.addedHeaders[0].headers[0], "cUserId=cuid-ok; Path=/");
  assert.equal(stored.length, 1);
  assert.equal(stored[0].login_method, "token");
  assert.equal(stored[0].pass_token, "rot-ok");
  assert.deepEqual(ok.started, ["123456"]);
});

test("no double poll or late account write after cancellation", async () => {
  for (const exchanging of [false, true]) {
    let finish;
    const delayed = new Promise(resolve => { finish = resolve; });
    const f = fixture(exchanging ? reply(grant) : delayed);
    if (exchanging) {
      f.qr.exchangeToken = () => delayed;
      await f.poll();
    }
    await f.poll();
    await f.poll();
    assert.equal(f.calls.length, 1);
    f.ctx.hubCancelQr(f.auth, "flow");
    finish(exchanging ? { state: "success", tokenInfo: {} } : reply(grant));
    assert.equal((await f.poll()).message, "QR_GONE");
    assert.equal(f.saved.length, 0);
  }
});

test("a late forbidden response to a cancelled poll does not become an authorization failure", async () => {
  let finish;
  const response = new Promise(resolve => { finish = resolve; });
  const f = fixture(response);
  assert.equal((await f.poll()).state, "waiting");
  f.ctx.hubCancelQr(f.auth, "flow");
  finish(reply({}, 403));
  assert.equal((await f.poll()).message, "QR_GONE");
  assert.equal(f.qr.progress.state, "waiting");
  assert.equal(f.qr.progress.message, "");
  assert.equal(f.qr.busy, false);
  assert.equal(f.saved.length, 0);
});

test("server time guides cookie lifetime, and explicit clears win in wire order", () => {
  const f = fixture();
  const headers = new Headers({ Date: "Tue, 01 Jan 2019 00:00:00 GMT" });
  headers.append("Set-Cookie", "ick=live; Expires=Tue, 01 Jan 2019 01:00:00");
  headers.append("Set-Cookie", "a=live; Max-Age=300; Expires=Thu, 01 Jan 1970 00:00:00 GMT");
  headers.append("Set-Cookie", "b=old; Max-Age=0; Expires=Thu, 01 Jan 2099 00:00:00 GMT");
  headers.append("Set-Cookie", "c=old");
  headers.append("Set-Cookie", "c=EXPIRED");
  const sdkParser = f.ctx.hubParseSetCookie;
  f.ctx.hubParseSetCookie = (...args) => sdkParser(...args).map(c => ({ ...c, expires: Date.now() + 10000 }));
  headers.append("Set-Cookie", "bad=live; Max-Age=10abc");
  f.ctx.hubLoginCookies(f.qr.cookieJar, account, headers);
  assert.ok(Math.abs(f.cookies.get("ick").expires - Date.now() - 3600000) < 1000);
  assert.equal(f.cookies.get("a").value, "live");
  assert.equal(f.cookies.get("b").value, "");
  assert.equal(f.cookies.get("c").value, "");
  assert.equal(f.cookies.get("bad").expires, undefined);
  const slow = new Headers({ Date: "Thu, 01 Jan 2099 02:00:00 GMT" });
  slow.append("Set-Cookie", "ick=old; Expires=Thu, 01 Jan 2099 01:00:00 GMT");
  slow.append("Set-Cookie", "a=old; Max-Age=0; Max-Age=300");
  f.ctx.hubLoginCookies(f.qr.cookieJar, account, slow);
  assert.equal(f.cookies.get("ick").value, "");
  assert.equal(f.cookies.get("a").value, "");
  headers.append("Date", "Tue, 01 Jan 2019 00:00:00 GMT");
  f.ctx.hubLoginCookies(f.qr.cookieJar, account, headers);
  assert.equal(f.cookies.get("ick").value, "");
});

test("invalid initialization never creates an invisible waiting session", async () => {
  const params = { code: 70016, _sign: "fixture", qs: "fixture", callback: account };
  const challenge = { code: 0, lp: account + "/poll", loginUrl: account + "/fixture" };
  for (const steps of [
    [reply(params, 401)], [reply(params), reply(challenge, 403)],
    [reply(params), reply({ ...challenge, timeout: true })], [reply(params), reply({ ...challenge, timeout: 0 })],
    [reply(params), reply({ ...challenge, lp: "https://account.xiaomi.com@other.invalid/" })],
    [reply(params), reply({ ...challenge, loginUrl: "", qr: account + "/image" }), reply("<html>")],
  ]) {
    const { ctx, auth, qr } = fixture(...steps);
    auth.qrLogins.clear();
    qr.getQRCode = () => ctx.hubGetQRCode(qr);
    await assert.rejects(ctx.hubStartQr(auth, "flow", qr));
    assert.equal(auth.qrLogins.size, 0);
  }
});

test("a trusted login link survives an unusable image and starts exactly one bounded poll", async () => {
  const f = fixture(
    reply({ code: 70016, _sign: "fixture", qs: "fixture", callback: account, serviceParam: "a+/=" }),
    reply({ code: 0, lp: "/poll", loginUrl: account + "/fixture", qr: account + "/image", timeout: "600" }),
    reply("<html>"), reply({ code: 70002 }),
  );
  const { ctx, auth, qr } = f;
  auth.qrLogins.clear();
  qr.getQRCode = () => ctx.hubGetQRCode(qr);
  const result = await ctx.hubStartQr(auth, "flow", qr);
  try {
    assert.equal(result.loginUrl, account + "/fixture");
    assert.equal(result.qrcodeUrl, "");
    assert.equal(new URL(f.calls[0].url).searchParams.get("sid"), "mijia");
    assert.equal(new URL(f.calls[0].url).searchParams.get("_json"), "true");
    const browserLinkQuery = new URL(f.calls[1].url).searchParams;
    assert.equal(browserLinkQuery.get("serviceParam"), "a+/=");
    assert.equal(browserLinkQuery.has("_json"), false);
    assert.equal(f.calls[3].url, account + "/poll");
    assert.equal(f.calls[3].headers["X-Fetch-Timeout-Ms"], "25000");
    assert.equal(f.calls.length, 4);
    assert.ok(qr.expiresAt - Date.now() <= 300000);
  } finally {
    ctx.hubCancelQr(auth, "flow");
  }
});

test("concurrent account and device writes preserve other edits and reject an old generation", async () => {
  const { ctx } = fixture();
  let rows = [{ id: "one", pass_token: "same", devices: [{device_id:"d"}] }];
  const config = { getAccounts: async () => rows, async saveAccounts(next) {
    await new Promise(done => setImmediate(done)); rows = next;
  }};
  await Promise.all([
    ctx.hubSaveQrAccount(config, "one", {user_id:"one", services:{}}, "same"),
    ctx.hubSaveQrAccount(config, "two", {user_id:"two", services:{}}, "new"),
    ctx.hubEditAccount(config, "device", "one", {name:"Speaker"}, "d"),
  ]);
  assert.deepEqual(Array.from(rows, r => r.id), ["one", "two"]);
  assert.equal(rows[0].devices[0].name, "Speaker");
  let published = false;
  assert.equal(await ctx.hubSaveQrAccount(config, "one", {user_id:"one",services:{}}, "stale",
    { epoch: 0, previous: "same" }, () => {published=true;}), false);
  assert.equal(published, false);
  assert.equal(rows[0].pass_token, "same");
});

test("credential cookie selection uses target host, path and expiry, not the first name", () => {
  const { ctx } = fixture();
  const target = "https://api2.mina.mi.com/admin/v2/device_list";
  const jar = { export: () => [
    {name:"t",value:"other",domain:"account.xiaomi.com",path:"/"},
    {name:"t",value:"redirect",domain:"api2.mina.mi.com",path:"/sts"},
    {name:"t",value:"expired",domain:"api2.mina.mi.com",path:"/admin/v2",expires:0},
    {name:"t",value:"host-only",domain:"mi.com",path:"/admin/v2",hubHostOnly:true},
    {name:"t",value:"global",domain:"mi.com",path:"/"},
    {name:"t",value:"valid",domain:"api2.mina.mi.com",path:"/admin"},
  ] };
  assert.equal(ctx.hubCookie(jar, target, "t"), "valid");
  const narrow = { name: "t", value: "specific", domain: "api2.mina.mi.com", path: "/" };
  const broad = { ...narrow, domain: "mina.mi.com", value: "broad" };
  for (const items of [[broad, narrow], [narrow, broad]]) {
    assert.equal(ctx.hubCookie({ export: () => items }, target, "t"), "specific");
  }
  const old = {buildApiCookies: () => "same"}, newer = {buildApiCookies: () => "same"};
  old.hubCurrent = () => newer;
  assert.equal(ctx.hubMarkRejected(old, old, "same"), false);
  assert.equal(newer.hubRejected, undefined);
  assert.equal(ctx.hubMarkRejected(old, newer, "same"), true);
  assert.equal(newer.hubRejected, true);
});

test("logout invalidates the in-memory client even when storing the logout fails", async () => {
  const { ctx } = fixture();
  const manager = {minaClients: new Map([["a", {}]]), configManager: {
    getAccounts: async () => [{id:"a"}],
    saveAccounts: async () => { throw new Error("fixture write failure"); },
  }};
  const pending = ctx.hubEndSession(manager, "a", false);
  assert.equal(manager.minaClients.has("a"), false);
  await assert.rejects(pending, /fixture write failure/);
  assert.equal(manager.minaClients.has("a"), false);
});

// With SONGLOFT_MIOT_ENTRY pointing at main.js from the staged plugin these
// same fixtures call the pinned SDK classes, covering both packaging hooks.
function miioFixture(...steps) {
  const { ctx, qr, calls } = fixture(...steps);
  ctx.songloft = { log: { info() {}, warn() {}, error() {} } };
  if (process.env.SONGLOFT_MIOT_ENTRY) {
    const entry = readFileSync(process.env.SONGLOFT_MIOT_ENTRY, "utf8");
    const seam = "globalThis.onInit=";
    assert.equal(entry.split(seam).length, 2);
    Object.assign(ctx, { crypto: require("node:crypto"), TextEncoder, TextDecoder, atob });
    vm.runInNewContext(entry.replace(seam, "Object.assign(globalThis,{Auth:ke,Service:di,Login:ka});" + seam), ctx);
  }
  const mina = ctx.Auth ? new ctx.Auth() : { cookieJar: qr.cookieJar, tokenInfo: { services: {} } };
  return { ctx, calls, mina, exchange: sid => ctx.Auth ? mina.refreshByPassToken("fixture", "123", sid) :
    ctx.hubExchangeServiceToken(mina, "fixture", "123", sid, 12, 10, new URL(service).origin, "https://api.io.mi.com/app") };
}

test("each SID accepts only a grant in scope for its own consumer", async () => {
  for (const [sid, host, path, ok] of [
    ["xiaomiio", "api.io.mi.com", "/app/miotspec", true], ["micoapi", "api2.mina.mi.com", "/admin", true],
    ["xiaomiio", "api2.mina.mi.com", "/", false], ["micoapi", "api.io.mi.com", "/", false],
    ["xiaomiio", "api.io.mi.com", "/app/elsewhere", false], ["unknown", "api.io.mi.com", "/", false],
  ]) {
    const f = miioFixture(reply({ code: 0, location: "https://" + host + "/sts", ssecurity: "Zml4dHVyZQ==", nonce: 123 }),
      reply({}, 200, { "Set-Cookie": "serviceToken=fresh; Path=" + path }));
    const result = await f.exchange(sid);
    assert.equal(result.state, ok ? "success" : "failed", sid + "/" + host + path);
    if (ok) assert.equal(result.tokenInfo.services[sid].service_token, "fresh");
    else assert.equal(result.error, "QR_EXCHANGE");
  }
});

test("ticket exchange leaves only the current account grant for legacy verification login", async () => {
  for (const rotated of [false, true]) {
    const { ctx, calls, mina, exchange } = miioFixture(reply({ code: 0, nonce: "123", ssecurity: "fixture", location: service },
      200, rotated ? { "Set-Cookie": "passToken=rotated; Path=/pass" } : undefined),
      reply({}, 200, { "Set-Cookie": "serviceToken=speaker; Path=/" }));
    const kept = rotated ? "rotated" : "fixture";
    if (ctx.Login) {
      let row = { id: "user", devices: [], services: {} };
      const config = { getAccounts: async () => [row], saveAccounts: async ([next]) => { row = next; },
        updateAccount: async (_, edit) => { row = { ...row, ...edit }; } };
      const login = new ctx.Login(config, { setMinaClient() {} });
      login.startTokenRefresh = () => {}; // no real timers or network
      login.sessionManager.getOrCreateSession("user").auth = mina;
      mina.verifyUrl = account + "/fixture";
      mina.verifyTicket = async () => account + "/fixture";
      mina.followRedirectsForCookies = async () => mina.cookieJar.addFromHeaders(
        ["passToken=fixture; Path=/pass", "userId=123; Path=/pass"], account);
      assert.equal((await login.submitVerifyCode("user", "000000")).state, "success");
      assert.equal(row.pass_token, kept);
      assert.equal(row.login_method, "password");
    } else {
      assert.equal((await exchange("micoapi")).state, "success");
    }
    assert.equal(mina.cookieJar.getValue("passToken"), kept);
    assert.equal(mina.cookieJar.getValue("serviceToken"), undefined);
    assert.ok(!calls[1].headers.Cookie);
  }
});

test("renewal preserves other current grants in storage and the published client, not across rebinds", async () => {
  const { ctx } = miioFixture();
  let row = { id: "user", user_id: "123", login_method: "password", pass_token: "old", services: {
    micoapi: { service_token: "previous" }, xiaomiio: { service_token: "voice" },
  } }, current;
  const config = { getAccount: async () => row, getAccounts: async () => [row], saveAccounts: async ([next]) => { row = next; } };
  const login = ctx.Login ? new ctx.Login(config, { setMinaClient: (_, client) => { current = client.getTokenInfo(); } }) :
    { configManager: config, setupMinaClient: (id, info, pass, expected) =>
      ctx.hubSaveQrAccount(config, id, info, pass, expected, committed => { current = committed; }) };
  const info = { user_id: "123", services: { micoapi: { service_token: "new" } } };
  assert.equal(await ctx.hubCommitRenewal(login, "user", "old", { tokenInfo: info, passToken: "rotated" }, 0), true);
  assert.equal(row.services.micoapi.service_token, "new");
  assert.equal(row.services.xiaomiio.service_token, "voice");
  assert.deepEqual(current.services, row.services);
  assert.equal(row.pass_token, "rotated");
  assert.equal(row.login_method, "password");
  assert.equal(await login.setupMinaClient("user", { ...info, user_id: "456" }, undefined,
    { epoch: 1, previous: "rotated" }), false);
  assert.equal(await login.setupMinaClient("user", info, "new-binding"), true);
  assert.equal(row.services.xiaomiio, undefined);
  assert.equal(current.services.xiaomiio, undefined);
  assert.equal(row.login_method, "qrcode");
});

for (const outcome of ["save", "write error", "rebind", "logout"]) {
  test("lazy MiIO grant: " + outcome, async () => {
    const { ctx } = miioFixture();
    const speaker = { service_token: "latest-speaker" }, grant = { service_token: "miio", ssecurity: "fixture" };
    let rows = [{ id: "123", user_id: "123", pass_token: "old-pass", services: { micoapi: speaker }, devices: [] }];
    let info = { user_id: "123", services: { micoapi: { service_token: "client-speaker" } } };
    const client = { getTokenInfo: () => info, updateTokenInfo(next) { info = next; } };
    const manager = { minaClients: new Map([["123", client]]), getMinaClient(id) { return this.minaClients.get(id); },
      getAccount: async () => rows[0], configManager: { getAccounts: async () => rows, async saveAccounts(next) {
        if (outcome === "write error") throw new Error("synthetic write error");
        rows = next;
      } } };
    // Old SDK writer is deliberately available in packed red/green tests.
    manager.setAccountLoggedIn = async (_, next) => manager.configManager.saveAccounts([{ ...rows[0], services: next.services }]);
    let started, finish;
    const entered = new Promise(resolve => { started = resolve; });
    const exchange = () => { started(); return new Promise(resolve => { finish = resolve; }); };
    if (ctx.Auth) ctx.Auth.prototype.refreshByPassToken = exchange;
    const run = ctx.Service ? new ctx.Service(manager, manager.configManager).ensureXiaomiIOToken("123", client) :
      ctx.hubEnsureXiaomiIO({ accountManager: manager, configManager: manager.configManager }, "123", client, exchange);
    await entered;
    if (outcome === "rebind") await ctx.hubSaveQrAccount(manager.configManager, "123", { user_id: "123", services:
      { micoapi: { service_token: "new-speaker" } } }, "new-pass", null, () => manager.minaClients.set("123", {}));
    if (outcome === "logout") await ctx.hubEndSession(manager, "123", false);
    finish({ state: "success", tokenInfo: { user_id: "123", services: { xiaomiio: grant } } });
    if (outcome === "write error") await assert.rejects(run, /write error/);
    else assert.equal(await run, outcome === "save", outcome);
    assert.equal(info.services.xiaomiio, outcome === "save" ? grant : undefined, outcome);
    assert.equal(rows[0].services.xiaomiio, outcome === "save" ? grant : undefined, outcome);
    assert.equal(rows[0].services.micoapi?.service_token,
      outcome === "logout" ? undefined : outcome === "rebind" ? "new-speaker" : "latest-speaker");
    assert.equal(rows[0].pass_token, outcome === "logout" ? "" : outcome === "rebind" ? "new-pass" : "old-pass");
  });
}

test("packed TTS preserves the Mina fallback but never dispatches on a replaced client",
  { skip: !process.env.SONGLOFT_MIOT_ENTRY }, async () => {
    for (const rebind of [false, true]) {
      const { ctx } = miioFixture();
      let sent = 0;
      const client = { textToSpeech(_device, _text, options) {
        if (options.isCurrent?.() === false) return false;
        sent++; return true;
      } };
      let current = client;
      const svc = new ctx.Service({ getMinaClient() { return current; } }, {});
      svc.cancelInterrupt = () => {};
      svc.getDeviceIdentity = async () => ({ hardware: "L06A", miotDID: "fixture" });
      svc.ensureXiaomiIOToken = async () => { if (rebind) current = {}; return false; };
      assert.equal(await svc.textToSpeech("123", "speaker", "test"), !rebind);
      assert.equal(sent, rebind ? 0 : 1);
    }
  });
