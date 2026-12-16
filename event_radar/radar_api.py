"""Pure-stdlib read-only client & query layer over standardized `api/v1/` exports.

Resolution order (strictly zero side effects, zero write access):
1. Local explicit `api_dir` (`EVENT_RADAR_API_DIR` / `--api-dir`), if the requested file exists.
2. Local archive derived export (`<data_dir>/views/api/v1` or `<data_dir>/docs/api/v1`), if present.
3. Public static HTTPS base URL (`EVENT_RADAR_API_BASE_URL` / `--api-base-url`) via pure-stdlib
   `urllib.request` with short in-memory TTL cache.

Powers the 9 standardized read-only MCP tools (`radar_*`):
- `radar_get_pre_open_brief`
- `radar_get_snapshot`
- `radar_get_industry_heat`
- `radar_query_chains`
- `radar_screen_portfolio_risk`
- `radar_query_events_pit`
- `radar_get_pit_stats`
- `radar_get_ai_judgment`
- `radar_get_pre_open_forecast`
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from event_radar.api_export import (
    API_SCHEMA_VERSION,
    build_chains_api_payload,
    normalize_security_symbol,
)
from event_radar.config import SectorMap
from event_radar.models import parse_iso_utc8

RemoteFetchFn = Callable[[str, int], bytes]


def _default_remote_fetch(url: str, timeout_sec: int = 12) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "event-radar-mcp/0.1 (+https://github.com/aeolira-dev/event-radar)",
            "Accept": "application/json, text/plain, */*",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:  # noqa: S310
        return resp.read()


def _validate_rel_path(rel_path: str) -> str:
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned or ".." in Path(cleaned).parts:
        raise ValueError(f"Unsafe relative api/v1 path: {rel_path!r}")
    return cleaned


def _iter_year_months(start_d: date, end_d: date) -> list[str]:
    if end_d < start_d:
        return []
    out: list[str] = []
    y, m = start_d.year, start_d.month
    while (y, m) <= (end_d.year, end_d.month):
        out.append(f"{y:04d}-{m:02d}")
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return out


def _parse_pit_cutoff(as_of_cutoff: str) -> datetime:
    s = str(as_of_cutoff or "").strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return parse_iso_utc8(f"{s}T23:59:59+08:00")
    return parse_iso_utc8(s)


class RadarApiReader:
    """Thin read-only accessor for `api/v1/` JSON/JSONL contracts (local-first, static URL fallback)."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        api_dir: Path | None = None,
        api_base_url: str | None = None,
        remote_fetch: RemoteFetchFn | None = None,
        cache_ttl_sec: int = 120,
        timeout_sec: int = 12,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.api_dir = Path(api_dir) if api_dir is not None else None
        self.api_base_url = self._normalize_base_url(api_base_url)
        self._remote_fetch: RemoteFetchFn = remote_fetch or _default_remote_fetch
        self._cache_ttl_sec = max(0, int(cache_ttl_sec))
        self._timeout_sec = max(2, int(timeout_sec))
        self._remote_cache: dict[str, tuple[float, bytes]] = {}
        self._sector_map: SectorMap | None = None

    @staticmethod
    def _normalize_base_url(raw: str | None) -> str | None:
        s = str(raw or "").strip().rstrip("/")
        if not s:
            return None
        if not s.startswith(("http://", "https://")):
            raise ValueError(f"api_base_url must start with http:// or https://, got {raw!r}")
        if not s.endswith("/api/v1"):
            s = f"{s}/api/v1"
        return s

    def _candidate_local_roots(self) -> list[tuple[Path, str]]:
        roots: list[tuple[Path, str]] = []
        if self.api_dir is not None:
            roots.append((self.api_dir, "local_api_dir"))
            if not (self.api_dir.name == "v1" and self.api_dir.parent.name == "api"):
                roots.append((self.api_dir / "api" / "v1", "local_api_dir"))
        if self.data_dir is not None:
            roots.append((self.data_dir / "views" / "api" / "v1", "local_data_dir"))
            roots.append((self.data_dir / "docs" / "api" / "v1", "local_data_dir"))
        return roots

    def _get_sector_map(self) -> SectorMap:
        if self._sector_map is None:
            self._sector_map = SectorMap.load()
        return self._sector_map

    def read_text(self, rel_path: str) -> tuple[str, str]:
        """Read UTF-8 file text from local priority roots or remote static URL fallback.

        Returns `(content_text, source_tag)`.
        """
        rel = _validate_rel_path(rel_path)
        for root, tag in self._candidate_local_roots():
            target = root / rel
            if target.is_file():
                return target.read_text(encoding="utf-8"), tag

        if self.api_base_url:
            url = f"{self.api_base_url}/{rel}"
            now_mono = time.monotonic()
            cached = self._remote_cache.get(url)
            if cached is not None and (now_mono - cached[0]) <= self._cache_ttl_sec:
                return cached[1].decode("utf-8"), "remote_static_url"
            try:
                raw = self._remote_fetch(url, self._timeout_sec)
            except urllib.error.HTTPError as exc:
                raise FileNotFoundError(f"Remote api/v1 resource not found ({exc.code}): {rel}") from exc
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"Failed fetching remote api/v1 resource {rel}: {exc}") from exc
            self._remote_cache[url] = (now_mono, raw)
            return raw.decode("utf-8"), "remote_static_url"

        raise FileNotFoundError(
            f"api/v1 resource {rel!r} not found locally and no EVENT_RADAR_API_BASE_URL configured. "
            "Run `python3 -m event_radar export-api --data-dir <dir>` or configure --api-dir / --api-base-url."
        )

    def read_json(self, rel_path: str) -> tuple[dict[str, Any], str]:
        txt, src = self.read_text(rel_path)
        data = json.loads(txt)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {rel_path}")
        return data, src

    def read_jsonl(self, rel_path: str) -> tuple[list[dict[str, Any]], str]:
        txt, src = self.read_text(rel_path)
        rows: list[dict[str, Any]] = []
        for line in txt.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                rows.append(obj)
        return rows, src

    def _load_daily(self, target_date: str | None = None) -> tuple[dict[str, Any], str]:
        if target_date:
            d_clean = str(target_date).strip()
            # Validate YYYY-MM-DD strictly
            date.fromisoformat(d_clean)
            return self.read_json(f"daily/{d_clean}.json")
        return self.read_json("latest.json")

    def _load_chains(self) -> tuple[dict[str, Any], str]:
        try:
            return self.read_json("chains.json")
        except FileNotFoundError:
            # Pure rules fallback when static chains.json hasn't been exported yet
            return build_chains_api_payload(sector_map=self._get_sector_map()), "local_rules_fallback"

    # =========================================================================
    # 9 Standardized Read-Only MCP Query Implementations (`radar_*`)
    # =========================================================================

    def get_snapshot(
        self,
        *,
        date_str: str | None = None,
        include_calendar: bool = True,
    ) -> dict[str, Any]:
        """1. `radar_get_snapshot`: overseas risk gate, weather, summary, 7 macro sectors & 7d calendar."""
        daily, src = self._load_daily(date_str)
        out: dict[str, Any] = {
            "schema_version": daily.get("schema_version", API_SCHEMA_VERSION),
            "data_source": src,
            "as_of_date": daily.get("as_of_date"),
            "generated_at": daily.get("generated_at"),
            "session_phase": daily.get("session_phase"),
            "market_weather": daily.get("market_weather"),
            "summary_text": daily.get("summary_text"),
            "data_notes": daily.get("data_notes") or [],
            "overseas_risk_gate": daily.get("overseas_risk_gate"),
            "macro_sectors": daily.get("macro_sectors") or [],
            "risk_alerts_count": len(daily.get("risk_alerts") or []),
            "top_risk_alerts": (daily.get("risk_alerts") or [])[:5],
        }
        if include_calendar:
            out["upcoming_calendar_7d"] = daily.get("upcoming_calendar_7d") or []
        return out

    def get_industry_heat(
        self,
        *,
        date_str: str | None = None,
        sort_by: str = "divergence_abs",
        top_n: int = 10,
        compact: bool = True,
    ) -> dict[str, Any]:
        """2. `radar_get_industry_heat`: SW industries ranked by divergence/heat/sentiment/ETF return."""
        daily, src = self._load_daily(date_str)
        rows = list(daily.get("sw_industries") or [])
        key_norm = str(sort_by or "divergence_abs").strip().lower()
        eff_top_n = max(1, min(31, int(top_n if top_n is not None else 10)))

        def _sort_key(r: dict[str, Any]) -> tuple[int, float, str]:
            name = str(r.get("sw_name") or "")
            if key_norm in ("divergence_abs", "divergence"):
                v = r.get("divergence_score")
                return (0, -abs(float(v)), name) if v is not None else (1, 0.0, name)
            if key_norm == "divergence_desc":
                v = r.get("divergence_score")
                return (0, -float(v), name) if v is not None else (1, 0.0, name)
            if key_norm == "divergence_asc":
                v = r.get("divergence_score")
                return (0, float(v), name) if v is not None else (1, 0.0, name)
            if key_norm in ("heat", "news_heat_mult"):
                v = r.get("news_heat_mult")
                return (0, -float(v), name) if v is not None else (1, 0.0, name)
            if key_norm in ("sentiment", "sentiment_score"):
                v = r.get("sentiment_score")
                return (0, -float(v), name) if v is not None else (1, 0.0, name)
            if key_norm in ("etf_pct_chg", "etf"):
                v = r.get("etf_pct_chg")
                return (0, -float(v), name) if v is not None else (1, 0.0, name)
            if key_norm == "event_count":
                return (0, -float(r.get("event_count") or 0), name)
            raise ValueError(
                f"Unsupported sort_by={sort_by!r}; choose from "
                "divergence_abs, divergence_desc, divergence_asc, heat, sentiment, etf_pct_chg, event_count"
            )

        rows.sort(key=_sort_key)
        selected = rows[:eff_top_n]

        if compact:
            out_rows: list[dict[str, Any]] = []
            for r in selected:
                titles: list[str] = []
                for ev in (r.get("top_events") or []):
                    if not isinstance(ev, dict):
                        continue
                    t = str(ev.get("title") or ev.get("summary") or "").strip()
                    if t:
                        titles.append(t[:72] + ("…" if len(t) > 72 else ""))
                    if len(titles) >= 2:
                        break
                entry: dict[str, Any] = {
                    "sw_name": r.get("sw_name"),
                    "sw_code": r.get("sw_code"),
                    "etf_symbol": r.get("etf_symbol"),
                    "etf_name": r.get("etf_name"),
                    "etf_pct_chg": r.get("etf_pct_chg"),
                    "heat_multiplier": r.get("news_heat_mult"),
                    "sentiment": r.get("sentiment_score"),
                    "divergence": r.get("divergence_score"),
                    "event_count": r.get("event_count", 0),
                    "top_titles": titles,
                }
                if r.get("missing_reason"):
                    entry["missing_reason"] = r.get("missing_reason")
                out_rows.append(entry)
        else:
            out_rows = selected

        return {
            "schema_version": daily.get("schema_version", API_SCHEMA_VERSION),
            "data_source": src,
            "as_of_date": daily.get("as_of_date"),
            "sort_by": key_norm,
            "top_n": eff_top_n,
            "compact": bool(compact),
            "total_industry_count": len(rows),
            "industry_count": len(out_rows),
            "industries": out_rows,
        }

    def query_chains(
        self,
        *,
        symbol: str | None = None,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        """3. `radar_query_chains`: O(1) reverse lookup by symbol or full chain structure by chain_id."""
        data, src = self._load_chains()
        if symbol:
            norm_sym, mkt = normalize_security_symbol(symbol)
            s2c = data.get("symbol_to_chains") or {}
            links = list(s2c.get(norm_sym) or []) if norm_sym else []
            return {
                "schema_version": data.get("schema_version", API_SCHEMA_VERSION),
                "data_source": src,
                "query_symbol": symbol,
                "normalized_symbol": norm_sym or None,
                "market": mkt or None,
                "matched_count": len(links),
                "memberships": links,
                "missing_reason": None if links else ("unrecognized_symbol" if not norm_sym else "symbol_not_in_chains"),
            }

        chains = list(data.get("chains") or [])
        if chain_id:
            cid = str(chain_id).strip()
            matched = next((c for c in chains if str(c.get("chain_id")) == cid), None)
            if matched is None:
                return {
                    "schema_version": data.get("schema_version", API_SCHEMA_VERSION),
                    "data_source": src,
                    "chain_id": cid,
                    "chain": None,
                    "available_chain_ids": [c.get("chain_id") for c in chains],
                    "missing_reason": "chain_id_not_found",
                }
            return {
                "schema_version": data.get("schema_version", API_SCHEMA_VERSION),
                "data_source": src,
                "chain_id": cid,
                "chain": matched,
                "missing_reason": None,
            }

        summary = [
            {
                "chain_id": c.get("chain_id"),
                "name": c.get("name"),
                "short_name": c.get("short_name"),
                "category": c.get("category"),
                "parent_sectors": c.get("parent_sectors") or [],
                "etfs": c.get("etfs") or [],
                "stage_count": len(c.get("stages") or []),
                "node_count": sum(len(st.get("nodes") or []) for st in (c.get("stages") or [])),
            }
            for c in chains
        ]
        return {
            "schema_version": data.get("schema_version", API_SCHEMA_VERSION),
            "data_source": src,
            "chain_count": len(summary),
            "symbol_count": len(data.get("symbol_to_chains") or {}),
            "chains": summary,
        }

    def query_events_pit(
        self,
        *,
        start_date: str,
        end_date: str,
        as_of_cutoff: str | None = None,
        symbol: str | None = None,
        industry: str | None = None,
        chain_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """5. `radar_query_events_pit`: strict PIT event retrieval enforcing `captured_at <= as_of_cutoff`."""
        start_d = date.fromisoformat(str(start_date).strip())
        end_d = date.fromisoformat(str(end_date).strip())
        if end_d < start_d:
            raise ValueError(f"end_date ({end_date}) must be >= start_date ({start_date})")

        cutoff_dt: datetime | None = _parse_pit_cutoff(as_of_cutoff) if as_of_cutoff else None
        effective_end_d = end_d
        pit_clamped = False
        if cutoff_dt is not None:
            cutoff_day = cutoff_dt.date()
            if effective_end_d > cutoff_day:
                effective_end_d = cutoff_day
                pit_clamped = True

        norm_sym: str | None = None
        if symbol:
            ns, _ = normalize_security_symbol(symbol)
            norm_sym = ns or str(symbol).strip().upper()
        ind_q = str(industry or "").strip()
        chain_q = str(chain_id or "").strip()
        max_rows = max(1, min(500, int(limit or 50)))

        months = _iter_year_months(start_d, effective_end_d)
        start_s = start_d.isoformat()
        end_s = effective_end_d.isoformat()

        matched: list[dict[str, Any]] = []
        sources_used: set[str] = set()
        missing_months: list[str] = []

        for ym in months:
            try:
                rows, src = self.read_jsonl(f"events_pit/{ym}.jsonl")
                sources_used.add(src)
            except FileNotFoundError:
                missing_months.append(ym)
                continue
            for row in rows:
                cap_iso = str(row.get("captured_at") or "")
                cap_day = cap_iso[:10]
                if not cap_day or cap_day < start_s or cap_day > end_s:
                    continue
                if cutoff_dt is not None:
                    try:
                        if parse_iso_utc8(cap_iso) > cutoff_dt:
                            continue
                    except ValueError:
                        continue
                if norm_sym and norm_sym not in (row.get("symbols") or []):
                    continue
                if ind_q and ind_q not in (row.get("industries") or []):
                    continue
                if chain_q and chain_q not in (row.get("chains") or []):
                    continue
                matched.append(row)

        # Sort newest captured_at first, cap at limit
        matched.sort(key=lambda r: (str(r.get("captured_at") or ""), str(r.get("event_id") or "")), reverse=True)
        total_matched = len(matched)
        returned = matched[:max_rows]

        return {
            "schema_version": API_SCHEMA_VERSION,
            "data_source": sorted(sources_used)[0] if sources_used else None,
            "start_date": start_s,
            "end_date": end_s,
            "as_of_cutoff": cutoff_dt.isoformat() if cutoff_dt is not None else None,
            "pit_clamped": pit_clamped,
            "pit_rule": "strictly filtered by L0.captured_at <= as_of_cutoff (zero lookahead)",
            "filters": {
                "symbol": norm_sym,
                "industry": ind_q or None,
                "chain_id": chain_q or None,
            },
            "total_matched": total_matched,
            "returned_count": len(returned),
            "missing_months": missing_months,
            "events": returned,
        }

    def screen_portfolio_risk(
        self,
        *,
        symbols: list[str],
        date_str: str | None = None,
        lookback_days: int = 7,
        compact: bool = False,
    ) -> dict[str, Any]:
        """4. `radar_screen_portfolio_risk`: hidden chain crowding + N-day negative/shock screen + macro gate."""
        if not symbols:
            raise ValueError("symbols must be a non-empty list of security codes")

        smap = self._get_sector_map()
        chains_data, chains_src = self._load_chains()
        s2c = chains_data.get("symbol_to_chains") or {}

        normalized: list[str] = []
        seen_norm: set[str] = set()
        invalid_inputs: list[str] = []
        per_symbol_info: dict[str, dict[str, Any]] = {}
        sw_buckets: dict[str, list[str]] = defaultdict(list)
        chain_buckets: dict[str, dict[str, Any]] = {}

        for raw in symbols:
            sym, mkt = normalize_security_symbol(raw)
            if not sym:
                invalid_inputs.append(str(raw))
                continue
            if sym in seen_norm:
                continue
            seen_norm.add(sym)
            normalized.append(sym)

            sw_sec = smap.lookup_stock_sector(sym) if mkt == "CN" else None
            if sw_sec:
                sw_buckets[sw_sec].append(sym)
            links = list(s2c.get(sym) or [])
            per_symbol_info[sym] = {
                "symbol": sym,
                "market": mkt,
                "sw_industry": sw_sec,
                "chains": links,
            }
            seen_cids_for_sym: set[str] = set()
            for lk in links:
                cid = str(lk.get("chain_id") or "")
                if not cid or cid in seen_cids_for_sym:
                    continue
                seen_cids_for_sym.add(cid)
                cb = chain_buckets.setdefault(
                    cid,
                    {
                        "chain_id": cid,
                        "chain_name": str(lk.get("chain_name") or cid),
                        "symbols": [],
                        "sw_industries": set(),
                        "nodes": [],
                    },
                )
                cb["symbols"].append(sym)
                if sw_sec:
                    cb["sw_industries"].add(sw_sec)
                cb["nodes"].append(
                    {
                        "symbol": sym,
                        "company_name": lk.get("company_name"),
                        "stage_name": lk.get("stage_name"),
                        "node_name": lk.get("node_name"),
                    }
                )

        n_valid = max(1, len(normalized))
        chain_exposure: list[dict[str, Any]] = []
        hidden_crowding_warnings: list[dict[str, Any]] = []

        for cid, cb in sorted(chain_buckets.items(), key=lambda kv: (-len(kv[1]["symbols"]), kv[0])):
            cnt = len(cb["symbols"])
            share_pct = round(100.0 * cnt / n_valid, 1)
            sw_list = sorted(cb["sw_industries"])
            entry = {
                "chain_id": cid,
                "chain_name": cb["chain_name"],
                "symbol_count": cnt,
                "portfolio_share_pct": share_pct,
                "symbols": cb["symbols"],
                "distinct_sw_industries": sw_list,
                "cross_sw_hidden_crowding": cnt >= 2 and len(sw_list) >= 2,
                "nodes": cb["nodes"],
            }
            chain_exposure.append(entry)
            if cnt >= 2 and (len(sw_list) >= 2 or share_pct >= 35.0):
                hidden_crowding_warnings.append(
                    {
                        "chain_id": cid,
                        "chain_name": cb["chain_name"],
                        "symbol_count": cnt,
                        "portfolio_share_pct": share_pct,
                        "distinct_sw_industries": sw_list,
                        "symbols": cb["symbols"],
                        "warning": (
                            f"隐性产业链集中：{cnt}/{len(normalized)} 只标的（{share_pct}%）虽横跨 "
                            f"{'、'.join(sw_list)} 等 {len(sw_list)} 个申万行业，但底层均暴露于「{cb['chain_name']}」"
                            if len(sw_list) >= 2
                            else f"单链集中提示：{cnt}/{len(normalized)} 只标的（{share_pct}%）集中暴露于「{cb['chain_name']}」"
                        ),
                    }
                )

        # Load daily snapshot (for overseas risk gate, 7d calendar, and risk_alerts)
        daily: dict[str, Any] = {}
        daily_src: str | None = None
        try:
            daily, daily_src = self._load_daily(date_str)
        except FileNotFoundError:
            daily = {}

        as_of_date = str(daily.get("as_of_date") or date_str or date.today().isoformat())
        lb_days = max(1, min(60, int(lookback_days or 7)))
        end_d = date.fromisoformat(as_of_date)
        start_d = end_d - timedelta(days=lb_days - 1)

        # Scan strict PIT events over [start_d, end_d] for direct stock risk & chain spillover risk
        pit_res = self.query_events_pit(
            start_date=start_d.isoformat(),
            end_date=end_d.isoformat(),
            as_of_cutoff=f"{as_of_date}T23:59:59+08:00",
            limit=500,
        )
        sym_set = set(normalized)
        exposed_chain_ids = set(chain_buckets.keys())

        direct_risks: list[dict[str, Any]] = []
        chain_spillover_risks: list[dict[str, Any]] = []
        seen_eids: set[str] = set()

        def _is_risk_or_shock(ev: dict[str, Any]) -> bool:
            pol = str(ev.get("fact_polarity") or "")
            et = str(ev.get("event_type") or "")
            return et == "risk_negative" or pol == "negative" or (bool(ev.get("is_unexpected")) and pol in ("negative", "mixed"))

        # Check both daily.risk_alerts and monthly events_pit
        for alert in daily.get("risk_alerts") or []:
            eid = str(alert.get("event_id") or "")
            if not eid or eid in seen_eids:
                continue
            a_syms = [s for s in (alert.get("symbols") or []) if s in sym_set]
            a_chains = [c for c in (alert.get("chains") or []) if c in exposed_chain_ids]
            if a_syms:
                seen_eids.add(eid)
                direct_risks.append({**alert, "matched_symbols": a_syms, "match_scope": "direct_symbol"})
            elif a_chains and _is_risk_or_shock(alert):
                seen_eids.add(eid)
                chain_spillover_risks.append({**alert, "matched_chains": a_chains, "match_scope": "chain_spillover"})

        for ev in pit_res.get("events") or []:
            eid = str(ev.get("event_id") or "")
            if not eid or eid in seen_eids or not _is_risk_or_shock(ev):
                continue
            e_syms = [s for s in (ev.get("symbols") or []) if s in sym_set]
            e_chains = [c for c in (ev.get("chains") or []) if c in exposed_chain_ids]
            if e_syms:
                seen_eids.add(eid)
                direct_risks.append({**ev, "matched_symbols": e_syms, "match_scope": "direct_symbol"})
            elif e_chains and (ev.get("event_type") == "risk_negative" or ev.get("confirmation_level") == "official" or ev.get("magnitude_tier") in ("blockbuster", "significant")):
                seen_eids.add(eid)
                chain_spillover_risks.append({**ev, "matched_chains": e_chains, "match_scope": "chain_spillover"})

        direct_risks.sort(key=lambda x: (1 if x.get("confirmation_level") == "official" else 0, str(x.get("captured_at") or "")), reverse=True)
        chain_spillover_risks.sort(key=lambda x: str(x.get("captured_at") or ""), reverse=True)

        cal_all = list(daily.get("upcoming_calendar_7d") or [])
        cal_high = [c for c in cal_all if c.get("importance") == "high"]

        def _compact_direct_risk(ev: dict[str, Any]) -> dict[str, Any]:
            return {
                "event_id": ev.get("event_id"),
                "title": ev.get("title") or ev.get("summary") or "",
                "event_type": ev.get("event_type"),
                "confirmation_level": ev.get("confirmation_level"),
                "published_at": ev.get("published_at"),
                "captured_at": ev.get("captured_at"),
                "matched_symbols": list(ev.get("matched_symbols") or []),
            }

        def _compact_spillover_risk(ev: dict[str, Any]) -> dict[str, Any]:
            return {
                "event_id": ev.get("event_id"),
                "title": ev.get("title") or ev.get("summary") or "",
                "event_type": ev.get("event_type"),
                "confirmation_level": ev.get("confirmation_level"),
                "published_at": ev.get("published_at"),
                "captured_at": ev.get("captured_at"),
                "matched_chains": list(ev.get("matched_chains") or []),
            }

        direct_out = (
            [_compact_direct_risk(e) for e in direct_risks[:25]]
            if compact
            else direct_risks[:25]
        )
        spillover_out = (
            [_compact_spillover_risk(e) for e in chain_spillover_risks[:15]]
            if compact
            else chain_spillover_risks[:15]
        )

        return {
            "schema_version": API_SCHEMA_VERSION,
            "data_source": daily_src or chains_src,
            "as_of_date": as_of_date,
            "lookback_days": lb_days,
            "compact": bool(compact),
            "input_count": len(symbols),
            "normalized_symbols": normalized,
            "invalid_inputs": invalid_inputs,
            "unmapped_symbols": [s for s in normalized if not per_symbol_info[s]["chains"]],
            "sw_industry_distribution": {k: sorted(v) for k, v in sorted(sw_buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))},
            "chain_concentration": {
                "exposed_chain_count": len(chain_exposure),
                "hidden_crowding_warnings": hidden_crowding_warnings,
                "chains": chain_exposure,
            },
            "risk_screening": {
                "direct_risk_count": len(direct_risks),
                "chain_spillover_risk_count": len(chain_spillover_risks),
                "direct_risk_events": direct_out,
                "chain_spillover_risks": spillover_out,
            },
            "overseas_risk_gate": daily.get("overseas_risk_gate") or {"missing_reason": "daily_snapshot_unavailable"},
            "upcoming_high_importance_calendar_7d": cal_high,
            "upcoming_calendar_total_count": len(cal_all),
        }

    def get_pit_stats(self) -> dict[str, Any]:
        """6. `radar_get_pit_stats`: objective PIT empirical accuracy & return stats with anti-misuse notice."""
        data, src = self.read_json("pit_eval.json")
        out = dict(data)
        out["data_source"] = src
        out.setdefault(
            "anti_misuse_warning",
            "原始规则情绪与事件命中率统计仅作客观 PIT 研究与排雷参考，严禁直接作为追涨或个股买卖信号。",
        )
        return out

    def get_ai_judgment(self) -> dict[str, Any]:
        """7. `radar_get_ai_judgment`: latest scheduled deep AI research judgment snapshot (read-only)."""
        try:
            data, src = self.read_json("ai_judgment.json")
            out = dict(data)
            out["data_source"] = src
            return out
        except FileNotFoundError:
            if self.data_dir is not None:
                from event_radar.ai_judgment import load_cached_ai_judgment
                from event_radar.storage import JsonlArchiveStore

                cached = load_cached_ai_judgment(JsonlArchiveStore(data_dir=self.data_dir))
                if cached is not None:
                    return {
                        "schema_version": API_SCHEMA_VERSION,
                        "data_source": "local_views_fallback",
                        "available": True,
                        "missing_reason": None,
                        "judgment": cached,
                    }
            return {
                "schema_version": API_SCHEMA_VERSION,
                "data_source": "unavailable",
                "available": False,
                "missing_reason": "no_scheduled_ai_judgment_yet",
                "judgment": None,
            }

    @staticmethod
    def _compact_forecast_payload(
        fc: dict[str, Any],
        *,
        include_all_sw: bool = False,
    ) -> dict[str, Any]:
        """Slim `pre_open_forecast` to < 15 KB while retaining all core trading decision fields."""
        bm = fc.get("broad_market") or {}
        secs = fc.get("sectors") or {}
        oos = fc.get("oos_scorecard") or {}
        ledger = fc.get("live_ledger") or {}

        def _pack_index(r: dict[str, Any]) -> dict[str, Any]:
            gap = r.get("gap") or {}
            c2c = r.get("c2c") or {}
            o2c = r.get("o2c") or {}
            scen = r.get("intraday_scenario") or {}
            return {
                "key": r.get("key"),
                "name": r.get("name"),
                "stance_label": r.get("stance_label"),
                "gap": {
                    "pred_pct": gap.get("pred_pct"),
                    "prob_up_pct": gap.get("prob_up_pct"),
                    "direction": gap.get("direction"),
                    "confidence": gap.get("confidence"),
                },
                "c2c": {
                    "pred_pct": c2c.get("pred_pct"),
                    "prob_up_pct": c2c.get("prob_up_pct"),
                    "direction": c2c.get("direction"),
                    "confidence": c2c.get("confidence"),
                },
                "o2c": {
                    "pred_pct": o2c.get("pred_pct"),
                    "prob_up_pct": o2c.get("prob_up_pct"),
                },
                "intraday_scenario": {
                    "code": scen.get("code"),
                    "label": scen.get("label"),
                    "hint": scen.get("hint"),
                },
            }

        def _pack_sector_row(r: dict[str, Any], *, is_super: bool = False) -> dict[str, Any]:
            item: dict[str, Any] = {
                "name": r.get("name"),
                "etf_symbol": r.get("etf_symbol"),
                "rank": r.get("rank"),
                "gap_excess_pct": r.get("gap_excess_pct"),
                "o2c_excess_pct": r.get("o2c_excess_pct"),
                "c2c_excess_pct": r.get("c2c_excess_pct"),
                "fwd3_excess_pct": r.get("fwd3_excess_pct"),
                "signal_label": r.get("signal_label"),
                "resonance_label": r.get("resonance_label"),
            }
            if is_super:
                item["id"] = r.get("id")
                item["style"] = r.get("style")
                item["etf_name"] = r.get("etf_name")
                item["sentiment_index"] = r.get("sentiment_index")
                item["pre_5d_ret_pct"] = r.get("pre_5d_ret_pct")
                item["pos_60d_pct"] = r.get("pos_60d_pct")
                item["crowded_5d"] = bool(r.get("crowded_5d", False))
                item["gap_fade_warning"] = bool(r.get("gap_fade_warning", False))
            return item

        style_pref = bm.get("style_preference")
        style_out = (
            {"code": style_pref.get("code"), "label": style_pref.get("label")}
            if isinstance(style_pref, dict)
            else style_pref
        )

        compact_sectors: dict[str, Any] = {
            "super_sectors": [
                _pack_sector_row(r, is_super=True)
                for r in (secs.get("super_sectors") or [])
                if isinstance(r, dict)
            ],
            "top_bullish_sw": [
                _pack_sector_row(r)
                for r in (secs.get("top_bullish_sw") or [])[:5]
                if isinstance(r, dict)
            ],
            "top_caution_sw": [
                _pack_sector_row(r)
                for r in (secs.get("top_caution_sw") or [])[:5]
                if isinstance(r, dict)
            ],
        }
        if include_all_sw:
            compact_sectors["sw_sectors"] = [
                _pack_sector_row(r)
                for r in (secs.get("sw_sectors") or [])
                if isinstance(r, dict)
            ]

        # Core OOS summary metrics only (strip daily curves / verbose distributions)
        bm_oos_compact: dict[str, Any] = {}
        for idx_key, idx_stats in (oos.get("broad_market") or {}).items():
            if not isinstance(idx_stats, dict):
                continue
            g = idx_stats.get("gap") or {}
            c = idx_stats.get("c2c") or {}
            o = idx_stats.get("o2c") or {}
            bm_oos_compact[idx_key] = {
                "n": c.get("n") or g.get("n"),
                "gap_hit_pct": g.get("all_hit_pct"),
                "gap_hc_hit_pct": g.get("high_conf_hit_pct"),
                "c2c_hit_pct": c.get("all_hit_pct"),
                "c2c_hc_hit_pct": c.get("high_conf_hit_pct"),
                "o2c_hit_pct": o.get("all_hit_pct"),
            }

        sup_oos = oos.get("super_sectors") or {}
        sw_oos = oos.get("sw_sectors") or {}
        oos_compact: dict[str, Any] = {
            "broad_market": bm_oos_compact,
            "intraday_path": oos.get("intraday_path") or {},
            "super_sectors": {
                "n_days": (sup_oos.get("gap") or {}).get("n_days"),
                "gap_ic": (sup_oos.get("gap") or {}).get("rank_ic"),
                "o2c_ic": (sup_oos.get("o2c") or {}).get("rank_ic"),
                "c2c_ic": (sup_oos.get("c2c") or {}).get("rank_ic"),
                "o2c_ls_pct": (sup_oos.get("o2c") or {}).get("ls_spread_pct"),
                "top_beats_bot_pct": (sup_oos.get("gap") or {}).get("top_beats_bot_pct"),
            },
            "sw_sectors": {
                "n_days": (sw_oos.get("gap") or {}).get("n_days"),
                "gap_ic": (sw_oos.get("gap") or {}).get("rank_ic"),
                "o2c_ic": (sw_oos.get("o2c") or {}).get("rank_ic"),
                "c2c_ic": (sw_oos.get("c2c") or {}).get("rank_ic"),
                "fwd3_ic": (sw_oos.get("fwd3") or {}).get("rank_ic"),
                "o2c_ls_pct": (sw_oos.get("o2c") or {}).get("ls_spread_pct"),
            },
        }

        ledger_compact: dict[str, Any] = {
            "total_recorded": ledger.get("total_recorded", 0),
            "graded_count": ledger.get("graded_count", 0),
            "gap_hit_pct": ledger.get("gap_hit_pct"),
            "c2c_hit_pct": ledger.get("c2c_hit_pct"),
            "sector_ls_mean_pct": ledger.get("sector_ls_mean_pct"),
            "sector_win_pct": ledger.get("sector_win_pct"),
        }

        return {
            "schema_version": fc.get("schema_version"),
            "rules_version": fc.get("rules_version"),
            "generated_at": fc.get("generated_at"),
            "as_of_utc8": fc.get("as_of_utc8"),
            "target_trade_date": fc.get("target_trade_date"),
            "session_phase": fc.get("session_phase"),
            "session_badge": fc.get("session_badge"),
            "calibration_mode": fc.get("calibration_mode"),
            "china_adr_enabled": bool(fc.get("china_adr_enabled", False)),
            "train_days_available": fc.get("train_days_available"),
            "overnight_us_date": fc.get("overnight_us_date"),
            "cn_prev_date": fc.get("cn_prev_date"),
            "summary_zh": fc.get("summary_zh"),
            "a50_barometer": fc.get("a50_barometer"),
            "broad_market": {
                "primary_key": bm.get("primary_key", "CSI300"),
                "style_preference": style_out,
                "indices": [
                    _pack_index(r)
                    for r in (bm.get("indices") or [])
                    if isinstance(r, dict)
                ],
                "top_drivers": [
                    {
                        "label": d.get("label"),
                        "raw_pct": d.get("raw_pct"),
                        "contrib_pct": d.get("contrib_pct"),
                    }
                    for d in (bm.get("drivers") or [])[:4]
                    if isinstance(d, dict)
                ],
            },
            "sectors": compact_sectors,
            "oos_scorecard": oos_compact,
            "live_ledger": ledger_compact,
            "disclaimer": fc.get("disclaimer"),
        }

    def get_pre_open_forecast(
        self,
        *,
        include_all_sw: bool | None = None,
        compact: bool = True,
    ) -> dict[str, Any]:
        """8. `radar_get_pre_open_forecast`: strict PIT pre-open broad-market & sector rotation forecast (read-only)."""
        eff_include_all_sw = bool(include_all_sw) if include_all_sw is not None else (not compact)
        out: dict[str, Any] | None = None
        try:
            data, src = self.read_json("pre_open_forecast.json")
            out = dict(data)
            out["data_source"] = src
        except FileNotFoundError:
            if self.data_dir is not None:
                cached_path = self.data_dir / "views" / "pre_open_forecast.json"
                if cached_path.is_file():
                    try:
                        loaded = json.loads(cached_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and loaded.get("target_trade_date"):
                            out = {
                                "schema_version": API_SCHEMA_VERSION,
                                "data_source": "local_views_fallback",
                                "available": True,
                                "missing_reason": None,
                                "forecast": loaded,
                            }
                    except (OSError, ValueError):
                        out = None
        if out is None:
            return {
                "schema_version": API_SCHEMA_VERSION,
                "data_source": "unavailable",
                "available": False,
                "missing_reason": "no_pre_open_forecast_yet",
                "compact": bool(compact),
                "forecast": None,
            }
        out["compact"] = bool(compact)
        if isinstance(out.get("forecast"), dict):
            if compact:
                out["forecast"] = self._compact_forecast_payload(
                    out["forecast"],
                    include_all_sw=eff_include_all_sw,
                )
            elif not eff_include_all_sw:
                fc_copy = dict(out["forecast"])
                if isinstance(fc_copy.get("sectors"), dict):
                    sec_copy = dict(fc_copy["sectors"])
                    sec_copy.pop("sw_sectors", None)
                    fc_copy["sectors"] = sec_copy
                out["forecast"] = fc_copy
        return out

    def get_pre_open_brief(self) -> dict[str, Any]:
        """9. `radar_get_pre_open_brief`: ultra-compact (3-6 KB) pre-open brief from `api/v1/pre_open_brief.json`."""
        try:
            data, src = self.read_json("pre_open_brief.json")
            out = dict(data)
            out["data_source"] = src
            out.setdefault("available", True)
            out.setdefault("missing_reason", None)
            return out
        except FileNotFoundError:
            return {
                "schema_version": API_SCHEMA_VERSION,
                "data_source": "unavailable",
                "available": False,
                "missing_reason": "pre_open_brief_not_generated_yet",
                "meta": {
                    "schema_version": API_SCHEMA_VERSION,
                    "as_of_date": None,
                    "generated_at": None,
                    "us_market_closed": None,
                    "forecast_ready": False,
                    "ai_judgment_ready": False,
                    "forecast_generated_at": None,
                    "ai_judgment_generated_at": None,
                },
                "overseas_gate": None,
                "forecast_summary": None,
                "ai_pre_open_summary": None,
                "risk_and_divergence": None,
            }

