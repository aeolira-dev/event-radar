// Optional zero-cost Cloudflare Workers Cron dispatcher for Event Radar.
//
// Why: GitHub Actions native `schedule:` crons on free/new public repositories can be
// delayed or silently dropped during peak load. Deploying this Worker on Cloudflare
// Workers Free Tier guarantees on-the-dot 15-minute `collect` and 08:30 / 20:30 UTC+8
// `digest` triggers via GitHub `repository_dispatch`.
//
// Cloudflare Worker Secrets / Variables (never hardcode in source):
//   - GITHUB_REPO : e.g. "your-org/event-radar"
//   - GITHUB_PAT  : Fine-grained PAT with `Contents: Read and write` (or `Actions: Read and write`) on GITHUB_REPO
//
// Cron Trigger to add in Cloudflare Dashboard -> Worker -> Settings -> Triggers:
//   - `*/15 * * * *`  (runs collect every 15 min; automatically switches to `both` at 00:30 & 12:30 UTC = 08:30 & 20:30 UTC+8)

export default {
  async scheduled(event, env, _ctx) {
    const repo = (env.GITHUB_REPO || "").trim();
    const token = (env.GITHUB_PAT || "").trim();
    if (!repo || !token) {
      throw new Error("Missing GITHUB_REPO or GITHUB_PAT environment variables.");
    }

    const now = new Date(event.scheduledTime || Date.now());
    const utcHour = now.getUTCHours();
    const utcMin = now.getUTCMinutes();
    const isDigestSlot = (utcHour === 0 || utcHour === 12) && utcMin >= 25 && utcMin <= 35;
    const eventType = isDigestSlot ? "both" : "collect";

    const resp = await fetch(`https://api.github.com/repos/${repo}/dispatches`, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "User-Agent": "event-radar-cf-cron/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        event_type: eventType,
        client_payload: {
          digest_window: isDigestSlot ? (utcHour === 0 ? "morning" : "evening") : "auto",
          triggered_by: "cloudflare-worker-cron",
        },
      }),
    });

    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(`GitHub dispatch failed (${resp.status}): ${text}`);
    }
  },
};
