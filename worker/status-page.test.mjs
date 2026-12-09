// node --test worker/  (Node 20 or later; no packages, no network)
import assert from "node:assert/strict";
import { test } from "node:test";
import worker, { allowed, esc, makeSession, readSession, verifyPush, withBar } from "./status-page.js";

const PUSH_SECRET = "x".repeat(40);
const enc = new TextEncoder();

// Computed by roche/statuspush.py: sign("x"*40, "1765000000", "<p>こんにちは</p>")
const PY_SIGNATURE = "6ee7d2de9b7c78445ec66021c669de05c4d99be3e4be9e00d19c4eac0f134601";

function kv() {
  const m = new Map();
  return {
    m,
    async get(k, type) { const v = m.get(k); return v == null ? null : type === "json" ? JSON.parse(v) : v; },
    async put(k, v) { m.set(k, v); },
  };
}

function env(extra = {}) {
  return { STATUS: kv(), PUSH_SECRET, SESSION_SECRET: "s".repeat(40), DISCORD_CLIENT_ID: "123",
           DISCORD_CLIENT_SECRET: "cs", ALLOWED_USER_IDS: "1", ALLOWED_GUILD_ID: "", ALLOWED_ROLE_IDS: "",
           ...extra };
}

async function signed(body, ts) {
  const { createHmac } = await import("node:crypto");
  return createHmac("sha256", PUSH_SECRET).update(`${ts}.`).update(body).digest("hex");
}

async function pushReq(body, { ts = Math.floor(Date.now() / 1000), sig } = {}) {
  return new Request("https://w.example/push", {
    method: "POST", body,
    headers: { "X-Roche-Timestamp": String(ts), "X-Roche-Signature": sig ?? await signed(body, ts) } });
}

test("a signature from Roche (Python) is accepted", async () => {
  assert.equal(await verifyPush(PUSH_SECRET, "1765000000", enc.encode("<p>こんにちは</p>"), PY_SIGNATURE), true);
  assert.equal(await verifyPush(PUSH_SECRET, "1765000001", enc.encode("<p>こんにちは</p>"), PY_SIGNATURE), false);
  assert.equal(await verifyPush(PUSH_SECRET, "1765000000", enc.encode("<p>x</p>"), PY_SIGNATURE), false);
  assert.equal(await verifyPush(PUSH_SECRET, "1765000000", enc.encode("x"), "zz"), false);
});

test("push keeps a signed page and refuses the rest", async () => {
  const e = env();
  let res = await worker.fetch(await pushReq("<main>hi</main>"), e);
  assert.equal(res.status, 200);
  assert.equal(JSON.parse(e.STATUS.m.get("page")).html, "<main>hi</main>");

  res = await worker.fetch(await pushReq("<main>evil</main>", { sig: "00".repeat(32) }), e);
  assert.equal(res.status, 401);
  const old = Math.floor(Date.now() / 1000) - 3600;
  res = await worker.fetch(await pushReq("<main>replayed</main>", { ts: old }), e);
  assert.equal(res.status, 401);
  res = await worker.fetch(new Request("https://w.example/push", { method: "POST", body: "x" }), e);
  assert.equal(res.status, 401);
  assert.equal(JSON.parse(e.STATUS.m.get("page")).html, "<main>hi</main>");

  res = await worker.fetch(await pushReq("<main>older</main>", { ts: Math.floor(Date.now() / 1000) - 120 }), e);
  assert.equal(res.status, 409);
});

test("no push secret, no pushes", async () => {
  const e = env({ PUSH_SECRET: "" });
  const res = await worker.fetch(await pushReq("<main>hi</main>"), e);
  assert.equal(res.status, 401);
});

test("the page needs a login", async () => {
  const e = env();
  await worker.fetch(await pushReq("<main>secret page</main>"), e);
  let res = await worker.fetch(new Request("https://w.example/"), e);
  assert.equal(res.status, 200);
  let body = await res.text();
  assert.ok(!body.includes("secret page"));
  assert.ok(body.includes('href="/login"'));
  assert.ok(res.headers.get("Content-Security-Policy").includes("default-src 'none'"));

  const forged = (await makeSession("wrong".repeat(10), { id: "1", name: "a" }));
  res = await worker.fetch(new Request("https://w.example/", { headers: { Cookie: `roche_session=${forged}` } }), e);
  assert.ok(!(await res.text()).includes("secret page"));

  const good = await makeSession(e.SESSION_SECRET, { id: "1", name: "<b>持ち主</b>" });
  res = await worker.fetch(new Request("https://w.example/", { headers: { Cookie: `roche_session=${good}` } }), e);
  body = await res.text();
  assert.ok(body.includes("secret page"));
  assert.ok(body.includes("&lt;b&gt;持ち主&lt;/b&gt;"));
  assert.equal(res.headers.get("Cache-Control"), "no-store");
});

test("sessions expire and cannot be altered", async () => {
  const s = await makeSession("k".repeat(40), { id: "9", name: "n" }, 0);
  assert.deepEqual(await readSession("k".repeat(40), s, 1000), { id: "9", name: "n" });
  assert.equal(await readSession("k".repeat(40), s, 7 * 3600 * 1000), null);
  const [p, sig] = s.split(".");
  const tampered = Buffer.from(JSON.stringify({ u: "1", n: "x", e: 9e9 })).toString("base64url");
  assert.equal(await readSession("k".repeat(40), `${tampered}.${sig}`, 1000), null);
  assert.equal(await readSession("k".repeat(40), `${p}`, 1000), null);
  assert.equal(await readSession("k".repeat(40), "garbage.!!", 1000), null);
});

test("login sends people to Discord with a state cookie", async () => {
  let res = await worker.fetch(new Request("https://w.example/login"), env());
  assert.equal(res.status, 302);
  const to = new URL(res.headers.get("Location"));
  assert.equal(to.origin + to.pathname, "https://discord.com/oauth2/authorize");
  assert.equal(to.searchParams.get("scope"), "identify");
  assert.equal(to.searchParams.get("redirect_uri"), "https://w.example/callback");
  assert.ok(res.headers.get("Set-Cookie").includes(`roche_state=${to.searchParams.get("state")}`));

  res = await worker.fetch(new Request("https://w.example/login"),
    env({ ALLOWED_GUILD_ID: "55", ALLOWED_ROLE_IDS: "7" }));
  assert.equal(new URL(res.headers.get("Location")).searchParams.get("scope"), "identify guilds.members.read");
});

function fakeDiscord(member) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push(String(url));
    const u = String(url);
    const json = (o, status = 200) => new Response(JSON.stringify(o), { status });
    if (u.endsWith("/oauth2/token")) return json({ access_token: "at" });
    if (u.endsWith("/oauth2/token/revoke")) return json({});
    if (u.endsWith("/users/@me")) return json({ id: "42", username: "someone", global_name: "誰か" });
    if (u.includes("/users/@me/guilds/55/member")) return member ? json(member) : json({}, 404);
    return json({}, 404);
  };
  return calls;
}

async function callback(e, member) {
  const calls = fakeDiscord(member);
  const waits = [];
  const res = await worker.fetch(new Request("https://w.example/callback?code=c&state=st",
    { headers: { Cookie: "roche_state=st" } }), e, { waitUntil: (p) => waits.push(p) });
  await Promise.all(waits);
  return { res, calls };
}

test("members with an allowed role may look; others may not", async () => {
  const e = env({ ALLOWED_GUILD_ID: "55", ALLOWED_ROLE_IDS: "7,8" });
  let { res, calls } = await callback(e, { roles: ["3", "8"] });
  assert.equal(res.status, 302);
  assert.ok(res.headers.getSetCookie().some((c) => c.startsWith("roche_session=") && c.includes("HttpOnly")));
  assert.ok(calls.some((u) => u.endsWith("/oauth2/token/revoke")));

  ({ res } = await callback(e, { roles: ["3"] }));
  assert.equal(res.status, 403);
  assert.ok((await res.text()).includes("誰か さんには"));
  ({ res } = await callback(e, null));
  assert.equal(res.status, 403);
  ({ res } = await callback(env(), { roles: ["7"] }));   // no roles configured
  assert.equal(res.status, 403);
});

test("a listed user id may look without any server", async () => {
  assert.equal(await allowed(env({ ALLOWED_USER_IDS: "5, 42" }), { id: "42" }, "t"), true);
});

test("the callback refuses a state it did not give out", async () => {
  fakeDiscord(null);
  const res = await worker.fetch(new Request("https://w.example/callback?code=c&state=st",
    { headers: { Cookie: "roche_state=other" } }), env());
  assert.equal(res.status, 400);
});

test("the bar says when Roche has gone quiet", () => {
  const now = 1_000_000_000_000;
  assert.ok(withBar("<main>x</main>", { name: "a" }, now / 1000 - 120, now).includes("2 分前の状態"));
  assert.ok(withBar("<main>x</main>", { name: "a" }, now / 1000 - 3600, now).includes("60 分間届いていません"));
  assert.equal(esc(`<a href="x">'`), "&lt;a href=&quot;x&quot;&gt;&#39;");
});
