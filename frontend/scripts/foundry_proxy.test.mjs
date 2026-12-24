/**
 * The Founder Console proxy (/api/foundry/*), proven with no network, no Next and no Clerk:
 *     node --test scripts/foundry_proxy.test.mjs
 * (Node 22.18+ runs the TypeScript file directly.)
 *
 * The backend is a fake `fetch` that records what it was sent; the Clerk check is an injected function. What is pinned here:
 * each route calls the right backend path with the right key header, returns the backend's JSON as-is, refuses outsiders BEFORE
 * touching the backend (401/403), answers 500 when a key is missing, 502 when the backend is down, and never leaks a key.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import {
  EXECUTIVES,
  proxyAgents,
  proxyAudit,
  proxyBoardroomPending,
  proxyExecutive,
  proxyPulse,
} from "../src/lib/foundry-proxy.ts";

const KEYS = {
  INTERNAL_FOUNDER_KEY: "f".repeat(64),
  INTERNAL_CEO_KEY: "c".repeat(64),
  INTERNAL_CAO_KEY: "a".repeat(64),
  INTERNAL_COO_KEY: "b".repeat(64),
  INTERNAL_CTO_KEY: "d".repeat(64),
  INTERNAL_CMO_KEY: "e".repeat(64),
  INTERNAL_COS_KEY: "5".repeat(64),
  INTERNAL_CSO_KEY: "7".repeat(64),
  INTERNAL_DR_AQUA_KEY: "9".repeat(64),
};
const ENV = { ...KEYS, BACKEND_URL: "https://backend.test/" };
const FOUNDER = async () => ({ ok: true, userId: "user_founder" });
const refuse = (status) => async () => ({ ok: false, status });

/** A fake backend: records every call and answers with `body` (JSON, or raw text when a string) or throws `failure`. */
function fakeBackend({ status = 200, body = {}, failure, headers } = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url: String(url), init });
    if (failure) throw failure;
    return typeof body === "string" ? new Response(body, { status, headers }) : Response.json(body, { status, headers });
  };
  return { calls, fetchImpl };
}

const deps = (backend, overrides = {}) => ({ authorize: FOUNDER, env: ENV, fetchImpl: backend.fetchImpl, ...overrides });
const post = (body) => new Request("http://localhost/api/foundry/executive/cao", { method: "POST", body: typeof body === "string" ? body : JSON.stringify(body) });
const header = (call, name) => call.init.headers[name];

const ROSTER = { agents: [{ name: "CAO", role: "Chief Aquaculture Officer", status: "idle", current_query: null, last_activity: null, live: true }] };

// ----------------------------------------------------------------------------------------------------------------------- the four GET routes
test("agents: GET /api/agents/status with the founder key; the backend's JSON comes back as-is", async () => {
  const backend = fakeBackend({ body: ROSTER });
  const response = await proxyAgents(deps(backend));
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), ROSTER);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(backend.calls.length, 1);
  assert.equal(backend.calls[0].url, "https://backend.test/api/agents/status");
  assert.equal(backend.calls[0].init.method, "GET");
  assert.equal(backend.calls[0].init.cache, "no-store");
  assert.equal(header(backend.calls[0], "X-Internal-Founder-Key"), KEYS.INTERNAL_FOUNDER_KEY);
});

test("pulse: GET /api/system/pulse with the founder key", async () => {
  const pulse = { active_queries: 2, token_usage_today: 1200, token_usage_month: 9000 };
  const backend = fakeBackend({ body: pulse });
  const response = await proxyPulse(deps(backend));
  assert.deepEqual(await response.json(), pulse);
  assert.equal(backend.calls[0].url, "https://backend.test/api/system/pulse");
  assert.equal(header(backend.calls[0], "X-Internal-Founder-Key"), KEYS.INTERNAL_FOUNDER_KEY);
});

test("audit: GET /api/audit/recent?limit=20 by default, and the limit is clamped to 1-100", async () => {
  for (const [query, expected] of [["", 20], ["?limit=5", 5], ["?limit=0", 1], ["?limit=-3", 1], ["?limit=500", 100], ["?limit=abc", 20], ["?limit=7&x=1", 7]]) {
    const backend = fakeBackend({ body: { events: [] } });
    await proxyAudit(deps(backend), new Request(`http://localhost/api/foundry/audit${query}`));
    assert.equal(backend.calls[0].url, `https://backend.test/api/audit/recent?limit=${expected}`, query);
    assert.equal(header(backend.calls[0], "X-Internal-Founder-Key"), KEYS.INTERNAL_FOUNDER_KEY);
  }
});

test("boardroom/pending: GET /api/boardroom/pending with the CEO key, NOT the founder key", async () => {
  const jobs = { jobs: [{ job_id: "j1", status: "pending_approval" }] };
  const backend = fakeBackend({ body: jobs });
  const response = await proxyBoardroomPending(deps(backend));
  assert.deepEqual(await response.json(), jobs);
  assert.equal(backend.calls[0].url, "https://backend.test/api/boardroom/pending");
  assert.equal(header(backend.calls[0], "X-Internal-CEO-Key"), KEYS.INTERNAL_CEO_KEY);
  assert.equal(header(backend.calls[0], "X-Internal-Founder-Key"), undefined);
});

test("a trailing slash or a missing BACKEND_URL both reach the right address (default: the Render backend)", async () => {
  const withSlash = fakeBackend({ body: ROSTER });
  await proxyAgents(deps(withSlash, { env: { ...KEYS, BACKEND_URL: "https://x.test///" } }));
  assert.equal(withSlash.calls[0].url, "https://x.test/api/agents/status");
  const unset = fakeBackend({ body: ROSTER });
  await proxyAgents(deps(unset, { env: { ...KEYS } }));
  assert.equal(unset.calls[0].url, "https://caip-backend-wr3i.onrender.com/api/agents/status");
});

test("the backend's own non-200 answers pass through as-is (429 keeps Retry-After; a backend 503 stays 503)", async () => {
  const limited = fakeBackend({ status: 429, body: { detail: "Rate limit exceeded" }, headers: { "retry-after": "12" } });
  const r429 = await proxyPulse(deps(limited));
  assert.equal(r429.status, 429);
  assert.equal(r429.headers.get("retry-after"), "12");
  assert.deepEqual(await r429.json(), { detail: "Rate limit exceeded" });
  const down = fakeBackend({ status: 503, body: { detail: "Agent status is unavailable" } });
  const r503 = await proxyAgents(deps(down));
  assert.equal(r503.status, 503);
  assert.deepEqual(await r503.json(), { detail: "Agent status is unavailable" });
});

// ----------------------------------------------------------------------------------------------------------------------- the executive chat route
test("executive: POST /api/{agent} with that executive's own key, the founder's id, and the backend's answer as-is", async () => {
  const answer = { response: "Three risks stand out.", reply: "Three risks stand out.", audit_id: 7 };
  for (const [agent, path, name, env] of [
    ["cao", "/api/cao", "X-Internal-CAO-Key", "INTERNAL_CAO_KEY"],
    ["coo", "/api/coo", "X-Internal-COO-Key", "INTERNAL_COO_KEY"],
    ["cto", "/api/cto", "X-Internal-CTO-Key", "INTERNAL_CTO_KEY"],
    ["cmo", "/api/cmo", "X-Internal-CMO-Key", "INTERNAL_CMO_KEY"],
    ["dr_aqua", "/api/dr_aqua", "X-Internal-Dr-Aqua-Key", "INTERNAL_DR_AQUA_KEY"],
  ]) {
    const backend = fakeBackend({ body: answer });
    const response = await proxyExecutive(deps(backend), post({ message: "  hello  ", history: [{ role: "user", content: "hi" }], reset_epoch: 2 }), agent);
    assert.equal(response.status, 200, agent);
    assert.deepEqual(await response.json(), answer, agent);
    const call = backend.calls[0];
    assert.equal(call.url, `https://backend.test${path}`, agent);
    assert.equal(call.init.method, "POST", agent);
    assert.equal(header(call, name), KEYS[env], agent);
    assert.equal(header(call, "X-User-Id"), "user_founder", agent);
    // The CAO and COO carry the server-set tier "internal" (B-084); the others carry none.
    const tier = agent === "cao" || agent === "coo" ? { user_tier: "internal" } : {};
    assert.deepEqual(JSON.parse(call.init.body), { message: "hello", history: [{ role: "user", content: "hi" }], reset_epoch: 2, ...tier }, agent);
    for (const other of Object.values(EXECUTIVES)) if (other.key.header !== name) assert.equal(header(call, other.key.header), undefined, `${agent} must not send ${other.key.header}`);
  }
});

test("executive: the Chief of Staff (cos) goes to POST /api/cos with its own key, and the message travels as the backend's `query` field", async () => {
  const answer = { response: "Hold the hire.", reply: "Hold the hire.", chat_reply: "Hold the hire.", executionMeta: { model_tier: "sonnet" } };
  const backend = fakeBackend({ body: answer });
  const response = await proxyExecutive(deps(backend), post({ message: "  What should I focus on?  ", history: [{ role: "user", content: "hi" }] }), "cos");
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), answer);
  const call = backend.calls[0];
  assert.equal(call.url, "https://backend.test/api/cos");
  assert.equal(call.init.method, "POST");
  assert.equal(header(call, "X-Internal-Cos-Key"), KEYS.INTERNAL_COS_KEY);
  assert.equal(header(call, "X-User-Id"), "user_founder");
  assert.deepEqual(JSON.parse(call.init.body), { query: "What should I focus on?", history: [{ role: "user", content: "hi" }] });
  for (const other of Object.values(EXECUTIVES)) if (other.key.header !== "X-Internal-Cos-Key") assert.equal(header(call, other.key.header), undefined, `cos must not send ${other.key.header}`);
  // A missing or placeholder key is the usual clear 500, and the backend is not called.
  for (const value of [undefined, "", "your-64-char-hex-key-here"]) {
    const unset = fakeBackend();
    const refused = await proxyExecutive(deps(unset, { env: { ...ENV, INTERNAL_COS_KEY: value } }), post({ message: "hi" }), "cos");
    assert.equal(refused.status, 500, String(value));
    assert.equal((await refused.json()).error, "KEY_NOT_CONFIGURED");
    assert.equal(unset.calls.length, 0);
  }
  // The other executives still send `message`, not `query` (the CAO also carries the server-set user_tier, B-084).
  const cao = fakeBackend({ body: answer });
  await proxyExecutive(deps(cao), post({ message: "hello" }), "cao");
  assert.deepEqual(Object.keys(JSON.parse(cao.calls[0].init.body)), ["message", "history", "user_tier"]);
  const cto = fakeBackend({ body: answer });
  await proxyExecutive(deps(cto), post({ message: "hello" }), "cto");
  assert.deepEqual(Object.keys(JSON.parse(cto.calls[0].init.body)), ["message", "history"]);
});

test("executive: the CSO (cso) goes to POST /api/cso with its own key and header, the message as `query`, and a server-set user_tier the browser cannot change", async () => {
  const answer = { response: "Evidence summary.", reply: "Evidence summary.", constitutional_score: 90, user_tier: "internal" };
  const backend = fakeBackend({ body: answer });
  // The browser tries to choose its own tier and to smuggle extra fields: only message, history and reset_epoch are read.
  const response = await proxyExecutive(deps(backend), post({ message: "  TiLV vaccine options?  ", history: [{ role: "user", content: "hi" }], user_tier: "free", query: "injected", context: { x: 1 } }), "cso");
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), answer);
  const call = backend.calls[0];
  assert.equal(call.url, "https://backend.test/api/cso");
  assert.equal(call.init.method, "POST");
  assert.equal(header(call, "X-Internal-CSO-Key"), KEYS.INTERNAL_CSO_KEY);
  assert.equal(header(call, "X-User-Id"), "user_founder");
  assert.deepEqual(JSON.parse(call.init.body), { query: "TiLV vaccine options?", history: [{ role: "user", content: "hi" }], user_tier: "internal" });
  for (const other of Object.values(EXECUTIVES)) if (other.key.header !== "X-Internal-CSO-Key") assert.equal(header(call, other.key.header), undefined, `cso must not send ${other.key.header}`);
  // The backend allows 4000 characters of query for the CSO: the proxy refuses a longer one itself, with no backend call.
  const long = fakeBackend();
  assert.equal((await proxyExecutive(deps(long), post({ message: "x".repeat(4001) }), "cso")).status, 400);
  assert.equal(long.calls.length, 0);
  assert.equal((await proxyExecutive(deps(fakeBackend({ body: answer })), post({ message: "x".repeat(4000) }), "cso")).status, 200);
  // A missing, blank or placeholder key is the clear 500, and the backend is not called.
  for (const value of [undefined, "", "your-64-char-hex-key-here"]) {
    const unset = fakeBackend();
    const refused = await proxyExecutive(deps(unset, { env: { ...ENV, INTERNAL_CSO_KEY: value } }), post({ message: "hi" }), "cso");
    assert.equal(refused.status, 500, String(value));
    assert.equal((await refused.json()).error, "KEY_NOT_CONFIGURED");
    assert.equal(unset.calls.length, 0);
  }
  // The CTO, CMO, Dr. Aqua and the Chief of Staff get no user_tier and are unchanged.
  for (const agent of ["cto", "cmo", "cos", "dr_aqua"]) {
    const other = fakeBackend({ body: answer });
    await proxyExecutive(deps(other), post({ message: "hello", user_tier: "free" }), agent);
    assert.equal("user_tier" in JSON.parse(other.calls[0].init.body), false, agent);
  }
  // The CAO and COO get the tier the SERVER names, whatever the browser sent: it can neither raise nor lower it (B-084).
  for (const agent of ["cao", "coo"]) {
    const other = fakeBackend({ body: answer });
    await proxyExecutive(deps(other), post({ message: "hello", user_tier: "free" }), agent);
    assert.equal(JSON.parse(other.calls[0].init.body).user_tier, "internal", agent);
  }
  // A backend 403 (a tier refusal) and a refused key pass through as the proxy always handles them.
  const refusedTier = await proxyExecutive(deps(fakeBackend({ status: 403, body: { detail: "tier" } })), post({ message: "hi" }), "cso");
  assert.equal(refusedTier.status, 403);
  const refusedKey = await proxyExecutive(deps(fakeBackend({ status: 401, body: { detail: "bad" } })), post({ message: "hi" }), "cso");
  assert.equal(refusedKey.status, 502);
  assert.equal((await refusedKey.json()).error, "BACKEND_KEY_REJECTED");
});

test("executive: an unknown agent is 404 and never reaches the backend; a path trick cannot pick another endpoint", async () => {
  for (const agent of ["ceo", "admin", "csoo", "CSO", "cso ", "cos ", "COS", "../api/cos", "../api/cso", "../admin/agents/cao/kill", "constructor", "__proto__", "toString", ""]) {
    const backend = fakeBackend();
    const response = await proxyExecutive(deps(backend), post({ message: "hi" }), agent);
    assert.equal(response.status, 404, JSON.stringify(agent));
    assert.equal(backend.calls.length, 0, JSON.stringify(agent));
  }
});

test("executive: a bad body is 400 and never reaches the backend; the history is capped at 20 turns", async () => {
  const bad = ["not json", "[]", {}, { message: "   " }, { message: 5 }, { message: "x".repeat(8001) }, { message: "hi", history: "x" },
    { message: "hi", history: [{ role: "system", content: "x" }] }, { message: "hi", history: [{ role: "user" }] }, { message: "hi", reset_epoch: -1 }, { message: "hi", reset_epoch: 1.5 }];
  for (const body of bad) {
    const backend = fakeBackend();
    const response = await proxyExecutive(deps(backend), post(body), "cao");
    assert.equal(response.status, 400, JSON.stringify(body)?.slice(0, 40));
    assert.equal(backend.calls.length, 0);
  }
  const long = Array.from({ length: 30 }, (_, i) => ({ role: i % 2 ? "assistant" : "user", content: `t${i}` }));
  const backend = fakeBackend({ body: { response: "ok", reply: "ok" } });
  await proxyExecutive(deps(backend), post({ message: "hi", history: long }), "cao");
  const sent = JSON.parse(backend.calls[0].init.body);
  assert.equal(sent.history.length, 20);
  assert.equal(sent.history[0].content, "t10");
  const dr = fakeBackend();
  assert.equal((await proxyExecutive(deps(dr), post({ message: "x".repeat(4001) }), "dr_aqua")).status, 400, "Dr. Aqua's limit is 4000");
});


// ----------------------------------------------------------------------------------------------------------------------- the Clerk guard
test("auth: a signed-out caller gets 401 and a non-founder 403, on every route, and the backend is never called", async () => {
  for (const [status, name] of [[401, "UNAUTHENTICATED"], [403, "FORBIDDEN"], [503, "UNAVAILABLE"]]) {
    const backend = fakeBackend();
    const d = deps(backend, { authorize: refuse(status) });
    const responses = [
      await proxyAgents(d), await proxyPulse(d), await proxyAudit(d, new Request("http://localhost/api/foundry/audit")),
      await proxyBoardroomPending(d), await proxyExecutive(d, post({ message: "hi" }), "cao"),
      await proxyExecutive(d, post({ message: "hi" }), "no-such-agent"), // an outsider cannot even learn which agents exist
    ];
    for (const response of responses) {
      assert.equal(response.status, status);
      assert.equal((await response.json()).error, name);
    }
    assert.equal(backend.calls.length, 0);
  }
});

test("auth: a guard that throws fails closed (503), never open", async () => {
  const backend = fakeBackend();
  const response = await proxyAgents(deps(backend, { authorize: async () => { throw new Error("clerk down"); } }));
  assert.equal(response.status, 503);
  assert.equal(backend.calls.length, 0);
});

// ----------------------------------------------------------------------------------------------------------------------- failure handling
test("a missing, blank or placeholder key is 500 and the backend is not called", async () => {
  const cases = [
    [proxyAgents, "INTERNAL_FOUNDER_KEY", undefined], [proxyPulse, "INTERNAL_FOUNDER_KEY", ""],
    [proxyBoardroomPending, "INTERNAL_CEO_KEY", "your-ceo-key-here"], [proxyAgents, "INTERNAL_FOUNDER_KEY", "your-64-char-hex-key-here"],
  ];
  for (const [route, name, value] of cases) {
    const backend = fakeBackend();
    const response = await route(deps(backend, { env: { ...ENV, [name]: value } }));
    assert.equal(response.status, 500, `${name}=${value}`);
    assert.equal((await response.json()).error, "KEY_NOT_CONFIGURED");
    assert.equal(backend.calls.length, 0);
  }
  const backend = fakeBackend();
  const response = await proxyExecutive(deps(backend, { env: { ...ENV, INTERNAL_CTO_KEY: "your-key-here" } }), post({ message: "hi" }), "cto");
  assert.equal(response.status, 500);
  assert.equal(backend.calls.length, 0);
});

test("an unreachable or slow backend is 502, a non-JSON answer is 502, and a refused key is 502 (never a 401 to the browser)", async () => {
  const unreachable = await proxyAgents(deps(fakeBackend({ failure: new TypeError("fetch failed") })));
  assert.equal(unreachable.status, 502);
  assert.equal((await unreachable.json()).error, "BACKEND_UNREACHABLE");
  const slow = await proxyPulse(deps(fakeBackend({ failure: Object.assign(new Error("timeout"), { name: "TimeoutError" }) })));
  assert.equal(slow.status, 502);
  assert.equal((await slow.json()).error, "BACKEND_TIMEOUT");
  const html = await proxyAgents(deps(fakeBackend({ body: "<html>Bad gateway</html>", status: 200 })));
  assert.equal(html.status, 502);
  assert.equal((await html.json()).error, "BAD_RESPONSE");
  const refused = await proxyAgents(deps(fakeBackend({ status: 401, body: { detail: "Invalid or missing key" } })));
  assert.equal(refused.status, 502);
  assert.equal((await refused.json()).error, "BACKEND_KEY_REJECTED");
});

// ----------------------------------------------------------------------------------------------------------------------- keys stay on the server
test("no response and no error text ever contains a key value", async () => {
  const outcomes = [
    await proxyAgents(deps(fakeBackend({ body: ROSTER }))),
    await proxyAgents(deps(fakeBackend({ failure: new Error(`boom ${KEYS.INTERNAL_FOUNDER_KEY}`) }))),
    await proxyAgents(deps(fakeBackend({ status: 401, body: { detail: "bad key" } }))),
    await proxyAgents(deps(fakeBackend(), { authorize: refuse(403) })),
    await proxyExecutive(deps(fakeBackend({ body: { response: "ok", reply: "ok" } })), post({ message: "hi" }), "cao"),
  ];
  for (const response of outcomes) {
    const text = JSON.stringify([...response.headers.entries()]) + (await response.text());
    for (const secret of Object.values(KEYS)) assert.ok(!text.includes(secret), "a key value leaked into a response");
  }
});

function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) walk(path, out);
    else out.push(path);
  }
  return out;
}

test("source check: client-side files never name a key; every /api/foundry route uses the founder guard and delegates to the proxy", () => {
  const src = fileURLToPath(new URL("../src/", import.meta.url));
  const clientFiles = [join(src, "lib", "system-control-api.ts"), join(src, "lib", "system-control-data.ts"), ...walk(join(src, "components", "system-control"))];
  for (const file of clientFiles.filter((f) => /\.(ts|tsx)$/.test(f))) {
    const code = readFileSync(file, "utf8");
    assert.ok(!/INTERNAL_[A-Z_]*KEY/.test(code), `${file} must not name a key variable`);
    assert.ok(!/process\.env/.test(code), `${file} must not read process.env`);
    assert.ok(!/X-Internal-/i.test(code), `${file} must not name a key header`);
  }
  for (const file of walk(src).filter((f) => /\.(ts|tsx)$/.test(f))) {
    assert.ok(!/NEXT_PUBLIC_INTERNAL/.test(readFileSync(file, "utf8")), `${file} exposes a backend key as NEXT_PUBLIC_`);
  }
  const routes = walk(join(src, "app", "api", "foundry")).filter((f) => f.endsWith("route.ts"));
  assert.equal(routes.length, 5);
  for (const file of routes) {
    const code = readFileSync(file, "utf8");
    assert.ok(code.includes("authorizeFounder"), `${file} must use the founder guard`);
    assert.ok(!/process\.env/.test(code) && !/fetch\(/.test(code), `${file} must delegate to lib/foundry-proxy`);
  }
});

