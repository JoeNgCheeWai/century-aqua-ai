/**
 * The System Control chat and status-dot logic (lib/system-control-chat.ts), proven with no network, no React and no Next:
 *     node --test scripts/system_control_chat.test.mjs
 * (Node 22.18+ runs the TypeScript file directly.)
 *
 * The send function is a fake that records what it was given. Pinned here: Send calls the API with the lower-case agent id and the
 * trimmed message, the answer's chat_reply is what gets appended, a failure keeps the draft (the caller only clears on {ok:true}),
 * and a planned executive can never be messaged: the API is not even called.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { PLANNING_NOTE, canMessage, composerNote, connectionNote, emptyThreads, replyText, sendTurn, statusDot, toHistory } from "../src/lib/system-control-chat.ts";

const CAO = { id: "cao", live: true };
const CSO = { id: "cso", live: false };
const COS = { id: "cos", live: false };

function fakeSend(result) {
  const calls = [];
  const send = async (agent, message, options) => {
    calls.push({ agent, message, options });
    if (result instanceof Error) throw result;
    return result;
  };
  return { send, calls };
}

test("Send calls the API with the lower-case agent id and the trimmed message, then returns both messages to append", async () => {
  const api = fakeSend({ response: "Full answer.", reply: "Full answer.", chat_reply: "Short answer." });
  const outcome = await sendTurn(api.send, CAO, "  Compare RAS vs flow-through  ", []);
  assert.equal(api.calls.length, 1);
  assert.equal(api.calls[0].agent, "cao");
  assert.equal(api.calls[0].message, "Compare RAS vs flow-through");
  assert.deepEqual(outcome, { ok: true, user: { who: "you", text: "Compare RAS vs flow-through" }, reply: { who: "exec", text: "Short answer." } });
});

test("the history sent is the thread so far (you -> user, exec -> assistant), capped at 20 turns", async () => {
  const thread = Array.from({ length: 26 }, (_, i) => ({ who: i % 2 === 0 ? "you" : "exec", text: `t${i}` }));
  const api = fakeSend({ response: "ok", reply: "ok" });
  await sendTurn(api.send, CAO, "next", thread);
  const history = api.calls[0].options.history;
  assert.equal(history.length, 20);
  assert.deepEqual(history[0], { role: "user", content: "t6" });
  assert.deepEqual(history[1], { role: "assistant", content: "t7" });
  assert.deepEqual(toHistory([]), []);
});

test("the shown reply is chat_reply, else reply, else response, else a plain notice (never blank)", () => {
  assert.equal(replyText({ response: "R", reply: "Y", chat_reply: "C" }), "C");
  assert.equal(replyText({ response: "R", reply: "Y", chat_reply: null }), "Y");
  assert.equal(replyText({ response: "R", reply: "  ", chat_reply: "" }), "R");
  assert.match(replyText({ response: "", reply: "" }), /empty answer/);
});

test("a failed send is {ok:false} with a readable message, so the caller keeps the draft; it never throws", async () => {
  const outcome = await sendTurn(fakeSend(new Error("The backend could not be reached.")).send, CAO, "hello", []);
  assert.equal(outcome.ok, false);
  assert.match(outcome.error, /^Failed to send\./);
  assert.match(outcome.error, /backend could not be reached/);
  const plain = await sendTurn(fakeSend(new Error("")).send, CAO, "hello", []);
  assert.equal(plain.ok, false);
  assert.equal(plain.error, "Failed to send. Please try again.");
});

test("a planned executive cannot be messaged: any agent the backend says is not live, whichever it is (the CSO and the Chief of Staff included)", async () => {
  for (const agent of [CSO, COS, { id: "cso", live: false }, { id: "cos", live: false }, { id: "cao", live: false }, { id: "cmo", live: false }]) {
    const api = fakeSend({ response: "x", reply: "x" });
    const outcome = await sendTurn(api.send, agent, "hello", []);
    assert.equal(outcome.ok, false, agent.id);
    assert.equal(outcome.error, PLANNING_NOTE);
    assert.equal(api.calls.length, 0, `${agent.id} must not reach the API`);
    assert.equal(canMessage(agent), false);
  }
  // Live is what unlocks the composer, and only for an executive the proxy knows: every console agent now qualifies, an unknown id never does.
  for (const id of ["cos", "cao", "coo", "cto", "cmo", "cso"]) assert.equal(canMessage({ id, live: true }), true, id);
  for (const id of ["ceo", "dr_aqua", "csoo", ""]) assert.equal(canMessage({ id, live: true }), false, id);
});

test("the live CSO can be messaged: Send calls the API with the id cso, and its reply is shown", async () => {
  const api = fakeSend({ response: "Full.", reply: "Full.", chat_reply: null, user_tier: "internal" });
  const outcome = await sendTurn(api.send, { id: "cso", live: true }, "  TiLV vaccine options?  ", [{ who: "you", text: "hi" }, { who: "exec", text: "hello" }]);
  assert.equal(api.calls.length, 1);
  assert.equal(api.calls[0].agent, "cso");
  assert.equal(api.calls[0].message, "TiLV vaccine options?");
  assert.deepEqual(api.calls[0].options.history, [{ role: "user", content: "hi" }, { role: "assistant", content: "hello" }]);
  assert.deepEqual(outcome, { ok: true, user: { who: "you", text: "TiLV vaccine options?" }, reply: { who: "exec", text: "Full." } }); // the CSO has no chat_reply: the full reply is shown
  assert.equal(composerNote({ id: "cso", live: true }, "ready"), null);
  assert.equal(composerNote({ id: "cso", live: false }, "ready"), PLANNING_NOTE);
});

test("the live Chief of Staff can be messaged: Send calls the API with the id cos, and its reply is shown", async () => {
  const api = fakeSend({ response: "Full.", reply: "Full.", chat_reply: "Hold the hire.", executionMeta: { model_tier: "haiku" } });
  const outcome = await sendTurn(api.send, { id: "cos", live: true }, "What should I focus on?", []);
  assert.equal(api.calls.length, 1);
  assert.equal(api.calls[0].agent, "cos");
  assert.deepEqual(outcome, { ok: true, user: { who: "you", text: "What should I focus on?" }, reply: { who: "exec", text: "Hold the hire." } });
  assert.equal(composerNote({ id: "cos", live: true }, "ready"), null);
});

test("an empty or blank message is refused without calling the API", async () => {
  const api = fakeSend({ response: "x", reply: "x" });
  for (const text of ["", "   ", "\n\t"]) assert.equal((await sendTurn(api.send, CAO, text, [])).ok, false);
  assert.equal(api.calls.length, 0);
});

test("the composer note: the planning tooltip for a planned agent; 'Connecting' / retry text while the roster is unknown; null when it can send", () => {
  assert.equal(composerNote(CAO, "ready"), null);
  assert.equal(composerNote(CSO, "ready"), "This executive is currently in planning phase.");
  assert.equal(composerNote(COS, "ready"), PLANNING_NOTE);
  assert.equal(composerNote(CAO, "loading"), "Connecting…");
  assert.match(composerNote(CAO, "error"), /Retrying/);
});

test("connection notes: nothing when fine, 'Connecting…' on first load, 'Connection lost. Retrying…' on error (also when old data is kept)", () => {
  assert.equal(connectionNote({ loading: false, error: null }), null);
  assert.equal(connectionNote({ loading: true, error: null }), "Connecting…");
  assert.equal(connectionNote({ loading: false, error: "x" }), "Connection lost. Retrying…");
});

test("status dot: idle green, processing amber (pulsing), waiting_approval blue, from the polled status only; none for a planned or unknown agent", () => {
  assert.deepEqual(statusDot(true, "idle"), { tone: "idle", label: "Idle" });
  assert.equal(statusDot(true, "processing").tone, "processing");
  assert.equal(statusDot(true, "waiting_approval").tone, "waiting");
  assert.equal(statusDot(false, "idle"), null);
  assert.equal(statusDot(true, null), null);
});

test("each agent has its own thread", () => {
  const threads = emptyThreads();
  assert.deepEqual(Object.keys(threads).sort(), ["cao", "cmo", "coo", "cos", "cso", "cto"]);
  threads.cao.push({ who: "you", text: "hi" });
  assert.equal(threads.coo.length, 0);
});

