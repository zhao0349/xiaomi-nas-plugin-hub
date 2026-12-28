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
    // The SDK defaults to the whole request path. A cookie without Path
    // belongs to its directory, so a sibling endpoint can rotate or clear it.
    cookie.path = parsed.pathname.slice(0, parsed.pathname.lastIndexOf("/")) || "/";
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
  const query = new URLSearchParams({ _qrsize: "240", qs, sid: "mijia", _sign, callback,
    _json: "true", _dc: String(Date.now()) });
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
    if (!(error instanceof HubLoginError) && /timeout|timed out|deadline/i.test(String(error))) {
      qr.unavailable = false;
      return pending;
    }
    throw error;
  }
  qr.unavailable = response.status === 408 || response.status >= 500;
  if (qr.unavailable) return { ...pending, message: "QR_RETRY" };
  const { data, code } = await hubLoginJson(response);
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
  const passToken = hubLoginValue(data.passToken || qr.cookieJar.getValue("passToken"));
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
async function hubExchangeServiceToken(auth, passToken, userId, sid, lifetime, redirects) {
  const deadline = Date.now() + 26000;
  const service = HUB_ACCOUNT + "/pass/serviceLogin?sid=" + encodeURIComponent(sid) + "&_json=true";
  const cookies = ["passToken=" + passToken, "userId=" + userId, "deviceId=" + auth.deviceId, "sdkVersion=3.8.6"];
  const cUserId = auth.cookieJar.getValue("cUserId");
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
    const rotated = hubLoginValue(jar.getValue("passToken"));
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
      const token = hubLoginValue(jar.getValue("serviceToken"));
      const id = jar.getValue("userId");
      if (!token || (id && id !== userId)) break;
      auth.tokenInfo.user_id = userId;
      auth.tokenInfo.services[sid] = {
        service_token: token, ssecurity: jar.getValue("ssecurity") || security,
        expires_at: Date.now() + lifetime * 3600000,
      };
      return { state: "success", tokenInfo: auth.tokenInfo, passToken: rotated || passToken };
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
  const account = await service.configManager.getAccount(id);
  if (account?.login_method !== "qrcode") return service.refreshToken(id);
  const client = service.accountManager.getMinaClient(id);
  if (client) client.hubRejected = true;
  if (!account.pass_token || !account.user_id) return false;
  return service.refreshServiceTokenByPassToken(id, account.pass_token, account.user_id);
}

async function hubCommitRenewal(service, id, previous, result) {
  const account = await service.configManager.getAccount(id);
  // Do not overwrite a newer binding while a background refresh was in flight.
  if (!account || account.pass_token !== previous) return false;
  if (account.login_method === "qrcode" && id === result.tokenInfo.user_id) {
    await service.setupMinaClient(id, result.tokenInfo, result.passToken);
  } else {
    await service.setupMinaClient(id, result.tokenInfo);
    await service.saveTokenInfo(id, result.tokenInfo);
  }
  return true;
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

// Publish the client only after saving the service and renewal credentials
// together. Avoid mutating the SDK's cached accounts on a failed storage write.
async function hubSaveQrAccount(config, id, tokenInfo, passToken) {
  const accounts = (await config.getAccounts()).slice();
  const index = accounts.findIndex(account => account.id === id);
  const now = new Date().toISOString();
  const previous = accounts[index] || {
    id, account: id, password: "", devices: [], last_selected_device_id: "", created_at: now,
  };
  accounts[index < 0 ? accounts.length : index] = {
    ...previous, updated_at: now, auth_type: "token", login_method: "qrcode",
    user_id: id, pass_token: passToken, services: tokenInfo.services,
  };
  await config.saveAccounts(accounts);
}

// Songloft serializes requests to a plugin. Keep slow Xiaomi requests off the
// foreground worker so a cancel can run during a long poll or signed exchange.
// Background completion must never persist an account by itself.
async function hubAdvanceQr(qr) {
  qr.busy = true;
  try {
    if (!qr.grant) {
      qr.progress = await qr.poll();
    } else {
      const { userId, passToken, cUserId } = qr.grant;
      const exchange = await qr.exchangeToken(passToken, userId, cUserId);
      if (exchange.state !== "success") throw new HubLoginError(exchange.error);
      if (!qr.cancelled) qr.verified = exchange;
    }
  } catch (error) {
    qr.progress = { state: "failed", message: error instanceof HubLoginError ? error.message : "QR_NETWORK" };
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
