import test from "node:test";
import assert from "node:assert/strict";

import worker, {
  decideDispatch,
  dispatchGitHub,
  timingSafeStringEqual,
  toUtc8Parts,
} from "../scripts/cf_worker_cron.js";

test("toUtc8Parts accurately converts UTC ISO timestamp to UTC+8 components", () => {
  // 2026-12-10 is Thursday
  const parts = toUtc8Parts(Date.parse("2026-12-10T00:30:00Z"));
  assert.equal(parts.year, 2026);
  assert.equal(parts.month, 12);
  assert.equal(parts.day, 10);
  assert.equal(parts.hour, 8);
  assert.equal(parts.minute, 30);
  assert.equal(parts.dayOfWeek, 4);
  assert.equal(parts.isoUtc8, "2026-12-10T08:30:00+08:00");
});

test("decideDispatch fires morning/evening digest slots on both weekdays and weekends", () => {
  // Thursday 08:30 UTC+8
  const thuMorning = decideDispatch(Date.parse("2026-12-10T00:30:00Z"), "smart");
  assert.equal(thuMorning.shouldDispatch, true);
  assert.equal(thuMorning.eventType, "both");
  assert.equal(thuMorning.digestWindow, "morning");

  // Saturday 20:30 UTC+8 (2026-12-12 12:30Z)
  const satEvening = decideDispatch(Date.parse("2026-12-12T12:30:00Z"), "smart");
  assert.equal(satEvening.shouldDispatch, true);
  assert.equal(satEvening.eventType, "both");
  assert.equal(satEvening.digestWindow, "evening");
});

test("decideDispatch smart mode handles A-share session, DeepSeek peak, evening, and weekends", () => {
  // Thursday 10:15 UTC+8 -> A-share 15m active
  const ashare = decideDispatch(Date.parse("2026-12-10T02:15:00Z"), "smart");
  assert.equal(ashare.shouldDispatch, true);
  assert.equal(ashare.eventType, "collect");
  assert.equal(ashare.reason, "weekday_ashare_15m_slot");

  // Thursday 16:00 UTC+8 -> peak hourly slot runs
  const peakTop = decideDispatch(Date.parse("2026-12-10T08:00:00Z"), "smart");
  assert.equal(peakTop.shouldDispatch, true);
  assert.equal(peakTop.reason, "weekday_peak_60m_slot");

  // Thursday 16:15 UTC+8 -> peak off-slot skipped
  const peakSkip = decideDispatch(Date.parse("2026-12-10T08:15:00Z"), "smart");
  assert.equal(peakSkip.shouldDispatch, false);
  assert.equal(peakSkip.eventType, null);

  // Thursday 22:45 UTC+8 -> evening/US 15m active
  const usSession = decideDispatch(Date.parse("2026-12-10T14:45:00Z"), "smart");
  assert.equal(usSession.shouldDispatch, true);
  assert.equal(usSession.reason, "weekday_evening_global_15m_slot");

  // Sunday 10:00 & 10:30 UTC+8 -> weekend 30m active; 10:15 & 10:45 skipped
  assert.equal(decideDispatch(Date.parse("2026-12-13T02:00:00Z"), "smart").shouldDispatch, true);
  assert.equal(decideDispatch(Date.parse("2026-12-13T02:15:00Z"), "smart").shouldDispatch, false);
  assert.equal(decideDispatch(Date.parse("2026-12-13T02:30:00Z"), "smart").shouldDispatch, true);
  assert.equal(decideDispatch(Date.parse("2026-12-13T02:45:00Z"), "smart").shouldDispatch, false);

  // every15m mode never skips off-slots
  const flatMode = decideDispatch(Date.parse("2026-12-13T02:15:00Z"), "every15m");
  assert.equal(flatMode.shouldDispatch, true);
  assert.equal(flatMode.eventType, "collect");
});

test("dispatchGitHub validates config and sends expected repository_dispatch payload", async () => {
  const calls = [];
  const mockFetch = async (url, opts) => {
    calls.push({ url, opts });
    return new Response(null, { status: 204 });
  };

  const res = await dispatchGitHub(
    { GITHUB_REPO: "example-org/event-radar", GITHUB_PAT: "test_token_placeholder" },
    { eventType: "collect", digestWindow: "auto", dryRun: true, scheduledUtc8: "2026-12-10T10:15:00+08:00" },
    mockFetch,
  );

  assert.equal(res.ok, true);
  assert.equal(res.status, 204);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "https://api.github.com/repos/example-org/event-radar/dispatches");
  const payload = JSON.parse(calls[0].opts.body);
  assert.equal(payload.event_type, "collect");
  assert.equal(payload.client_payload.dry_run, true);
  assert.equal(payload.client_payload.scheduled_utc8, "2026-12-10T10:15:00+08:00");

  await assert.rejects(
    () =>
      dispatchGitHub(
        { GITHUB_REPO: "bad repo/name", GITHUB_PAT: "test_token_placeholder" },
        { eventType: "collect" },
        mockFetch,
      ),
    /Missing or invalid GITHUB_REPO/,
  );
});

test("GET /health never exposes GITHUB_REPO or secrets", async () => {
  const env = {
    GITHUB_REPO: "secret-org/event-radar",
    GITHUB_PAT: "super_secret_pat_value",
    TRIGGER_SECRET: "super_secret_trigger",
    CADENCE_MODE: "smart",
  };
  const resp = await worker.fetch(new Request("https://cron.example.workers.dev/health"), env, {});
  assert.equal(resp.status, 200);
  const raw = await resp.text();
  assert.equal(raw.includes("secret-org"), false);
  assert.equal(raw.includes("super_secret_pat_value"), false);
  assert.equal(raw.includes("super_secret_trigger"), false);

  const data = JSON.parse(raw);
  assert.equal(data.ok, true);
  assert.deepEqual(data.configured, {
    github_repo: true,
    github_pat: true,
    trigger_secret: true,
  });
});

test("POST /trigger enforces TRIGGER_SECRET auth and timingSafeStringEqual works", async () => {
  assert.equal(timingSafeStringEqual("abc", "abc"), true);
  assert.equal(timingSafeStringEqual("abc", "abd"), false);
  assert.equal(timingSafeStringEqual("abc", "abcd"), false);
  assert.equal(timingSafeStringEqual("", ""), false);

  // Disabled when TRIGGER_SECRET absent
  const disabledResp = await worker.fetch(
    new Request("https://cron.example.workers.dev/trigger", { method: "POST" }),
    { GITHUB_REPO: "example-org/event-radar", GITHUB_PAT: "tok" },
    {},
  );
  assert.equal(disabledResp.status, 403);

  // Unauthorized when Bearer token wrong
  const unauthResp = await worker.fetch(
    new Request("https://cron.example.workers.dev/trigger", {
      method: "POST",
      headers: { Authorization: "Bearer wrong" },
    }),
    { GITHUB_REPO: "example-org/event-radar", GITHUB_PAT: "tok", TRIGGER_SECRET: "correct" },
    {},
  );
  assert.equal(unauthResp.status, 401);
});

test("scheduled handler skips off-slot without invoking fetch", async () => {
  const origFetch = globalThis.fetch;
  let called = 0;
  globalThis.fetch = async () => {
    called += 1;
    return new Response(null, { status: 204 });
  };
  try {
    // Thursday 16:15 UTC+8 -> should skip
    await worker.scheduled(
      { scheduledTime: Date.parse("2026-12-10T08:15:00Z") },
      { GITHUB_REPO: "example-org/event-radar", GITHUB_PAT: "tok", CADENCE_MODE: "smart" },
      {},
    );
    assert.equal(called, 0);

    // Thursday 08:30 UTC+8 -> should dispatch once
    await worker.scheduled(
      { scheduledTime: Date.parse("2026-12-10T00:30:00Z") },
      { GITHUB_REPO: "example-org/event-radar", GITHUB_PAT: "tok", CADENCE_MODE: "smart" },
      {},
    );
    assert.equal(called, 1);
  } finally {
    globalThis.fetch = origFetch;
  }
});
