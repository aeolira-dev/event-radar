/**
 * Generic, zero-secret Cloudflare Worker static mirror for Event Radar Pages.
 *
 * Designed for regions where direct access to `*.github.io` is intermittent:
 * - Proxies allowlisted static HTML & `api/v1` JSON/JSONL paths from an upstream
 *   GitHub Pages origin (`UPSTREAM_PAGES_BASE`), with automatic failover to
 *   `UPSTREAM_RAW_BASE` (`raw.githubusercontent.com/.../main/docs`).
 * - Caches valid responses at the Cloudflare edge (`caches.default`, default 180s)
 *   so updates propagate within ~3 minutes without hitting Pages monthly build caps.
 * - Zero hardcoded private domains or repository paths: configure via runtime vars.
 */

const SHORT_ROUTE_MAP = new Map([
  ["/", "/index.html"],
  ["/index", "/index.html"],
  ["/index/", "/index.html"],
  ["/news", "/news.html"],
  ["/news/", "/news.html"],
  ["/outlook", "/outlook.html"],
  ["/outlook/", "/outlook.html"],
  ["/dashboard", "/dashboard.html"],
  ["/dashboard/", "/dashboard.html"],
  ["/tracker", "/tracker.html"],
  ["/tracker/", "/tracker.html"],
  ["/chains", "/chains.html"],
  ["/chains/", "/chains.html"],
]);

const ALLOWED_PATH_RE =
  /^\/(?:(?:index|news|outlook|dashboard|tracker|chains)\.html|meta\.json|chains\/[A-Za-z0-9_-]+\.html|api\/v1\/(?:manifest|latest|chains|pit_eval|ai_judgment|pre_open_forecast)\.json|api\/v1\/daily\/\d{4}-\d{2}-\d{2}\.json|api\/v1\/events_pit\/\d{4}-\d{2}\.jsonl)$/;

export function normalizeMirrorPath(rawPathname) {
  let pathname = String(rawPathname || "/").trim();
  try {
    pathname = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  if (!pathname.startsWith("/")) {
    pathname = "/" + pathname;
  }
  if (pathname.includes("..") || pathname.includes("\\") || pathname.includes("\0")) {
    return null;
  }
  if (SHORT_ROUTE_MAP.has(pathname)) {
    pathname = SHORT_ROUTE_MAP.get(pathname);
  }
  if (!ALLOWED_PATH_RE.test(pathname)) {
    return null;
  }
  return pathname;
}

export function inferContentType(pathname) {
  if (pathname.endsWith(".html")) return "text/html; charset=utf-8";
  if (pathname.endsWith(".json")) return "application/json; charset=utf-8";
  if (pathname.endsWith(".jsonl")) return "application/x-ndjson; charset=utf-8";
  return "application/octet-stream";
}

function trimTrailingSlash(url) {
  return String(url || "").trim().replace(/\/+$/, "");
}

function parseCacheTtl(env) {
  const raw = Number(env && env.CACHE_TTL_SEC);
  if (Number.isFinite(raw) && raw >= 30 && raw <= 3600) {
    return Math.floor(raw);
  }
  return 180;
}

async function fetchUpstream(url, timeoutMs = 12000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, {
      method: "GET",
      redirect: "follow",
      signal: controller.signal,
      headers: {
        "User-Agent": "event-radar-site-mirror/1.0",
        "Accept": "text/html,application/json,text/plain,*/*",
      },
    });
  } finally {
    clearTimeout(timer);
  }
}

export default {
  async fetch(request, env, ctx) {
    const method = (request.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD") {
      return new Response("Method Not Allowed", {
        status: 405,
        headers: { Allow: "GET, HEAD" },
      });
    }

    const reqUrl = new URL(request.url);
    const pagesBase = trimTrailingSlash(env && env.UPSTREAM_PAGES_BASE);
    const rawBase = trimTrailingSlash(env && env.UPSTREAM_RAW_BASE);
    const ttlSec = parseCacheTtl(env);

    if (reqUrl.pathname === "/health") {
      return new Response(
        JSON.stringify(
          {
            ok: Boolean(pagesBase || rawBase),
            service: "event-radar-site-mirror",
            configured: {
              upstream_pages_base: Boolean(pagesBase),
              upstream_raw_base: Boolean(rawBase),
            },
            cache_ttl_sec: ttlSec,
          },
          null,
          2,
        ),
        {
          status: 200,
          headers: {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
          },
        },
      );
    }

    if (reqUrl.pathname === "/robots.txt") {
      return new Response("User-agent: *\nAllow: /\n", {
        status: 200,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      });
    }

    if (!pagesBase && !rawBase) {
      return new Response(
        "Mirror upstream is not configured. Set UPSTREAM_PAGES_BASE or UPSTREAM_RAW_BASE.",
        { status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" } },
      );
    }

    const cleanPath = normalizeMirrorPath(reqUrl.pathname);
    if (!cleanPath) {
      return new Response("Not Found", {
        status: 404,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      });
    }

    const cache = typeof caches !== "undefined" ? caches.default : null;
    const cacheKey = new Request(reqUrl.origin + cleanPath, { method: "GET" });
    const bypassCache = reqUrl.searchParams.get("nocache") === "1";

    if (cache && !bypassCache) {
      const cached = await cache.match(cacheKey);
      if (cached) {
        if (method === "HEAD") {
          return new Response(null, { status: cached.status, headers: cached.headers });
        }
        return cached;
      }
    }

    const upstreams = [];
    if (pagesBase) upstreams.push({ tag: "pages", url: pagesBase + cleanPath });
    if (rawBase) upstreams.push({ tag: "raw", url: rawBase + cleanPath });

    let upstreamResp = null;
    let sourceTag = "";
    for (const candidate of upstreams) {
      try {
        const resp = await fetchUpstream(candidate.url);
        if (resp.ok) {
          upstreamResp = resp;
          sourceTag = candidate.tag;
          break;
        }
        // Drain body cleanly when falling back to next upstream
        try {
          await resp.body?.cancel();
        } catch {}
      } catch {
        // Try next upstream on timeout or network error
      }
    }

    if (!upstreamResp) {
      return new Response("Upstream temporarily unavailable. Please retry shortly.", {
        status: 502,
        headers: {
          "Content-Type": "text/plain; charset=utf-8",
          "Cache-Control": "no-store",
        },
      });
    }

    const headers = new Headers();
    headers.set("Content-Type", inferContentType(cleanPath));
    headers.set(
      "Cache-Control",
      `public, max-age=${Math.min(120, ttlSec)}, s-maxage=${ttlSec}, stale-while-revalidate=600`,
    );
    headers.set("X-Content-Type-Options", "nosniff");
    headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
    headers.set("X-Mirror-Source", sourceTag);
    if (cleanPath.startsWith("/api/v1/")) {
      headers.set("Access-Control-Allow-Origin", "*");
    }

    const response = new Response(upstreamResp.body, {
      status: 200,
      headers,
    });

    if (cache && !bypassCache) {
      const toCache = response.clone();
      if (ctx && typeof ctx.waitUntil === "function") {
        ctx.waitUntil(cache.put(cacheKey, toCache));
      } else {
        await cache.put(cacheKey, toCache);
      }
    }

    if (method === "HEAD") {
      try {
        await response.body?.cancel();
      } catch {}
      return new Response(null, { status: 200, headers });
    }
    return response;
  },
};
