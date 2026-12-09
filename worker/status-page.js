// Roche's status page on Cloudflare Workers.
//
// Roche (on the Muse VM) POSTs its status page to /push every few minutes,
// signed with PUSH_SECRET. People log in with Discord; the page is shown
// only to the user ids in ALLOWED_USER_IDS, or to members of
// ALLOWED_GUILD_ID who have one of ALLOWED_ROLE_IDS. No dependencies.
//
// Bindings (see wrangler.toml and README.md):
//   STATUS                 KV namespace
//   DISCORD_CLIENT_ID      the Discord application's id (vars)
//   ALLOWED_USER_IDS       comma-separated user ids (vars)
//   ALLOWED_GUILD_ID       a server id (vars, optional)
//   ALLOWED_ROLE_IDS       comma-separated role ids in that server (vars, optional)
//   DISCORD_CLIENT_SECRET  secret
//   PUSH_SECRET            secret, the same as Roche's status-push-secret
//   SESSION_SECRET         secret, signs the login cookie

const PUSH_WINDOW = 300;        // seconds a push signature stays good
const MAX_PAGE = 2 * 1024 * 1024;
const SESSION_HOURS = 6;        // then log in again (roles are checked again)
const STALE_MINUTES = 15;       // warn when Roche has not pushed for this long
const DISCORD = "https://discord.com";
const enc = new TextEncoder();

const SECURITY_HEADERS = {
  "Content-Security-Policy":
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; " +
    "form-action 'none'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Cache-Control": "no-store",
};

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    try {
      if (url.pathname === "/push" && request.method === "POST") return await push(request, env);
      if (request.method !== "GET") return text("Method not allowed", 405);
      if (url.pathname === "/") return await page(request, env);
      if (url.pathname === "/login") return await login(url, env);
      if (url.pathname === "/callback") return await callback(request, url, env, ctx);
      if (url.pathname === "/logout") return logout();
      return text("Not found", 404);
    } catch (err) {
      console.log("error", err && err.stack);
      return text("Something went wrong.", 500);
    }
  },
};

// -- small helpers -------------------------------------------------------------
export function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function text(body, status = 200) {
  return new Response(body, {
    status, headers: { "Content-Type": "text/plain; charset=utf-8", ...SECURITY_HEADERS } });
}

function html(body, status = 200, extra = {}) {
  return new Response(body, {
    status, headers: { "Content-Type": "text/html; charset=utf-8", ...SECURITY_HEADERS, ...extra } });
}

function redirect(to, cookies = []) {
  const headers = new Headers({ Location: to, ...SECURITY_HEADERS });
  for (const c of cookies) headers.append("Set-Cookie", c);
  return new Response(null, { status: 302, headers });
}

function cookie(name, value, maxAge) {
  return `${name}=${value}; Path=/; Max-Age=${maxAge}; HttpOnly; Secure; SameSite=Lax`;
}

function readCookie(request, name) {
  for (const part of (request.headers.get("Cookie") || "").split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return v.join("=");
  }
  return null;
}

function list(value) {
  return String(value || "").split(",").map((s) => s.trim()).filter(Boolean);
}

function b64url(bytes) {
  let s = "";
  for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function fromB64url(s) {
  const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

function fromHex(hex) {
  if (!/^[0-9a-f]+$/i.test(hex) || hex.length % 2) return null;
  return Uint8Array.from(hex.match(/../g), (h) => parseInt(h, 16));
}

async function hmacKey(secret) {
  return crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" },
    false, ["sign", "verify"]);
}

function concat(a, b) {
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

// HMAC-SHA256 over "<timestamp>." + body, hex: the same as roche/statuspush.py.
export async function verifyPush(secret, timestamp, body, signatureHex) {
  const sig = fromHex(signatureHex || "");
  if (!sig) return false;
  const data = concat(enc.encode(`${timestamp}.`), new Uint8Array(body));
  return crypto.subtle.verify("HMAC", await hmacKey(secret), sig, data);  // constant time
}

// -- /push: Roche sends the page ----------------------------------------------------
async function push(request, env) {
  const ts = request.headers.get("X-Roche-Timestamp") || "";
  const now = Math.floor(Date.now() / 1000);
  if (!/^\d{9,11}$/.test(ts) || Math.abs(now - Number(ts)) > PUSH_WINDOW) {
    return text("stale or missing timestamp", 401);
  }
  const length = Number(request.headers.get("Content-Length") || 0);
  if (length > MAX_PAGE) return text("too large", 413);
  const body = await request.arrayBuffer();
  if (body.byteLength > MAX_PAGE) return text("too large", 413);
  if (!env.PUSH_SECRET ||
      !(await verifyPush(env.PUSH_SECRET, ts, body, request.headers.get("X-Roche-Signature")))) {
    return text("bad signature", 401);
  }
  const prev = await env.STATUS.get("page", "json");
  if (prev && prev.at > Number(ts)) return text("older than the page kept", 409);
  await env.STATUS.put("page", JSON.stringify({
    at: Number(ts), html: new TextDecoder().decode(body) }));
  return text("ok");
}

// -- sessions -------------------------------------------------------------------------
export async function makeSession(secret, user, now = Date.now()) {
  const payload = b64url(enc.encode(JSON.stringify({
    u: user.id, n: user.name, e: Math.floor(now / 1000) + SESSION_HOURS * 3600 })));
  const sig = await crypto.subtle.sign("HMAC", await hmacKey(secret), enc.encode(payload));
  return `${payload}.${b64url(sig)}`;
}

export async function readSession(secret, value, now = Date.now()) {
  if (!value || !secret) return null;
  const [payload, sig] = value.split(".");
  if (!payload || !sig) return null;
  let ok = false;
  try {
    ok = await crypto.subtle.verify("HMAC", await hmacKey(secret), fromB64url(sig),
      enc.encode(payload));
  } catch {
    return null;
  }
  if (!ok) return null;
  const data = JSON.parse(new TextDecoder().decode(fromB64url(payload)));
  if (!data.e || data.e < Math.floor(now / 1000)) return null;
  return { id: data.u, name: data.n };
}

// -- login with Discord -------------------------------------------------------------------
function scopes(env) {
  return env.ALLOWED_GUILD_ID && list(env.ALLOWED_ROLE_IDS).length
    ? "identify guilds.members.read" : "identify";
}

async function login(url, env) {
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  const q = new URLSearchParams({
    response_type: "code", client_id: env.DISCORD_CLIENT_ID, scope: scopes(env),
    redirect_uri: `${url.origin}/callback`, state, prompt: "none" });
  return redirect(`${DISCORD}/oauth2/authorize?${q}`, [cookie("roche_state", state, 600)]);
}

async function discord(path, token, init = {}) {
  const res = await fetch(`${DISCORD}/api/v10${path}`, {
    ...init, headers: { Authorization: `Bearer ${token}`, ...(init.headers || {}) } });
  return res;
}

// Who may see the page: an allowed user id, or a member with an allowed role.
export async function allowed(env, user, token) {
  if (list(env.ALLOWED_USER_IDS).includes(user.id)) return true;
  const roles = list(env.ALLOWED_ROLE_IDS);
  if (!env.ALLOWED_GUILD_ID || !roles.length) return false;
  const res = await discord(`/users/@me/guilds/${env.ALLOWED_GUILD_ID}/member`, token);
  if (!res.ok) return false;  // not in the server (404) or the scope was refused
  const member = await res.json();
  return (member.roles || []).some((r) => roles.includes(String(r)));
}

async function callback(request, url, env, ctx) {
  const state = url.searchParams.get("state");
  const code = url.searchParams.get("code");
  const clear = cookie("roche_state", "", 0);
  if (!state || state !== readCookie(request, "roche_state")) {
    return html(loginPage("ログインをやり直してください。", true), 400, { "Set-Cookie": clear });
  }
  if (!code) {  // the person pressed Cancel on Discord's screen
    return html(loginPage("ログインが取り消されました。", true), 400, { "Set-Cookie": clear });
  }
  const tokenRes = await fetch(`${DISCORD}/api/v10/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      client_id: env.DISCORD_CLIENT_ID, client_secret: env.DISCORD_CLIENT_SECRET,
      grant_type: "authorization_code", code, redirect_uri: `${url.origin}/callback` }),
  });
  if (!tokenRes.ok) return html(loginPage("Discord でのログインに失敗しました。", true), 502, { "Set-Cookie": clear });
  const token = (await tokenRes.json()).access_token;
  const meRes = await discord("/users/@me", token);
  if (!meRes.ok) return html(loginPage("Discord でのログインに失敗しました。", true), 502, { "Set-Cookie": clear });
  const me = await meRes.json();
  const user = { id: String(me.id), name: me.global_name || me.username || String(me.id) };
  const ok = await allowed(env, user, token);
  // The access token is not kept: revoke it once the check is done.
  const revoke = fetch(`${DISCORD}/api/v10/oauth2/token/revoke`, {
    method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ token, client_id: env.DISCORD_CLIENT_ID,
                                client_secret: env.DISCORD_CLIENT_SECRET }) });
  if (ctx && ctx.waitUntil) ctx.waitUntil(revoke.catch(() => {}));
  if (!ok) {
    return html(loginPage(`${esc(user.name)} さんには、このページを見る権限がありません。`, false),
      403, { "Set-Cookie": clear });
  }
  const session = await makeSession(env.SESSION_SECRET, user);
  return redirect("/", [clear, cookie("roche_session", session, SESSION_HOURS * 3600)]);
}

function logout() {
  return redirect("/", [cookie("roche_session", "", 0)]);
}

// -- the page --------------------------------------------------------------------------
const SHELL_CSS = `body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f5f2;
color:#1f2328;font:16px/1.6 system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif}
@media (prefers-color-scheme:dark){body{background:#15161a;color:#e8e6e3}.box{background:#1f2127!important;
border-color:#30333b!important}}
.box{background:#fff;border:1px solid #e4e2dd;border-radius:14px;padding:28px 32px;max-width:420px;
text-align:center}h1{font-size:22px;margin:0 0 8px}p{margin:8px 0 20px;color:#8a8f98}
a.btn{display:inline-block;background:#5865f2;color:#fff;text-decoration:none;padding:10px 22px;
border-radius:8px;font-weight:600}`;

export function loginPage(message, again) {
  return `<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Roche の状況</title>
<style>${SHELL_CSS}</style></head><body><div class="box"><h1>Roche の状況</h1>
<p>${message}</p>${again ? '<a class="btn" href="/login">Discord でログイン</a>' : ""}</div></body></html>`;
}

export function withBar(pageHtml, user, at, now = Date.now()) {
  const minutes = Math.max(0, Math.floor((now / 1000 - at) / 60));
  const stale = minutes >= STALE_MINUTES;
  const bar = `<div style="display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;` +
    `justify-content:space-between;padding:10px 14px;margin-bottom:16px;border-radius:10px;` +
    `font-size:13px;border:1px solid ${stale ? "var(--warn,#d29922)" : "var(--line,#ddd)"};` +
    `background:var(--card,#fff)"><span>${stale
      ? `⚠️ Roche から ${minutes} 分間届いていません（VM の切り替え中か、止まっています）`
      : `${minutes} 分前の状態`}</span>` +
    `<span>${esc(user.name)} でログイン中・<a href="/logout" style="color:inherit">ログアウト</a></span></div>`;
  return pageHtml.includes("<main>") ? pageHtml.replace("<main>", `<main>${bar}`) : bar + pageHtml;
}

async function page(request, env) {
  const user = await readSession(env.SESSION_SECRET, readCookie(request, "roche_session"));
  if (!user) return html(loginPage("見るには Discord でログインしてください。", true));
  const kept = await env.STATUS.get("page", "json");
  if (!kept) return html(loginPage("Roche からまだ届いていません。少し待ってから開き直してください。", false));
  return html(withBar(kept.html, user, kept.at));
}
