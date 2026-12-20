// OpenAI-compatible free AI API gateway for Cloudflare Workers.
// Routes one OpenAI-shaped endpoint to several free-tier upstreams
// (Groq / OpenRouter / Gemini) with automatic failover on 429 / 5xx / timeout.
// Keys come from environment variables only. No key is ever hard-coded.

export const CONFIG = {
  // Failover order. Only upstreams whose key is configured are tried.
  order: ["groq", "openrouter", "gemini"],
  upstreams: {
    groq: {
      baseUrl: "https://api.groq.com/openai/v1",
      keyEnv: "GROQ_API_KEY",
      timeoutMs: 20000,
      models: {
        "free-fast": "llama-3.1-8b-instant",
        "free-smart": "llama-3.3-70b-versatile",
      },
    },
    openrouter: {
      baseUrl: "https://openrouter.ai/api/v1",
      keyEnv: "OPENROUTER_API_KEY",
      timeoutMs: 30000,
      models: {
        "free-fast": "meta-llama/llama-3.3-70b-instruct:free",
        "free-smart": "deepseek/deepseek-chat-v3-0324:free",
      },
    },
    gemini: {
      // Gemini exposes an OpenAI-compatible endpoint.
      baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
      keyEnv: "GEMINI_API_KEY",
      timeoutMs: 30000,
      models: {
        "free-fast": "gemini-2.0-flash-lite",
        "free-smart": "gemini-2.0-flash",
      },
    },
  },
  aliases: ["free-fast", "free-smart"],
  defaultAlias: "free-fast",
  rateLimit: { windowMs: 60000, maxPerWindow: 60 },
};

const PASSTHROUGH_FIELDS = [
  "messages", "temperature", "top_p", "max_tokens", "stop",
  "presence_penalty", "frequency_penalty", "response_format", "tools",
  "tool_choice", "seed", "stream",
];

export function resolveAlias(model) {
  if (model && CONFIG.aliases.includes(model)) return model;
  // Accept a raw upstream model name by mapping it back to its alias.
  for (const up of Object.values(CONFIG.upstreams)) {
    for (const [alias, upstreamModel] of Object.entries(up.models)) {
      if (upstreamModel === model) return alias;
    }
  }
  return CONFIG.defaultAlias;
}

export function buildUpstreamRequest(alias, body) {
  const out = {};
  for (const field of PASSTHROUGH_FIELDS) {
    if (body[field] !== undefined) out[field] = body[field];
  }
  return out; // model is filled per-upstream by the caller
}

export function normalizeResponse(alias, upstreamName, data) {
  const choices = Array.isArray(data?.choices) ? data.choices : [];
  return {
    id: data?.id || `chatcmpl-${Date.now()}`,
    object: "chat.completion",
    created: data?.created || Math.floor(Date.now() / 1000),
    model: alias,
    choices: choices.map((c, i) => ({
      index: c.index ?? i,
      message: {
        role: c.message?.role || "assistant",
        content: c.message?.content ?? "",
        ...(c.message?.tool_calls ? { tool_calls: c.message.tool_calls } : {}),
      },
      finish_reason: c.finish_reason ?? "stop",
    })),
    usage: data?.usage || { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
    x_gateway_upstream: upstreamName,
  };
}

function jsonResponse(status, obj, extraHeaders = {}) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json", ...extraHeaders },
  });
}

function errorResponse(status, message, type = "gateway_error") {
  return jsonResponse(status, { error: { message, type, code: status } });
}

export function createRateLimiter({ windowMs, maxPerWindow }, now = () => Date.now()) {
  const buckets = new Map(); // ip -> { windowStart, count }  (single instance only)
  return function allow(ip, max = maxPerWindow) {
    const t = now();
    const bucket = buckets.get(ip);
    if (!bucket || t - bucket.windowStart >= windowMs) {
      buckets.set(ip, { windowStart: t, count: 1 });
      return true;
    }
    bucket.count += 1;
    return bucket.count <= max;
  };
}

async function callUpstream(fetchImpl, name, cfg, apiKey, alias, body) {
  const payload = { ...buildUpstreamRequest(alias, body), model: cfg.models[alias] };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), cfg.timeoutMs);
  try {
    return await fetchImpl(`${cfg.baseUrl}/chat/completions`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${apiKey}`,
      },
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
  } finally {
    clearTimeout(timer);
  }
}

export function createHandler({ fetchImpl = fetch, now = () => Date.now() } = {}) {
  const allow = createRateLimiter(CONFIG.rateLimit, now);

  return async function handle(request, env = {}) {
    const url = new URL(request.url);

    if (url.pathname === "/health" && request.method === "GET") {
      const upstreams = {};
      for (const name of CONFIG.order) {
        upstreams[name] = { configured: Boolean(env[CONFIG.upstreams[name].keyEnv]) };
      }
      return jsonResponse(200, { status: "ok", upstreams, aliases: CONFIG.aliases });
    }

    if (url.pathname === "/v1/models" && request.method === "GET") {
      return jsonResponse(200, {
        object: "list",
        data: CONFIG.aliases.map((id) => ({ id, object: "model", owned_by: "free-ai-gateway" })),
      });
    }

    if (url.pathname !== "/v1/chat/completions" || request.method !== "POST") {
      return errorResponse(404, "Not found. Use POST /v1/chat/completions, GET /v1/models, GET /health.", "invalid_request_error");
    }

    if (env.GATEWAY_API_KEY) {
      const auth = request.headers.get("authorization") || "";
      if (auth !== `Bearer ${env.GATEWAY_API_KEY}`) {
        return errorResponse(401, "Invalid gateway API key.", "authentication_error");
      }
    }

    const ip = request.headers.get("cf-connecting-ip") || request.headers.get("x-forwarded-for") || "unknown";
    const maxPerWindow = Number(env.RATE_LIMIT_PER_MINUTE) || CONFIG.rateLimit.maxPerWindow;
    if (!allow(ip, maxPerWindow)) {
      return errorResponse(429, "Rate limit exceeded for this gateway instance.", "rate_limit_error");
    }

    let body;
    try {
      body = await request.json();
    } catch {
      return errorResponse(400, "Request body must be JSON.", "invalid_request_error");
    }
    if (!Array.isArray(body.messages) || body.messages.length === 0) {
      return errorResponse(400, "messages must be a non-empty array.", "invalid_request_error");
    }

    const alias = resolveAlias(body.model);
    const configured = CONFIG.order.filter((name) => env[CONFIG.upstreams[name].keyEnv]);
    if (configured.length === 0) {
      return errorResponse(503, "No upstream API key configured. Set GROQ_API_KEY, OPENROUTER_API_KEY or GEMINI_API_KEY.");
    }

    const failures = [];
    for (const name of configured) {
      const cfg = CONFIG.upstreams[name];
      let res;
      try {
        res = await callUpstream(fetchImpl, name, cfg, env[cfg.keyEnv], alias, body);
      } catch (err) {
        failures.push(`${name}: ${err.name === "AbortError" ? "timeout" : "network error"}`);
        continue; // timeout / network -> fail over
      }
      if (res.status === 429 || res.status >= 500) {
        failures.push(`${name}: HTTP ${res.status}`);
        continue; // rate-limited / upstream error -> fail over
      }
      if (!res.ok) {
        const text = await res.text().catch(() => "");
        return errorResponse(res.status, `${name} rejected the request: ${text.slice(0, 300)}`, "upstream_error");
      }
      if (body.stream) {
        return new Response(res.body, {
          status: 200,
          headers: {
            "content-type": res.headers.get("content-type") || "text/event-stream",
            "x-gateway-upstream": name,
          },
        });
      }
      const data = await res.json().catch(() => null);
      if (!data) {
        failures.push(`${name}: invalid JSON response`);
        continue;
      }
      return jsonResponse(200, normalizeResponse(alias, name, data), { "x-gateway-upstream": name });
    }

    return errorResponse(502, `All configured upstreams failed. ${failures.join("; ")}`);
  };
}

export default {
  fetch(request, env) {
    return createHandler()(request, env);
  },
};
