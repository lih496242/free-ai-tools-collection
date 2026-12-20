import { test } from "node:test";
import assert from "node:assert/strict";
import {
  CONFIG, createHandler, createRateLimiter, resolveAlias, normalizeResponse,
} from "../src/worker.js";

const ENV = { GROQ_API_KEY: "test-groq", OPENROUTER_API_KEY: "test-or", GEMINI_API_KEY: "test-gemini" };

function chatRequest(body = {}, headers = {}) {
  return new Request("https://gateway.example/v1/chat/completions", {
    method: "POST",
    headers: { "content-type": "application/json", "cf-connecting-ip": "1.2.3.4", ...headers },
    body: JSON.stringify({ model: "free-fast", messages: [{ role: "user", content: "hi" }], ...body }),
  });
}

function okUpstream(content = "hello", model = "upstream-model") {
  return new Response(JSON.stringify({
    id: "chatcmpl-123", created: 1700000000, model,
    choices: [{ index: 0, message: { role: "assistant", content }, finish_reason: "stop" }],
    usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 },
  }), { status: 200, headers: { "content-type": "application/json" } });
}

test("alias resolution: alias, raw upstream name, unknown -> default", () => {
  assert.equal(resolveAlias("free-smart"), "free-smart");
  assert.equal(resolveAlias("llama-3.3-70b-versatile"), "free-smart");
  assert.equal(resolveAlias("whatever"), CONFIG.defaultAlias);
  assert.equal(resolveAlias(undefined), CONFIG.defaultAlias);
});

test("routes to first configured upstream with mapped model and bearer key", async () => {
  const calls = [];
  const handler = createHandler({
    fetchImpl: async (url, opts) => { calls.push({ url, opts }); return okUpstream(); },
  });
  const res = await handler(chatRequest({ model: "free-smart" }), ENV);
  assert.equal(res.status, 200);
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /api\.groq\.com/);
  assert.equal(JSON.parse(calls[0].opts.body).model, "llama-3.3-70b-versatile");
  assert.equal(calls[0].opts.headers.authorization, "Bearer test-groq");
  const data = await res.json();
  assert.equal(data.model, "free-smart"); // alias echoed back, not upstream name
  assert.equal(data.x_gateway_upstream, "groq");
});

test("failover: 429 then 500 then success on third upstream", async () => {
  const urls = [];
  const handler = createHandler({
    fetchImpl: async (url) => {
      urls.push(url);
      if (url.includes("groq")) return new Response("rate limited", { status: 429 });
      if (url.includes("openrouter")) return new Response("boom", { status: 500 });
      return okUpstream("from gemini");
    },
  });
  const res = await handler(chatRequest(), ENV);
  assert.equal(res.status, 200);
  assert.equal(urls.length, 3);
  const data = await res.json();
  assert.equal(data.choices[0].message.content, "from gemini");
  assert.equal(data.x_gateway_upstream, "gemini");
});

test("failover: timeout (abort) moves to next upstream", async () => {
  let n = 0;
  const handler = createHandler({
    fetchImpl: async () => {
      n += 1;
      if (n === 1) { const e = new Error("aborted"); e.name = "AbortError"; throw e; }
      return okUpstream("second try");
    },
  });
  const res = await handler(chatRequest(), ENV);
  assert.equal(res.status, 200);
  assert.equal((await res.json()).x_gateway_upstream, "openrouter");
});

test("all upstreams failing returns 502 with per-upstream reasons, no keys leaked", async () => {
  const handler = createHandler({
    fetchImpl: async () => new Response("nope", { status: 503 }),
  });
  const res = await handler(chatRequest(), ENV);
  assert.equal(res.status, 502);
  const text = await res.text();
  assert.match(text, /groq: HTTP 503/);
  assert.doesNotMatch(text, /test-groq|test-or|test-gemini/);
});

test("unconfigured upstreams are skipped; none configured -> 503", async () => {
  const urls = [];
  const handler = createHandler({
    fetchImpl: async (url) => { urls.push(url); return okUpstream(); },
  });
  const res = await handler(chatRequest(), { GEMINI_API_KEY: "only-gemini" });
  assert.equal(res.status, 200);
  assert.equal(urls.length, 1);
  assert.match(urls[0], /generativelanguage\.googleapis\.com/);

  const res2 = await createHandler({ fetchImpl: async () => okUpstream() })(chatRequest(), {});
  assert.equal(res2.status, 503);
});

test("rate limiter: allows up to max per window per IP, then blocks, resets next window", () => {
  let t = 0;
  const allow = createRateLimiter({ windowMs: 60000, maxPerWindow: 3 }, () => t);
  assert.equal(allow("1.1.1.1"), true);
  assert.equal(allow("1.1.1.1"), true);
  assert.equal(allow("1.1.1.1"), true);
  assert.equal(allow("1.1.1.1"), false);
  assert.equal(allow("2.2.2.2"), true); // other IP unaffected
  t = 60001;
  assert.equal(allow("1.1.1.1"), true); // new window
});

test("gateway rate limit returns 429 after RATE_LIMIT_PER_MINUTE", async () => {
  const handler = createHandler({ fetchImpl: async () => okUpstream() });
  const env = { ...ENV, RATE_LIMIT_PER_MINUTE: "2" };
  assert.equal((await handler(chatRequest(), env)).status, 200);
  assert.equal((await handler(chatRequest(), env)).status, 200);
  assert.equal((await handler(chatRequest(), env)).status, 429);
});

test("health reports configured state without leaking keys", async () => {
  const handler = createHandler({ fetchImpl: async () => okUpstream() });
  const res = await handler(new Request("https://gateway.example/health"), { GROQ_API_KEY: "secret-value" });
  assert.equal(res.status, 200);
  const text = await res.text();
  const data = JSON.parse(text);
  assert.equal(data.upstreams.groq.configured, true);
  assert.equal(data.upstreams.openrouter.configured, false);
  assert.doesNotMatch(text, /secret-value/);
});

test("OpenAI format: normalize fills missing fields, keeps usage and tool_calls", () => {
  const out = normalizeResponse("free-fast", "groq", {
    choices: [{ message: { content: "x", tool_calls: [{ id: "1" }] } }],
  });
  assert.equal(out.object, "chat.completion");
  assert.equal(out.model, "free-fast");
  assert.equal(out.choices[0].message.role, "assistant");
  assert.equal(out.choices[0].finish_reason, "stop");
  assert.deepEqual(out.choices[0].message.tool_calls, [{ id: "1" }]);
  assert.equal(out.usage.total_tokens, 0);
});

test("validation: bad JSON and empty messages -> 400; wrong path -> 404; gateway key enforced", async () => {
  const handler = createHandler({ fetchImpl: async () => okUpstream() });
  const bad = new Request("https://gateway.example/v1/chat/completions", {
    method: "POST", headers: { "content-type": "application/json" }, body: "not json",
  });
  assert.equal((await handler(bad, ENV)).status, 400);
  assert.equal((await handler(chatRequest({ messages: [] }), ENV)).status, 400);
  assert.equal((await handler(new Request("https://gateway.example/nope"), ENV)).status, 404);
  const env = { ...ENV, GATEWAY_API_KEY: "gw-secret" };
  assert.equal((await handler(chatRequest(), env)).status, 401);
  assert.equal((await handler(chatRequest({}, { authorization: "Bearer gw-secret" }), env)).status, 200);
});

test("models endpoint lists aliases", async () => {
  const handler = createHandler({ fetchImpl: async () => okUpstream() });
  const res = await handler(new Request("https://gateway.example/v1/models"), {});
  const data = await res.json();
  assert.deepEqual(data.data.map((m) => m.id), ["free-fast", "free-smart"]);
});
