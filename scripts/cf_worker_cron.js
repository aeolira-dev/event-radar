// Zero-cost Cloudflare Workers Cron dispatcher for Event Radar.
//
// Why: GitHub Actions native `schedule:` crons on free/new public repositories can be
// delayed or silently dropped during peak load. Deploying this Worker on Cloudflare
// Workers Free Tier guarantees on-the-dot `collect` and 08:30 / 20:30 UTC+8 `digest`
// triggers via GitHub `repository_dispatch`.
//
// Cloudflare Worker Secrets / Variables (never hardcode personal repos or tokens):
//   - GITHUB_REPO    : Variable, e.g. "your-org/event-radar" (code repo, NOT data repo)
//   - GITHUB_PAT     : Secret, Fine-grained PAT with `Contents: Read and write` on GITHUB_REPO
//   - CADENCE_MODE   : Optional variable, "smart" (default, aligns with A-share sessions &
//                      DeepSeek off-peak hours) or "every15m" (flat 15-minute 24/7)
//   - TRIGGER_SECRET : Optional secret to enable authenticated POST /trigger smoke tests
//
// Cron Trigger (configured in workers/cron-dispatcher/wrangler.toml):
//   - `*/15 * * * *`

const REPO_PATTERN = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const VALID_MODES = new Set(["collect", "digest", "both", "ai_judge"]);
const VALID_WINDOWS = new Set([
  "auto",
  "rolling",
  "pre_open",
  "session_day",
  "post_close",
  "morning",
  "evening",
  "weekly",
  "full",
]);

function pad2(n) {
  return String(n).padStart(2, "0");
}

export function toUtc8Parts(inputDate) {
  const ms = inputDate instanceof Date ? inputDate.getTime() : Number(inputDate);
  if (!Number.isFinite(ms)) {
    throw new Error("Invalid timestamp passed to toUtc8Parts.");
  }
  const utc8 = new Date(ms + 8 * 60 * 60 * 1000);
  const year = utc8.getUTCFullYear();
  const month = utc8.getUTCMonth() + 1;
  const day = utc8.getUTCDate();
  const hour = utc8.getUTCHours();
  const minute = utc8.getUTCMinutes();
  const second = utc8.getUTCSeconds();
  const dayOfWeek = utc8.getUTCDay(); // 0=Sun .. 6=Sat in UTC+8

  return {
    year,
    month,
    day,
    hour,
    minute,
    second,
    dayOfWeek,
    isoUtc8: `${year}-${pad2(month)}-${pad2(day)}T${pad2(hour)}:${pad2(minute)}:${pad2(second)}+08:00`,
  };
}

export function decideDispatch(nowInput, cadenceMode = "smart") {
  const mode = String(cadenceMode || "smart").trim().toLowerCase();
  const parts = toUtc8Parts(nowInput);
  const { hour, minute, dayOfWeek, isoUtc8 } = parts;

  // Daily 08:30 & 20:30 UTC+8 digest + collect slots (always run on weekdays & weekends)
  if (hour === 8 && minute >= 25 && minute <= 35) {
    return {
      shouldDispatch: true,
      eventType: "both",
      digestWindow: "morning",
      reason: "daily_morning_digest_slot",
      utc8Time: isoUtc8,
    };
  }
  if (hour === 20 && minute >= 25 && minute <= 35) {
    return {
      shouldDispatch: true,
      eventType: "both",
      digestWindow: "evening",
      reason: "daily_evening_digest_slot",
      utc8Time: isoUtc8,
    };
  }

  if (mode === "every15m") {
    return {
      shouldDispatch: true,
      eventType: "collect",
      digestWindow: "auto",
      reason: "every15m_mode",
      utc8Time: isoUtc8,
    };
  }

  // Default "smart" cadence mirrors .github/workflows/collect.yml:
  // - Weekend (Sat/Sun UTC+8): every 30 min (:00, :30)
  const isWeekend = dayOfWeek === 0 || dayOfWeek === 6;
  if (isWeekend) {
    const onHalfHour = minute < 15 || (minute >= 30 && minute < 45);
    return onHalfHour
      ? {
          shouldDispatch: true,
          eventType: "collect",
          digestWindow: "auto",
          reason: "weekend_30m_slot",
          utc8Time: isoUtc8,
        }
      : {
          shouldDispatch: false,
          eventType: null,
          digestWindow: "auto",
          reason: "weekend_skip_offslot",
          utc8Time: isoUtc8,
        };
  }

  // - Weekday 16:00-17:59 UTC+8 (post-close & DeepSeek peak): hourly (:00 only)
  if (hour === 16 || hour === 17) {
    return minute < 15
      ? {
          shouldDispatch: true,
          eventType: "collect",
          digestWindow: "auto",
          reason: "weekday_peak_60m_slot",
          utc8Time: isoUtc8,
        }
      : {
          shouldDispatch: false,
          eventType: null,
          digestWindow: "auto",
          reason: "weekday_peak_skip_offslot",
          utc8Time: isoUtc8,
        };
  }

  // - Weekday A-share session (08:00-15:59) & evening/US/DeepSeek half-price (18:00-07:59): every 15 min
  const reason =
    hour >= 8 && hour <= 15
      ? "weekday_ashare_15m_slot"
      : "weekday_evening_global_15m_slot";
  return {
    shouldDispatch: true,
    eventType: "collect",
    digestWindow: "auto",
    reason,
    utc8Time: isoUtc8,
  };
}

export function timingSafeStringEqual(a, b) {
  const enc = new TextEncoder();
  const bufA = enc.encode(String(a || ""));
  const bufB = enc.encode(String(b || ""));
  const maxLen = Math.max(bufA.length, bufB.length);
  let diff = bufA.length ^ bufB.length;
  for (let i = 0; i < maxLen; i += 1) {
    diff |= (bufA[i] || 0) ^ (bufB[i] || 0);
  }
  return diff === 0 && bufA.length > 0;
}

export async function dispatchGitHub(
  env,
  {
    eventType,
    digestWindow = "auto",
    dryRun = false,
    triggeredBy = "cloudflare-worker-cron",
    scheduledUtc8 = "",
  },
  fetchImpl = fetch,
) {
  const repo = String(env?.GITHUB_REPO || "").trim();
  const token = String(env?.GITHUB_PAT || "").trim();

  if (!repo || !REPO_PATTERN.test(repo)) {
    throw new Error("Missing or invalid GITHUB_REPO variable (expected owner/repo).");
  }
  if (!token) {
    throw new Error("Missing GITHUB_PAT secret.");
  }
  if (!VALID_MODES.has(eventType)) {
    throw new Error(`Unsupported eventType: ${eventType}`);
  }
  if (!VALID_WINDOWS.has(digestWindow)) {
    throw new Error(`Unsupported digestWindow: ${digestWindow}`);
  }

  const resp = await fetchImpl(`https://api.github.com/repos/${repo}/dispatches`, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "User-Agent": "event-radar-cf-cron/1.1",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      event_type: eventType,
      client_payload: {
        digest_window: digestWindow,
        dry_run: Boolean(dryRun),
        triggered_by: triggeredBy,
        scheduled_utc8: scheduledUtc8 || toUtc8Parts(Date.now()).isoUtc8,
      },
    }),
  });

  if (!resp.ok) {
    const rawText = await resp.text();
    const safeSnippet = rawText.slice(0, 300).replace(/\s+/g, " ").trim();
    throw new Error(`GitHub dispatch failed (${resp.status}): ${safeSnippet}`);
  }

  return {
    ok: true,
    status: resp.status,
    eventType,
    digestWindow,
    dryRun: Boolean(dryRun),
  };
}

function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export default {
  async scheduled(event, env, _ctx) {
    const nowMs = event?.scheduledTime || Date.now();
    const cadenceMode = String(env?.CADENCE_MODE || "smart").trim().toLowerCase();
    const decision = decideDispatch(nowMs, cadenceMode);

    if (!decision.shouldDispatch) {
      console.log(
        JSON.stringify({
          action: "skip",
          cadence_mode: cadenceMode,
          reason: decision.reason,
          utc8_time: decision.utc8Time,
        }),
      );
      return;
    }

    const result = await dispatchGitHub(env, {
      eventType: decision.eventType,
      digestWindow: decision.digestWindow,
      dryRun: false,
      triggeredBy: "cloudflare-worker-cron",
      scheduledUtc8: decision.utc8Time,
    });

    console.log(
      JSON.stringify({
        action: "dispatched",
        cadence_mode: cadenceMode,
        reason: decision.reason,
        utc8_time: decision.utc8Time,
        event_type: result.eventType,
        digest_window: result.digestWindow,
        http_status: result.status,
      }),
    );
  },

  async fetch(request, env, _ctx) {
    const url = new URL(request.url);
    const cadenceMode = String(env?.CADENCE_MODE || "smart").trim().toLowerCase();

    if (url.pathname === "/" || url.pathname === "/health") {
      if (request.method !== "GET" && request.method !== "HEAD") {
        return jsonResponse({ ok: false, error: "Method not allowed." }, 405);
      }
      const nowMs = Date.now();
      const repoVal = String(env?.GITHUB_REPO || "").trim();
      return jsonResponse({
        ok: true,
        service: "event-radar-cron",
        cadence_mode: cadenceMode,
        now_utc8: toUtc8Parts(nowMs).isoUtc8,
        configured: {
          github_repo: Boolean(repoVal && REPO_PATTERN.test(repoVal)),
          github_pat: Boolean(String(env?.GITHUB_PAT || "").trim()),
          trigger_secret: Boolean(String(env?.TRIGGER_SECRET || "").trim()),
        },
        current_slot_preview: decideDispatch(nowMs, cadenceMode),
      });
    }

    if (url.pathname === "/trigger") {
      if (request.method !== "POST") {
        return jsonResponse({ ok: false, error: "Use POST /trigger." }, 405);
      }
      const expectedSecret = String(env?.TRIGGER_SECRET || "").trim();
      if (!expectedSecret) {
        return jsonResponse(
          { ok: false, error: "Manual HTTP trigger is disabled (TRIGGER_SECRET not set)." },
          403,
        );
      }
      const authHeader = request.headers.get("Authorization") || "";
      const provided = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";
      if (!timingSafeStringEqual(provided, expectedSecret)) {
        return jsonResponse({ ok: false, error: "Unauthorized." }, 401);
      }

      let body = {};
      try {
        const text = await request.text();
        body = text ? JSON.parse(text) : {};
      } catch {
        return jsonResponse({ ok: false, error: "Invalid JSON request body." }, 400);
      }

      const mode = String(body.mode || "collect").trim();
      const digestWindow = String(body.digest_window || "auto").trim();
      const dryRun = Boolean(body.dry_run);

      try {
        const result = await dispatchGitHub(env, {
          eventType: mode,
          digestWindow,
          dryRun,
          triggeredBy: "cloudflare-worker-manual-http",
        });
        return jsonResponse({ ok: true, dispatched: result });
      } catch (err) {
        return jsonResponse({ ok: false, error: String(err?.message || err) }, 502);
      }
    }

    return jsonResponse({ ok: false, error: "Not found." }, 404);
  },
};
