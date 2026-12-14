"""Base source adapter protocol, HTTP helper, and strict per-source failure isolation."""

from __future__ import annotations

import gzip
import logging
import time
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root
from event_radar.models import RawFeedItem, now_utc8_iso

logger = logging.getLogger(__name__)

HttpFetchFn = Callable[[str, dict[str, str], bytes | None, int], bytes]


def default_http_fetch(
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout_sec: int = 12,
) -> bytes:
    """Pure stdlib urllib.request HTTP GET/POST helper with transparent gzip decoding."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
            try:
                return gzip.decompress(raw)
            except OSError:
                return raw
        return raw


@dataclass(slots=True)
class SourceConfig:
    id: str
    type: str
    enabled: bool = True
    url: str = ""
    origin_market: str = "A_share"
    lang: str = "zh"
    timeout_sec: int = 12
    max_items: int = 30
    user_agent: str = "event-radar/0.1"
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SourceDiagnostics:
    source_id: str
    source_type: str
    status: str  # "ok" | "skipped" | "error"
    items_fetched: int = 0
    duration_ms: int = 0
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_type": self.source_type,
            "status": self.status,
            "items_fetched": self.items_fetched,
            "duration_ms": self.duration_ms,
            "message": self.message,
        }


class SourceSkippedError(RuntimeError):
    """Raised by optional adapters (e.g. missing API token) to indicate clean skip."""


class BaseSourceAdapter(ABC):
    """Abstract base class for every source adapter."""

    def __init__(
        self,
        config: SourceConfig,
        http_fetch: HttpFetchFn | None = None,
    ) -> None:
        self.config = config
        self.http_fetch: HttpFetchFn = http_fetch or default_http_fetch

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.config.user_agent,
            "Accept": "*/*",
        }
        if extra:
            headers.update(extra)
        return headers

    @abstractmethod
    def fetch(self) -> list[RawFeedItem]:
        """Fetch raw items from this source. Must respect self.config.timeout_sec."""


def load_source_configs(path: Path | None = None) -> list[SourceConfig]:
    """Load source registry from config/sources.toml plus optional config/sources.d/*.toml fragments.

    Fragments are only auto-included for the default registry (or when a sibling ``sources.d/``
    directory exists next to an explicitly passed file). Duplicate ids: the first definition wins.
    """
    target = path or (project_root() / "config" / "sources.toml")
    data = load_toml(target)
    defaults = data.get("defaults", {})
    default_timeout = int(defaults.get("timeout_sec", 12))
    default_max = int(defaults.get("max_items_per_source", 30))
    default_ua = str(defaults.get("user_agent", "event-radar/0.1"))

    raw_sources: list[dict[str, Any]] = list(data.get("sources", []))
    fragment_dir = target.parent / "sources.d"
    if fragment_dir.is_dir():
        for frag in sorted(fragment_dir.glob("*.toml")):
            raw_sources.extend(load_toml(frag).get("sources", []))

    known_keys = {"id", "type", "enabled", "url", "origin_market", "lang", "timeout_sec", "max_items", "user_agent"}
    configs: list[SourceConfig] = []
    seen_ids: set[str] = set()
    for raw in raw_sources:
        sid = str(raw["id"])
        if sid in seen_ids:
            logger.warning("Duplicate source id %s ignored", sid)
            continue
        seen_ids.add(sid)
        extra = {k: v for k, v in raw.items() if k not in known_keys}
        configs.append(
            SourceConfig(
                id=sid,
                type=str(raw["type"]),
                enabled=bool(raw.get("enabled", True)),
                url=str(raw.get("url", "")),
                origin_market=str(raw.get("origin_market", "A_share")),
                lang=str(raw.get("lang", "zh")),
                timeout_sec=int(raw.get("timeout_sec", default_timeout)),
                max_items=int(raw.get("max_items", default_max)),
                user_agent=str(raw.get("user_agent") or default_ua),
                extra=extra,
            )
        )
    return configs


# Lazily imported adapter registry: type -> "module:ClassName" (module under event_radar.sources).
ADAPTER_REGISTRY: dict[str, str] = {
    "rss": "rss:RssSourceAdapter",
    "cninfo": "cninfo:CninfoAnnouncementAdapter",
    "gov_cn_json": "gov_cn:GovCnPolicyAdapter",
    "html_list": "html_list:HtmlListAdapter",
    "miit_search": "miit_search:MiitSearchAdapter",
    "flash_eastmoney": "flash_news:EastmoneyFlashAdapter",
    "flash_sina": "flash_news:SinaFlashAdapter",
    "flash_cls": "flash_news:ClsFlashAdapter",
    "flash_wallstreetcn": "flash_news:WallstreetcnFlashAdapter",
    "sec_edgar": "sec_edgar:SecEdgarAdapter",
    "deepseek_search": "deepseek_search:DeepSeekSearchAdapter",
    "tushare_news": "tushare_news:TushareNewsAdapter",
}


def register_adapter(type_name: str, target: str) -> None:
    """Register an adapter type as ``module:ClassName`` relative to ``event_radar.sources``."""
    ADAPTER_REGISTRY[type_name] = target


def build_source_adapter(
    config: SourceConfig,
    http_fetch: HttpFetchFn | None = None,
) -> BaseSourceAdapter:
    """Factory mapping source config type to concrete adapter class (lazy import)."""
    import importlib

    target = ADAPTER_REGISTRY.get(config.type) or str(config.extra.get("adapter") or "")
    if not target:
        raise ValueError(f"Unknown source adapter type: {config.type!r}")
    module_name, _, class_name = target.partition(":")
    module = importlib.import_module(f"event_radar.sources.{module_name}")
    adapter_cls: type[BaseSourceAdapter] = getattr(module, class_name)
    return adapter_cls(config=config, http_fetch=http_fetch)


def outside_active_window(config: SourceConfig, now_dt: Any = None) -> str:
    """Return a skip reason if the source declares an active window and we are outside it.

    Supported optional keys (UTC+8): ``active_hours_utc8 = [16, 17, 18]`` and
    ``active_weekdays = [1, 2, 3, 4, 5]`` (ISO weekday, Monday = 1).
    """
    hours = config.extra.get("active_hours_utc8")
    weekdays = config.extra.get("active_weekdays")
    if not hours and not weekdays:
        return ""
    from event_radar.models import now_utc8

    now_v = now_dt or now_utc8()
    if weekdays and now_v.isoweekday() not in {int(d) for d in weekdays}:
        return f"outside active_weekdays (today={now_v.isoweekday()})"
    if hours and now_v.hour not in {int(h) for h in hours}:
        return f"outside active_hours_utc8 ({now_v.strftime('%H:%M')})"
    return ""


def collect_all_sources(
    adapters: Sequence[BaseSourceAdapter],
) -> tuple[list[RawFeedItem], list[SourceDiagnostics]]:
    """Fetch all enabled sources with strict per-source exception isolation."""
    all_items: list[RawFeedItem] = []
    diagnostics: list[SourceDiagnostics] = []

    for adapter in adapters:
        cfg = adapter.config
        if not cfg.enabled:
            diagnostics.append(
                SourceDiagnostics(
                    source_id=cfg.id,
                    source_type=cfg.type,
                    status="skipped",
                    message="disabled in config",
                )
            )
            continue

        window_reason = outside_active_window(cfg)
        if window_reason:
            diagnostics.append(
                SourceDiagnostics(
                    source_id=cfg.id,
                    source_type=cfg.type,
                    status="skipped",
                    message=window_reason,
                )
            )
            continue

        started = time.monotonic()
        try:
            items = adapter.fetch()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            capped = items[: cfg.max_items]
            all_items.extend(capped)
            diagnostics.append(
                SourceDiagnostics(
                    source_id=cfg.id,
                    source_type=cfg.type,
                    status="ok",
                    items_fetched=len(capped),
                    duration_ms=elapsed_ms,
                )
            )
        except SourceSkippedError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            diagnostics.append(
                SourceDiagnostics(
                    source_id=cfg.id,
                    source_type=cfg.type,
                    status="skipped",
                    duration_ms=elapsed_ms,
                    message=str(exc),
                )
            )
        except Exception as exc:  # noqa: BLE001 — strict source isolation by design
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.warning("Source %s failed cleanly: %s", cfg.id, exc)
            diagnostics.append(
                SourceDiagnostics(
                    source_id=cfg.id,
                    source_type=cfg.type,
                    status="error",
                    duration_ms=elapsed_ms,
                    message=f"{type(exc).__name__}: {exc}",
                )
            )

    return all_items, diagnostics


def offline_fixture_items() -> list[RawFeedItem]:
    """Deterministic offline sample events for smoke testing without network access."""
    ts = now_utc8_iso()
    return [
        RawFeedItem(
            source="rss:nvidia",
            url="https://nvidianews.nvidia.com/news/blackwell-ultra-launch?utm_source=x&ref=home",
            title="NVIDIA Unveils Unexpected Blackwell Ultra GB300 AI Rack Architecture Today",
            snippet="NVIDIA announces immediate production ramp of GB300 NVLink optical racks targeting 1.6T data center clusters with 50% throughput boost.",
            published_at=ts,
            lang="en",
            origin_market_hint="US_tech",
        ),
        RawFeedItem(
            source="rss:cnbc_tech",
            url="https://www.cnbc.com/2026/12/09/gta-6-release-after-13-years.html?spm=abc",
            title="Rockstar Games Set to Release Long-Awaited GTA 6 After 13 Years",
            snippet="Take-Two Interactive confirms GTA VI scheduled launch window after 13 years of anticipation.",
            published_at=ts,
            lang="en",
            origin_market_hint="US_tech",
        ),
        RawFeedItem(
            source="cninfo:announcements",
            url="https://www.cninfo.com.cn/new/disclosure/detail?stockCode=688981&announcementId=1001&ref=feed",
            title="中芯国际(688981.SH)签订重大晶圆代工供货合同，预计金额18.5亿元",
            snippet="公司公告称已签署大额先进制程晶圆供货协议，合同总金额约18.5亿元，占公司最近一年经审计营收的12%。",
            published_at=ts,
            lang="zh",
            origin_market_hint="A_share",
            media_urls=["https://static.cninfo.com.cn/finalpage/2026-12-09/1001.PDF"],
            metadata={"stock_code": "688981.SH", "stock_name": "中芯国际"},
        ),
        RawFeedItem(
            source="cninfo:announcements",
            url="https://www.cninfo.com.cn/new/disclosure/detail?stockCode=600519&announcementId=1002",
            title="示例公司(600519.SH)关于收到中国证监会立案告知书的公告",
            snippet="因涉嫌信息披露违法违规，中国证监会决定对公司立案调查。",
            published_at=ts,
            lang="zh",
            origin_market_hint="A_share",
            metadata={"stock_code": "600519.SH", "stock_name": "示例公司"},
        ),
        RawFeedItem(
            source="flash:eastmoney",
            url="https://finance.eastmoney.com/a/202612090001.html?utm_medium=share",
            title="12月9日财经早报：隔夜美股小幅震荡，机构观点汇总",
            snippet="每日财经早餐与券商晨会要闻回顾，免责声明仅供参考。",
            published_at=ts,
            lang="zh",
            origin_market_hint="A_share",
        ),
    ]
