// Xiaomi QR login for Songloft's QuickJS runtime. Keep the grant and the
// signed micoapi exchange inside MIoT. Only fixed reasons cross the Hub API.
const HUB_ACCOUNT = "https://account.xiaomi.com";

class HubLoginError extends Error {}

function hubXiaomiUrl(value, accountOnly = true) {
  if (typeof value !== "string" || /[\s\x00-\x1f\x7f\\]/.test(value)) return "";
  const url = /^\/(?!\/)/.test(value) ? HUB_ACCOUNT + value : value;
  // The host's URL polyfill does not parse userinfo. Match the entire authority.
  const match = /^https:\/\/((?:[a-z0-9-]+\.)*(?:xiaomi\.com|mi\.com))(?::443)?(?:[/?#]|$)/i.exec(url);
  if (!match || (accountOnly && !/(^|\.)account\.xiaomi\.com$/i.test(match[1]))) return "";
  return url;
}

function hubLoginValue(value) {
  return typeof value === "string" && value && !/[\s;\x00-\x1f\x7f]/.test(value) &&
    value.toUpperCase() !== "EXPIRED" ? value : "";
}

function hubLoginDate(raw) {
  // The host folds duplicate Date headers. Do not pick one of two server clocks.
  if (!raw || raw.length > 100 || (raw.match(/\d\d:\d\d:\d\d/g) || []).length !== 1) return NaN;
  const text = raw.trim();
  return Date.parse(/\d\d:\d\d:\d\d$/.test(text) ? text + " GMT" : text);
}

function hubLoginCookies(jar, url, headers) {
  const now = Date.now();
  const date = hubLoginDate(headers.get("Date"));
  const parsed = new URL(url);
  const host = parsed.hostname.toLowerCase();
  for (const raw of headers.getSetCookie()) {
    const [cookie] = hubParseSetCookie([raw], url);
    if (!cookie) continue;
    const domain = cookie.domain.toLowerCase();
    if (!/(^|\.)(xiaomi\.com|mi\.com)$/.test(domain) ||
        (host !== domain && !host.endsWith("." + domain))) continue;
    cookie.domain = domain;
    cookie.hubHostOnly = !raw.split(";").slice(1).some(s => /^\s*domain\s*=/i.test(s));
    // The SDK defaults to the whole request path. A cookie without Path
    // belongs to its directory, so a sibling endpoint can rotate or clear it.
    cookie.path = parsed.pathname.slice(0, parsed.pathname.lastIndexOf("/")) || "/";
    delete cookie.expires; // Ignore the SDK parser's permissive parseInt/Date.parse result.
    let age, expires;
    for (const attr of raw.split(";").slice(1)) {
      const split = attr.indexOf("=");
      if (split < 0) continue;
      const name = attr.slice(0, split).trim().toLowerCase();
      const value = attr.slice(split + 1).trim();
      if (name === "path" && value.startsWith("/")) cookie.path = value;
      if (name === "max-age" && /^-?\d+$/.test(value)) {
        age = Math.min(age ?? Infinity, Number(value));
      }
      if (name === "expires") {
        const expiry = hubLoginDate(value);
        if (Number.isFinite(expiry)) expires = Math.min(expires ?? Infinity, expiry);
      }
    }
    if (age !== undefined) cookie.expires = now + age * 1000;
    else if (Number.isFinite(expires)) {
      cookie.expires = expires <= Date.UTC(1980, 0, 1) ? 0 : now + expires - (Number.isFinite(date) ? date : now);
    }
    if (cookie.expires <= now || !hubLoginValue(cookie.value)) cookie.value = "";
    jar.add([cookie]);
  }
}

// Select the cookie the consuming endpoint can actually use; a successful
// redirect may also have set the same name for another host or a narrower path.
function hubCookie(jar, target, name) {
  const url = new URL(target), path = url.pathname || "/", host = url.hostname.toLowerCase();
  const now = Date.now();
  let best;
  for (const c of jar.export()) {
    const domain = c.domain, scope = c.path || "/";
    if (c.name !== name || (c.expires !== undefined && c.expires <= now) ||
        (host !== domain && (c.hubHostOnly || !host.endsWith("." + domain))) ||
        (path !== scope && !(path.startsWith(scope) && (scope.endsWith("/") || path[scope.length] === "/")))) continue;
    if (!best || scope.length > best.path.length ||
        (scope.length === best.path.length && (domain.length > best.domain.length ||
          (domain === best.domain && (c.hubHostOnly || !best.hubHostOnly))))) {
      best = { ...c, path: scope };
    }
  }
  return hubLoginValue(best?.value);
}

async function hubLoginRequest(url, agent, cookies, timeout) {
  if (!hubXiaomiUrl(url, false) || timeout < 100) throw new HubLoginError("QR_NETWORK");
  const headers = {
    "User-Agent": agent, "X-Fetch-No-Redirect": "1", "X-Fetch-Timeout-Ms": String(timeout),
  };
  if (cookies) headers.Cookie = cookies;
  const response = await fetch(url, { method: "GET", headers });
  if (response.status === 401 || response.status === 403) throw new HubLoginError("QR_HTTP_" + response.status);
  if (response.status === 429) throw new HubLoginError("QR_LIMIT");
  return response;
}

async function hubLoginJson(response) {
  if (response.status !== 200) throw new HubLoginError("QR_NETWORK");
  const raw = (await response.text()).trim().replace(/^&&&START&&&/, "");
  let data;
  try { data = JSON.parse(raw); } catch { throw new HubLoginError("QR_INVALID"); }
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new HubLoginError("QR_INVALID");
  if (data.notificationUrl) throw new HubLoginError("QR_CHALLENGE");
  const rawCode = data.code ?? 0;
  if (!["string", "number"].includes(typeof rawCode) || !/^\d{1,9}$/.test(String(rawCode))) {
    throw new HubLoginError("QR_INVALID");
  }
  const code = Number(rawCode);
  if ([20024, 85005, 100001].includes(code)) throw new HubLoginError("QR_LIMIT");
  if ([10001, 10003, 10011, 550025000].includes(code)) throw new HubLoginError("QR_UNAVAILABLE");
  if ([21314, 21317, 21327, 24017].includes(code)) throw new HubLoginError("QR_SESSION");
  if (code === 350008) throw new HubLoginError("QR_FROZEN");
  return { raw, data, code };
}

async function hubQrImage(qr, url) {
  if (!url) return "";
  try {
    const account = hubXiaomiUrl(url);
    const response = await hubLoginRequest(url, qr.userAgent, account && qr.cookieJar.getCookieHeader(url), 5000);
    if (response.status !== 200) return "";
    const bytes = new Uint8Array(await response.arrayBuffer());
    if (!bytes.length || bytes.length > 256 * 1024) return "";
    const head = String.fromCharCode(...bytes.slice(0, 8));
    const type = head === "\x89PNG\r\n\x1a\n" ? "png" : head.startsWith("\xff\xd8\xff") ? "jpeg" :
      /^GIF8[79]a/.test(head) ? "gif" : "";
    if (!type) return "";
    if (account) hubLoginCookies(qr.cookieJar, url, response.headers);
    let binary = "";
    for (let i = 0; i < bytes.length; i += 4096) binary += String.fromCharCode(...bytes.subarray(i, i + 4096));
    return "data:image/" + type + ";base64," + btoa(binary);
  } catch {
    return ""; // A trusted loginUrl can still be opened or rendered locally.
  }
}

async function hubGetQRCode(qr) {
  const jar = qr.cookieJar;
  jar.addFromHeaders(["sdkVersion=3.8.6; Path=/", "deviceId=" + qr.deviceId + "; Path=/"], HUB_ACCOUNT);
  const init = async url => {
    const response = await hubLoginRequest(url, qr.userAgent, jar.getCookieHeader(url), 10000);
    const result = await hubLoginJson(response);
    hubLoginCookies(jar, url, response.headers);
    return result;
  };
  // mijia supplies the QR challenge. micoapi is the speaker service, not the QR SID.
  const first = await init(HUB_ACCOUNT + "/pass/serviceLogin?sid=mijia&_json=true");
  const { qs, callback, _sign, serviceParam } = first.data;
  if (![0, 70016].includes(first.code) || ![qs, callback, _sign].every(v => typeof v === "string" && v)) {
    throw new HubLoginError("QR_INIT");
  }
  // The returned login URL is opened by a browser; request its standard
  // interactive presentation rather than the JSON-only presentation.
  const query = new URLSearchParams({ _qrsize: "240", qs, sid: "mijia", _sign, callback,
    _dc: String(Date.now()) });
  if (typeof serviceParam === "string" && serviceParam) query.set("serviceParam", serviceParam);
  const { data, code } = await init(HUB_ACCOUNT + "/longPolling/loginUrl?" + query);
  const loginUrl = hubXiaomiUrl(data.loginUrl);
  qr.pollUrl = hubXiaomiUrl(data.lp);
  const timeout = data.timeout ?? 300;
  if (code !== 0 || data.code == null || !qr.pollUrl || !["number", "string"].includes(typeof timeout) ||
      !/^\d{1,9}$/.test(String(timeout)) || Number(timeout) <= 0) {
    throw new HubLoginError("QR_INIT");
  }
  qr.expiresAt = Date.now() + Math.min(300, Number(timeout)) * 1000;
  const qrcodeUrl = await hubQrImage(qr, hubXiaomiUrl(data.qr, false));
  if (!qrcodeUrl && !loginUrl) throw new HubLoginError("QR_IMAGE");
  qr.updateState("waiting");
  return { qrcodeUrl, loginUrl };
}

async function hubPollQR(qr) {
  const remaining = qr.expiresAt - Date.now();
  if (remaining < 100) return { state: qr.unavailable ? "failed" : "expired",
    message: qr.unavailable ? "QR_NETWORK" : "QR_TIMEOUT" };
  const pending = { state: qr.state, message: "" };
  let response;
  try {
    response = await hubLoginRequest(qr.pollUrl, qr.userAgent,
      qr.cookieJar.getCookieHeader(qr.pollUrl), Math.min(25000, remaining));
  } catch (error) {
    if (qr.cancelled) return pending;
    if (!(error instanceof HubLoginError) && /timeout|timed out|deadline/i.test(String(error))) {
      qr.unavailable = false;
      return pending;
    }
    throw error;
  }
  if (qr.cancelled) return pending;
  qr.unavailable = response.status === 408 || response.status >= 500;
  if (qr.unavailable) return { ...pending, message: "QR_RETRY" };
  const { data, code } = await hubLoginJson(response);
  if (qr.cancelled) return pending;
  hubLoginCookies(qr.cookieJar, qr.pollUrl, response.headers);
  if (code === 70016) return pending;
  if (code === 70002) {
    qr.updateState("scanned");
    return { state: "scanned", message: "" };
  }
  if ([70008, 70024, 70031].includes(code)) return { state: "expired", message: "QR_EXPIRED" };
  if (code !== 0) throw new HubLoginError("QR_REJECTED");
  // An identity alone can arrive before the phone has confirmed the login.
  if (!data.userId || !(data.passToken || data.location)) return pending;
  if (!(typeof data.userId === "string" || Number.isSafeInteger(data.userId)) ||
      (!data.passToken && typeof data.location !== "string")) throw new HubLoginError("QR_INVALID");
  qr.cookieJar.purgeExpired();
  const passToken = hubLoginValue(data.passToken || hubCookie(qr.cookieJar, HUB_ACCOUNT + "/pass/serviceLogin", "passToken"));
  const userId = String(data.userId);
  if (!passToken || !/^\d+$/.test(userId)) throw new HubLoginError("QR_INVALID");
  // Never follow the unsigned confirmation location. Exchange only on the
  // next poll from a workbench that is still displaying this session.
  qr.grant = { passToken, userId, cUserId: hubLoginValue(data.cUserId) };
  qr.updateState("scanned");
  return { state: "scanned", message: "QR_CONFIRMING" };
}

// Keep MinaAuth's nonce extraction, clientSign and token lifetime. Neither an
// HTTP error with a cookie nor a cookie left over from serviceLogin is a grant.
async function hubExchangeServiceToken(auth, passToken, userId, sid, lifetime, redirects, minaBase, miioBase) {
  const target = sid === "micoapi" ? minaBase + "/admin/v2/device_list" :
    sid === "xiaomiio" ? miioBase + "/miotspec/action" : "";
  if (!target) return { state: "failed", error: "QR_EXCHANGE" };
  const deadline = Date.now() + 26000;
  const service = HUB_ACCOUNT + "/pass/serviceLogin?sid=" + encodeURIComponent(sid) + "&_json=true";
  const cookies = ["passToken=" + passToken, "userId=" + userId, "deviceId=" + auth.deviceId, "sdkVersion=3.8.6"];
  const cUserId = hubCookie(auth.cookieJar, service, "cUserId");
  if (cUserId) cookies.push("cUserId=" + cUserId);
  try {
    const response = await hubLoginRequest(service, auth.userAgent, cookies.join("; "), 10000);
    const { data, raw, code } = await hubLoginJson(response);
    const location = hubXiaomiUrl(data.location, false);
    if (code || (data.userId && String(data.userId) !== userId) || !location) {
      throw new HubLoginError("QR_EXCHANGE");
    }
    const nonce = hubExtractNumber(raw, "nonce") || data.nonce;
    const security = data.ssecurity;
    if (!nonce || !hubLoginValue(security)) throw new HubLoginError("QR_EXCHANGE");
    let url = hubAppendQuery(location, {
      _userIdNeedEncrypt: "true", clientSign: hubClientSign(nonce, security),
    });
    const jar = auth.cookieJar;
    jar.clear();
    hubLoginCookies(jar, service, response.headers);
    const rotated = hubLoginValue(hubCookie(jar, service, "passToken"));
    jar.clear();
    for (let hop = 0; hop <= redirects; hop++) {
      if (auth.qr?.cancelled) throw new HubLoginError("QR_GONE");
      const sts = await hubLoginRequest(url, auth.userAgent, jar.getCookieHeader(url), deadline - Date.now());
      const redirect = [301, 302, 303, 307, 308].includes(sts.status);
      if (!redirect && !sts.ok) break;
      hubLoginCookies(jar, url, sts.headers);
      if (redirect) {
        const next = sts.headers.get("Location");
        if (!next || /[\s\x00-\x1f\x7f\\]/.test(next) || /^(?!https:)[a-z][a-z0-9+.-]*:/i.test(next)) break;
        url = hubXiaomiUrl(hubResolveUrl(url, next), false);
        if (!url) break;
        continue;
      }
      jar.purgeExpired();
      const token = hubCookie(jar, target, "serviceToken");
      const id = hubCookie(jar, target, "userId");
      if (!token || (id && id !== userId)) break;
      auth.tokenInfo.user_id = userId;
      auth.tokenInfo.services[sid] = {
        service_token: token, ssecurity: hubCookie(jar, target, "ssecurity") || security,
        expires_at: Date.now() + lifetime * 3600000,
      };
      // The verification-code flow reads passToken from the account jar, not
      // the exchange result. Restore only this account after the STS hops.
      const kept = rotated || passToken;
      jar.clear();
      jar.add([{ name: "passToken", value: kept, domain: "account.xiaomi.com", path: "/pass", secure: true, hubHostOnly: true },
        { name: "userId", value: userId, domain: "account.xiaomi.com", path: "/pass", secure: true, hubHostOnly: true }]);
      return { state: "success", tokenInfo: auth.tokenInfo, passToken: kept };
    }
  } catch (error) {
    if (error instanceof HubLoginError) return { state: "failed", error: error.message };
  }
  return { state: "failed", error: "QR_EXCHANGE" };
}

// Use the same read-only device-list probe on first bind, renewal and restart.
// A valid account may have no speakers. An HTTP refusal can never validate it.
async function hubVerifySpeaker(client, base, timeout = 10000) {
  const response = await hubLoginRequest(base + "/admin/v2/device_list?master=1",
    client.userAgent, client.buildApiCookies(), timeout);
  const { data, code } = await hubLoginJson(response);
  if (data.code == null || code !== 0) throw new HubLoginError("QR_EXCHANGE");
}

// An explicit 401 is stronger evidence than the local scheduled-refresh
// threshold. Keep the SDK's per-account cooldown around this callback.
async function hubRefreshRejected(service, id) {
  const config = service.configManager, epoch = hubEpoch(config, id);
  const current = service.accountManager.getMinaClient(id);
  const account = await config.getAccount(id);
  if (epoch !== hubEpoch(config, id) || current !== service.accountManager.getMinaClient(id)) return false;
  if (!["qrcode", "token"].includes(account?.login_method)) return service.refreshToken(id);
  if (!account.pass_token || !account.user_id) return false;
  return service.refreshServiceTokenByPassToken(id, account.pass_token, account.user_id);
}

// A cached token can be rejected before its advertised expiry. Only an
// explicit 401 on the startup path permits a single standard passToken renewal.
async function hubColdRejected(service, id, userId, usedToken, epoch) {
  const config = service.configManager, a = await config.getAccount(id);
  if (!a || hubEpoch(config, id) !== epoch || !["qrcode", "token"].includes(a.login_method) ||
      a.user_id !== userId || a.services?.micoapi?.service_token !== usedToken || !a.pass_token) return false;
  return service.refreshServiceTokenByPassToken(id, a.pass_token, userId);
}

function hubMarkRejected(client, dispatched, sentCookie) {
  const current = client.hubCurrent ? client.hubCurrent() : client;
  if (!current || current !== dispatched || current.buildApiCookies() !== sentCookie) return false;
  current.hubRejected = true;
  return true;
}

function hubEpoch(config, id) { return config.hubEpochs?.get(id) || 0; }
function hubBump(config, id) {
  if (!config.hubEpochs) config.hubEpochs = new Map();
  config.hubEpochs.set(id, hubEpoch(config, id) + 1);
}

// Cover the complete read/modify/save/publish operation, not just saveAccounts.
// Never hold this queue over network validation. A failed writer releases it.
function hubAccountWrite(config, operation) {
  const result = (config.hubAccountsTail || Promise.resolve()).then(async () =>
    operation((await config.getAccounts()).slice()));
  config.hubAccountsTail = result.catch(() => {});
  return result;
}

function hubEditAccount(config, kind, id, data, deviceId) {
  return hubAccountWrite(config, async rows => {
    const at = rows.findIndex(a => a.id === id);
    if (kind === "add") {
      if (at >= 0) throw new Error("Account already exists");
      rows.push(data);
    } else {
      if (at < 0) throw new Error("Account not found");
      if (kind === "remove") rows.splice(at, 1);
      else {
        if (kind === "merge") data = data(rows[at]);
        if (kind === "device") {
          const devices = rows[at].devices.slice(), pos = devices.findIndex(d => d.device_id === deviceId);
          if (pos < 0) throw new Error("Device not found");
          devices[pos] = { ...devices[pos], ...data };
          data = { devices };
        }
        rows[at] = { ...rows[at], ...data, updated_at: new Date().toISOString() };
      }
    }
    await config.saveAccounts(rows);
    if (kind === "add" || kind === "remove" || ["services", "user_id", "pass_token", "password", "login_method"]
        .some(k => Object.prototype.hasOwnProperty.call(data || {}, k))) hubBump(config, id);
  });
}

// Old speaker bindings may lack the optional MiIO credential. The exchange
// runs outside the account queue; it owns only this SID, not the whole row.
async function hubEnsureXiaomiIO(service, id, client, exchange) {
  const config = service.configManager, manager = service.accountManager;
  const epoch = hubEpoch(config, id);
  const current = () => hubEpoch(config, id) === epoch && manager.getMinaClient(id) === client;
  const valid = grant => grant?.service_token && grant.ssecurity &&
    (!grant.expires_at || grant.expires_at > Date.now());
  const publish = (grant, user) => {
    const info = client.getTokenInfo();
    client.updateTokenInfo({ ...info, user_id: info.user_id || user, services: { ...info.services, xiaomiio: grant } });
  };
  if (!current()) return false;
  if (valid(client.getTokenInfo().services.xiaomiio)) return true;
  const account = await manager.getAccount(id);
  if (!account || !current()) return false;
  if (valid(account.services.xiaomiio)) {
    publish(account.services.xiaomiio, account.user_id);
    return true;
  }
  const { pass_token: pass, user_id: user } = account;
  if (!pass || !user) return false;
  const result = await exchange(pass, user);
  const grant = result.tokenInfo?.services.xiaomiio;
  if (result.state !== "success" || result.tokenInfo?.user_id !== user || !valid(grant)) {
    songloft.log.warn("[MinaService] MiIO credential unavailable: " + (result.error || "QR_EXCHANGE"));
    return false;
  }
  return hubAccountWrite(config, async rows => {
    const at = rows.findIndex(a => a.id === id), row = rows[at];
    if (!current() || !row || row.user_id !== user || row.pass_token !== pass) return false;
    rows[at] = { ...row, updated_at: new Date().toISOString(), services: { ...row.services, xiaomiio: grant } };
    await config.saveAccounts(rows);
    if (!current()) return false;
    publish(grant, user);
    return true;
  });
}

async function hubEndSession(manager, id, remove) {
  // Preserve the SDK's immediate local sign-out even when storage fails.
  // A bind already waiting ahead of us may still publish while we wait.
  manager.minaClients.delete(id);
  try {
    await hubEditAccount(manager.configManager, remove ? "remove" : "update", id,
      remove ? undefined : { services: {}, pass_token: "" });
  } finally {
    manager.minaClients.delete(id);
  }
  if (remove) await manager.configManager.removePlaylistProgressByAccount(id);
}

async function hubCommitRenewal(service, id, previous, result, epoch) {
  const a = await service.configManager.getAccount(id);
  if (!a || a.pass_token !== previous) return false;
  return service.setupMinaClient(id, result.tokenInfo, result.passToken, { epoch, previous });
}

async function hubExchangeQr(qr, auth, Client, base, passToken, userId, cUserId) {
  const deadline = Date.now() + 27000;
  auth.qr = qr;
  auth.tokenInfo.device_id = auth.deviceId = qr.deviceId;
  auth.userAgent = qr.userAgent;
  if (cUserId) auth.cookieJar.addFromHeaders(["cUserId=" + cUserId + "; Path=/"], HUB_ACCOUNT);
  const result = await auth.refreshByPassToken(passToken, userId, qr.sid);
  if (qr.cancelled) throw new HubLoginError("QR_GONE");
  if (result.state === "success") {
    await hubVerifySpeaker(new Client(result.tokenInfo), base, Math.min(10000, deadline - Date.now()));
  }
  return result;
}

function hubCancelQr(service, id) {
  const qr = service.qrLogins.get(id);
  if (!qr) return;
  service.qrLogins.delete(id);
  clearTimeout(qr.expiryTimer);
  qr.cancelled = true;
  qr.grant = null;
  qr.verified = null;
  qr.cookieJar.clear();
}

async function hubStartQr(service, id, qr) {
  if (service.qrLogins.size >= 8 || service.qrLogins.has(id)) throw new HubLoginError("QR_LIMIT");
  service.qrLogins.set(id, qr);
  try {
    const result = await qr.getQRCode();
    if (service.qrLogins.get(id) !== qr || qr.expiresAt <= Date.now()) throw new HubLoginError("QR_TIMEOUT");
    qr.expiryTimer = setTimeout(() => hubCancelQr(service, id), qr.expiresAt - Date.now() + 30000);
    qr.progress = { state: "waiting", message: "" };
    void hubAdvanceQr(qr);
    return result;
  } catch (error) {
    if (service.qrLogins.get(id) === qr) hubCancelQr(service, id);
    throw error instanceof HubLoginError ? error : new HubLoginError("QR_NETWORK");
  }
}

async function hubSetToken(service, auth, Client, base, passToken, userId, cUserId, deviceId) {
  const uid = (typeof userId === "string" || Number.isSafeInteger(userId)) ? String(userId).trim() : "";
  const pt = hubLoginValue(passToken);
  const cuid = hubLoginValue(cUserId);
  const dev = hubLoginValue(deviceId);
  if (!/^\d+$/.test(uid) || !pt) return { state: "failed", message: "QR_INVALID" };
  let result;
  try {
    if (dev) auth.tokenInfo.device_id = auth.deviceId = dev;
    if (cuid) auth.cookieJar.addFromHeaders(["cUserId=" + cuid + "; Path=/"], HUB_ACCOUNT);
    result = await auth.refreshByPassToken(pt, uid, "micoapi");
    if (result.state !== "success" || !result.tokenInfo) {
      return { state: "failed", message: result.error || "QR_EXCHANGE" };
    }
    await hubVerifySpeaker(new Client(result.tokenInfo), base, 10000);
  } catch (error) {
    return { state: "failed", message: error instanceof HubLoginError ? error.message : "QR_NETWORK" };
  }
  try {
    const saved = await service.setupMinaClient(uid, result.tokenInfo, result.passToken || pt, undefined, "token");
    if (saved === false) return { state: "failed", message: "QR_SAVE" };
    service.startTokenRefresh(uid);
    return { state: "success", account_id: uid, message: "" };
  } catch {
    return { state: "failed", message: "QR_SAVE" };
  }
}

// Publish the client only after saving the service and renewal credentials
// together. Avoid mutating the SDK's cached accounts on a failed storage write.
function hubSaveQrAccount(config, id, tokenInfo, passToken, expected, publish, method) {
  return hubAccountWrite(config, async accounts => {
    const index = accounts.findIndex(a => a.id === id);
    if (expected && (hubEpoch(config, id) !== expected.epoch || accounts[index]?.user_id !== tokenInfo.user_id ||
        (expected.previous !== undefined && accounts[index]?.pass_token !== expected.previous) ||
        (expected.cached !== undefined && accounts[index]?.services?.micoapi?.service_token !== expected.cached))) return false;
    if (index < 0 && !passToken) return false;
    const now = new Date().toISOString();
    const account = accounts[index] || { id, account: id, password: "", devices: [],
      last_selected_device_id: "", created_at: now };
    // Refresh/restore owns the refreshed SIDs only. A fresh binding must not
    // inherit the previous binding's grants, even if the row ID is reused.
    const services = expected ? { ...account.services, ...tokenInfo.services } : tokenInfo.services;
    accounts[index < 0 ? accounts.length : index] = { ...account, updated_at: now,
      auth_type: "token", user_id: tokenInfo.user_id || id, services,
      ...(passToken ? { pass_token: passToken } : {}),
      ...(passToken && !expected ? { login_method: method || "qrcode" } : {}) };
    await config.saveAccounts(accounts);
    hubBump(config, id);
    if (publish) publish({ ...tokenInfo, services });
    return true;
  });
}

// Songloft serializes requests to a plugin. Keep slow Xiaomi requests off the
// foreground worker so a cancel can run during a long poll or signed exchange.
// Background completion must never persist an account by itself.
async function hubAdvanceQr(qr) {
  if (qr.cancelled) return;
  qr.busy = true;
  try {
    if (!qr.grant) {
      const progress = await qr.poll();
      if (!qr.cancelled) qr.progress = progress;
    } else {
      const { userId, passToken, cUserId } = qr.grant;
      const exchange = await qr.exchangeToken(passToken, userId, cUserId);
      if (exchange.state !== "success") throw new HubLoginError(exchange.error);
      if (!qr.cancelled) qr.verified = exchange;
    }
  } catch (error) {
    if (!qr.cancelled) {
      qr.progress = { state: "failed", message: error instanceof HubLoginError ? error.message : "QR_NETWORK" };
    }
  } finally {
    qr.busy = false;
  }
}

async function hubPollQrLogin(service, id) {
  const qr = service.qrLogins.get(id);
  if (!qr) return { state: "failed", message: "QR_GONE" };
  const progress = qr.progress;
  if (qr.busy) return progress;
  if (qr.verified) {
    const { userId } = qr.grant;
    const { tokenInfo, passToken } = qr.verified;
    hubCancelQr(service, id);
    try {
      await service.setupMinaClient(userId, tokenInfo, passToken);
      service.startTokenRefresh(userId);
      return { state: "confirmed", account_id: userId, message: "" };
    } catch {
      return { state: "failed", message: "QR_SAVE" };
    }
  }
  if (qr.isTerminalState(progress.state)) hubCancelQr(service, id);
  else void hubAdvanceQr(qr);
  return progress;
}
