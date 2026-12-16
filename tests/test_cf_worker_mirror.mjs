import assert from "node:assert/strict";
import test from "node:test";

import worker, { inferContentType, normalizeMirrorPath } from "../scripts/cf_worker_mirror.js";

test("normalizeMirrorPath maps short aliases and blocks traversal", () => {
  assert.equal(normalizeMirrorPath("/"), "/index.html");
  assert.equal(normalizeMirrorPath("/news"), "/news.html");
  assert.equal(normalizeMirrorPath("/news/"), "/news.html");
  assert.equal(normalizeMirrorPath("/news.html"), "/news.html");
  assert.equal(normalizeMirrorPath("/outlook"), "/outlook.html");
  assert.equal(normalizeMirrorPath("/outlook/"), "/outlook.html");
  assert.equal(normalizeMirrorPath("/tracker"), "/tracker.html");
  assert.equal(normalizeMirrorPath("/chains"), "/chains.html");
  assert.equal(normalizeMirrorPath("/chains/nvidia_ai_chain.html"), "/chains/nvidia_ai_chain.html");
  assert.equal(normalizeMirrorPath("/api/v1/manifest.json"), "/api/v1/manifest.json");
  assert.equal(normalizeMirrorPath("/api/v1/latest.json"), "/api/v1/latest.json");
  assert.equal(normalizeMirrorPath("/api/v1/ai_judgment.json"), "/api/v1/ai_judgment.json");
  assert.equal(normalizeMirrorPath("/api/v1/pre_open_forecast.json"), "/api/v1/pre_open_forecast.json");
  assert.equal(normalizeMirrorPath("/api/v1/pre_open_brief.json"), "/api/v1/pre_open_brief.json");
  assert.equal(normalizeMirrorPath("/api/v1/future_contract-v2.json"), "/api/v1/future_contract-v2.json");
  assert.equal(normalizeMirrorPath("/api/v1/daily/2026-12-14.json"), "/api/v1/daily/2026-12-14.json");
  assert.equal(normalizeMirrorPath("/api/v1/events_pit/2026-12.jsonl"), "/api/v1/events_pit/2026-12.jsonl");

  // Traversal, subdirectories, dotfiles & arbitrary paths are rejected
  assert.equal(normalizeMirrorPath("/../secret.txt"), null);
  assert.equal(normalizeMirrorPath("/%2e%2e/data/l0/2026/2026-12-14.jsonl"), null);
  assert.equal(normalizeMirrorPath("/api/v1/../latest.json"), null);
  assert.equal(normalizeMirrorPath("/api/v1/%2e%2e/meta.json"), null);
  assert.equal(normalizeMirrorPath("/api/v1/sub/pre_open_brief.json"), null);
  assert.equal(normalizeMirrorPath("/api/v1/.hidden.json"), null);
  assert.equal(normalizeMirrorPath("/api/v1/pre_open_brief.jsonl"), null);
  assert.equal(normalizeMirrorPath("/etc/passwd"), null);
  assert.equal(normalizeMirrorPath("/random.html"), null);
});

test("inferContentType returns strict UTF-8 MIME types", () => {
  assert.equal(inferContentType("/news.html"), "text/html; charset=utf-8");
  assert.equal(inferContentType("/outlook.html"), "text/html; charset=utf-8");
  assert.equal(inferContentType("/api/v1/pre_open_brief.json"), "application/json; charset=utf-8");
  assert.equal(inferContentType("/api/v1/latest.json"), "application/json; charset=utf-8");
  assert.equal(inferContentType("/api/v1/events_pit/2026-12.jsonl"), "application/x-ndjson; charset=utf-8");
});

test("worker serves /health and falls back from Pages to raw GitHub with HTML Content-Type", async () => {
  const env = {
    UPSTREAM_PAGES_BASE: "https://example.github.io/data-repo",
    UPSTREAM_RAW_BASE: "https://raw.githubusercontent.com/example/data-repo/main/docs",
    CACHE_TTL_SEC: "180",
  };

  // Health check
  const hResp = await worker.fetch(new Request("https://mirror.example.com/health"), env, {});
  assert.equal(hResp.status, 200);
  const hBody = await hResp.json();
  assert.equal(hBody.ok, true);
  assert.equal(hBody.configured.upstream_pages_base, true);
  assert.equal(hBody.configured.upstream_raw_base, true);

  // Reject POST
  const postResp = await worker.fetch(
    new Request("https://mirror.example.com/outlook", { method: "POST" }),
    env,
    {},
  );
  assert.equal(postResp.status, 405);

  // Simulate Pages 503 -> automatic fallback to raw.githubusercontent.com
  const origFetch = globalThis.fetch;
  const called = [];
  globalThis.fetch = async (url) => {
    called.push(String(url));
    if (String(url).includes("example.github.io")) {
      return new Response("Service Unavailable", { status: 503 });
    }
    return new Response("<!DOCTYPE html><title>Outlook</title>", {
      status: 200,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  };
  try {
    const resp = await worker.fetch(new Request("https://mirror.example.com/outlook"), env, {});
    assert.equal(resp.status, 200);
    assert.equal(resp.headers.get("Content-Type"), "text/html; charset=utf-8");
    assert.equal(resp.headers.get("X-Mirror-Source"), "raw");
    const html = await resp.text();
    assert.ok(html.includes("<title>Outlook</title>"));
    assert.equal(called.length, 2);
    assert.ok(called[0].endsWith("/outlook.html"));
    assert.ok(called[1].endsWith("/outlook.html"));
  } finally {
    globalThis.fetch = origFetch;
  }
});
