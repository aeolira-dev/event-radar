"""Configuration loaders (stdlib tomllib + lightweight .env + sector map + runtime watchlist)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

_STOCK_CODE_RE = re.compile(r"^(?P<digits>\d{6})(?:\.(?P<exch>SH|SZ|BJ))?$", re.IGNORECASE)


@lru_cache(maxsize=1)
def project_root() -> Path:
    """Resolve repository root containing config/ and rules/."""
    package_parent = Path(__file__).resolve().parent.parent
    if (package_parent / "rules").is_dir() and (package_parent / "config").is_dir():
        return package_parent
    return Path.cwd()


def load_dotenv(path: Path | None = None) -> None:
    """Load simple KEY=VALUE lines from .env without overriding existing environment variables."""
    target = path or (project_root() / ".env")
    if not target.is_file():
        return
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def load_toml(path: Path) -> dict[str, Any]:
    """Load a UTF-8 TOML file using Python 3.11+ stdlib tomllib."""
    with path.open("rb") as fh:
        return tomllib.load(fh)


def normalize_ashare_code(raw: str) -> str:
    """Normalize A-share 6-digit code to standard exchange suffix (e.g. 600519.SH, 000001.SZ)."""
    cleaned = raw.strip().upper()
    m = _STOCK_CODE_RE.match(cleaned)
    if not m:
        return cleaned
    digits = m.group("digits")
    exch = m.group("exch")
    if exch:
        return f"{digits}.{exch.upper()}"
    if digits.startswith(("4", "8", "920")):
        return f"{digits}.BJ"
    if digits.startswith(("6", "5", "9")):
        return f"{digits}.SH"
    if digits.startswith(("0", "1", "2", "3")):
        return f"{digits}.SZ"
    return digits


def bare_six_digit(code: str) -> str:
    """Return 6-digit prefix if code is an A-share symbol, else uppercased string."""
    cleaned = code.strip().upper()
    if "." in cleaned:
        prefix = cleaned.split(".", 1)[0]
        if prefix.isdigit() and len(prefix) == 6:
            return prefix
    return cleaned


@dataclass(slots=True)
class WatchlistConfig:
    """Optional runtime watchlist for risk_negative alerts (never committed to public repos)."""

    codes: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)

    @property
    def is_configured(self) -> bool:
        return bool(self.codes or self.names)

    def matches(self, linked_targets: list[str], entities: list[str], title: str) -> list[str]:
        """Return matched watchlist items (codes or names)."""
        if not self.is_configured:
            return []
        hits: list[str] = []
        norm_targets = {normalize_ashare_code(t) for t in linked_targets}
        bare_targets = {bare_six_digit(t) for t in linked_targets}
        norm_entities = {e.strip().lower() for e in entities}
        lower_title = title.lower()

        for code in sorted(self.codes):
            norm_code = normalize_ashare_code(code)
            bare_code = bare_six_digit(code)
            if norm_code in norm_targets or bare_code in bare_targets or bare_code in title:
                hits.append(norm_code)

        for name in sorted(self.names):
            low_name = name.lower()
            if low_name in norm_entities or low_name in lower_title:
                hits.append(name)

        return hits

    @classmethod
    def load(cls, watchlist_file: Path | None = None, env_codes: str | None = None) -> WatchlistConfig:
        """Load optional watchlist from local TOML file and/or WATCHLIST_CODES env var."""
        codes: set[str] = set()
        names: set[str] = set()

        file_path = watchlist_file
        if file_path is None:
            env_path = os.environ.get("EVENT_RADAR_WATCHLIST_FILE", "").strip()
            if env_path:
                file_path = Path(env_path)

        if file_path is not None and file_path.is_file():
            data = load_toml(file_path)
            section = data.get("watchlist", data)
            for item in section.get("codes", []):
                if str(item).strip():
                    codes.add(normalize_ashare_code(str(item)))
            for item in section.get("names", []):
                if str(item).strip():
                    names.add(str(item).strip())

        raw_env = os.environ.get("WATCHLIST_CODES", "") if env_codes is None else env_codes
        for token in raw_env.split(","):
            tok = token.strip()
            if not tok:
                continue
            if _STOCK_CODE_RE.match(tok):
                codes.add(normalize_ashare_code(tok))
            else:
                names.add(tok)

        return cls(codes=codes, names=names)


@dataclass(slots=True)
class SectorDefinition:
    name: str
    etf_symbol: str
    index_symbol: str
    direct_keywords: tuple[str, ...]
    supply_chain_anchors: tuple[str, ...]
    theme_only_exclusions: tuple[str, ...]
    sw_code: str = ""
    etf_name: str = ""
    etf_is_proxy: bool = False

    @property
    def etf_display(self) -> str:
        """Human-readable official A-share ETF name + 6-digit code matching brokerage apps (THS/Eastmoney)."""
        if not self.etf_symbol:
            return "-"
        if not self.etf_name:
            return self.etf_symbol
        suffix = "(代理)" if self.etf_is_proxy else ""
        return f"{self.etf_name}{suffix} {self.etf_symbol}"


class SectorMap:
    """Sector-first mapping aligned to official Shenwan 2021 Level-1 (31 industries)."""

    def __init__(
        self,
        sectors: list[SectorDefinition],
        version: str = "sw2021-l1-v2",
        legacy_aliases: dict[str, list[str]] | None = None,
        stock_to_sector: dict[str, str] | None = None,
    ) -> None:
        self.version = version
        self.sectors = sectors
        self.by_name: dict[str, SectorDefinition] = {s.name: s for s in sectors}
        self.by_etf: dict[str, SectorDefinition] = {
            normalize_ashare_code(s.etf_symbol): s for s in sectors if s.etf_symbol
        }
        self.legacy_aliases: dict[str, list[str]] = {
            str(k).strip(): [str(v).strip() for v in vals if str(v).strip()]
            for k, vals in (legacy_aliases or {}).items()
            if str(k).strip()
        }
        self.stock_to_sector: dict[str, str] = dict(stock_to_sector or {})
        self._compiled_matchers: tuple[
            tuple[
                str,
                tuple[tuple[str, re.Pattern[str] | None], ...],
                tuple[tuple[str, re.Pattern[str] | None], ...],
                tuple[tuple[str, re.Pattern[str] | None], ...],
            ],
            ...,
        ] = tuple(
            (
                s.name,
                tuple(_compile_keyword_spec(kw) for kw in s.theme_only_exclusions),
                tuple(_compile_keyword_spec(kw) for kw in s.direct_keywords),
                tuple(_compile_keyword_spec(kw) for kw in s.supply_chain_anchors),
            )
            for s in sectors
        )
        self._match_cache: dict[str, tuple[tuple[str, ...], tuple[str, ...], bool]] = {}
        self._sentiment_sector_cache: dict[tuple[Any, ...], tuple[str, ...]] = {}

    _load_cache: dict[tuple[str, float, str, float], SectorMap] = {}

    @classmethod
    def load(cls, path: Path | None = None, stock_map_path: Path | None = None) -> SectorMap:
        import json

        target = (path or (project_root() / "rules" / "sector_etf_map.toml")).resolve()
        smap_file = (stock_map_path or (target.parent / "sw_l1_stock_map.json")).resolve()
        t_mtime = target.stat().st_mtime if target.is_file() else -1.0
        s_mtime = smap_file.stat().st_mtime if smap_file.is_file() else -1.0
        cache_key = (str(target), t_mtime, str(smap_file), s_mtime)
        cached = cls._load_cache.get(cache_key)
        if cached is not None:
            return cached

        data = load_toml(target)
        sectors: list[SectorDefinition] = []
        for entry in data.get("sectors", []):
            sectors.append(
                SectorDefinition(
                    name=str(entry["name"]).strip(),
                    sw_code=str(entry.get("sw_code", "")).strip().upper(),
                    etf_symbol=normalize_ashare_code(str(entry.get("etf_symbol", ""))),
                    etf_name=str(entry.get("etf_name", "")).strip(),
                    etf_is_proxy=bool(entry.get("etf_is_proxy", False)),
                    index_symbol=str(entry.get("index_symbol", "")).strip().upper(),
                    direct_keywords=tuple(str(k).strip() for k in entry.get("direct_keywords", []) if str(k).strip()),
                    supply_chain_anchors=tuple(
                        str(k).strip() for k in entry.get("supply_chain_anchors", []) if str(k).strip()
                    ),
                    theme_only_exclusions=tuple(
                        str(k).strip() for k in entry.get("theme_only_exclusions", []) if str(k).strip()
                    ),
                )
            )
        legacy_raw = data.get("legacy_aliases", {})
        legacy_aliases: dict[str, list[str]] = {}
        if isinstance(legacy_raw, dict):
            for k, vals in legacy_raw.items():
                if isinstance(vals, list):
                    legacy_aliases[str(k).strip()] = [str(v).strip() for v in vals if str(v).strip()]
                elif isinstance(vals, str) and vals.strip():
                    legacy_aliases[str(k).strip()] = [vals.strip()]

        stock_to_sector: dict[str, str] = {}
        if smap_file.is_file():
            try:
                raw_map = json.loads(smap_file.read_text(encoding="utf-8"))
                by_code = raw_map.get("by_code", raw_map) if isinstance(raw_map, dict) else {}
                if isinstance(by_code, dict):
                    stock_to_sector = {
                        str(k).strip(): str(v).strip()
                        for k, v in by_code.items()
                        if str(k).strip() and str(v).strip()
                    }
            except (OSError, ValueError):
                stock_to_sector = {}

        inst = cls(
            sectors=sectors,
            version=str(data.get("version", "sw2021-l1-v2")),
            legacy_aliases=legacy_aliases,
            stock_to_sector=stock_to_sector,
        )
        if len(cls._load_cache) > 8:
            cls._load_cache.clear()
        cls._load_cache[cache_key] = inst
        return inst

    def lookup_stock_sector(self, code: str) -> str | None:
        """Look up official Shenwan 2021 Level-1 industry for an A-share stock code."""
        six = bare_six_digit(code)
        if not six or not six.isdigit():
            return None
        return self.stock_to_sector.get(six)

    def normalize_sector_name(self, raw_name: str, text_hint: str = "") -> list[str]:
        """Normalize a sector tag (SW L1 or legacy v1 alias) into canonical SW L1 industry names."""
        cleaned = raw_name.strip()
        if not cleaned:
            return []
        if cleaned in self.by_name or cleaned == "宏观与全市场":
            return [cleaned]
        candidates = self.legacy_aliases.get(cleaned)
        if not candidates:
            return []
        if len(candidates) == 1:
            return list(candidates)
        if text_hint:
            direct, supply, _ = self.match_text(text_hint)
            matched = [c for c in candidates if c in direct or c in supply]
            if matched:
                return matched
        return [candidates[0]]

    def resolve_target(self, target: str) -> tuple[str, str]:
        """Resolve a target label or stock/ETF code to (target_symbol, sector_name)."""
        cleaned = target.strip()
        if not cleaned:
            return "", ""
        if cleaned in self.by_name:
            sec = self.by_name[cleaned]
            return sec.etf_symbol, sec.name
        if cleaned in self.legacy_aliases:
            for cand in self.legacy_aliases[cleaned]:
                if cand in self.by_name:
                    sec = self.by_name[cand]
                    return sec.etf_symbol, sec.name
        if _STOCK_CODE_RE.match(cleaned):
            norm = normalize_ashare_code(cleaned)
            sec_name = self.lookup_stock_sector(norm) or (self.by_etf[norm].name if norm in self.by_etf else "")
            return norm, sec_name
        return "", ""

    def match_text(self, text: str) -> tuple[list[str], list[str], bool]:
        """Match text against sectors.

        Returns:
            (direct_sectors, supply_chain_sectors, hit_theme_only_exclusion)
        """
        cache = self._match_cache
        cached = cache.get(text)
        if cached is not None:
            return list(cached[0]), list(cached[1]), cached[2]

        lower_text = text.lower()
        direct_hits: list[str] = []
        supply_hits: list[str] = []
        excluded = False

        for name, excl_m, direct_m, supply_m in self._compiled_matchers:
            if excl_m and _match_compiled_any(lower_text, excl_m):
                excluded = True
                continue
            if direct_m and _match_compiled_any(lower_text, direct_m):
                direct_hits.append(name)
            elif supply_m and _match_compiled_any(lower_text, supply_m):
                supply_hits.append(name)

        if len(cache) >= 65536:
            cache.clear()
        cache[text] = (tuple(direct_hits), tuple(supply_hits), excluded)
        return direct_hits, supply_hits, excluded


def _compile_keyword_spec(keyword: str) -> tuple[str, re.Pattern[str] | None]:
    kw = keyword.lower()
    if kw.isascii() and kw.replace("-", "").replace(" ", "").isalnum():
        return kw, re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])")
    return kw, None


def _match_compiled_any(
    lower_text: str,
    specs: tuple[tuple[str, re.Pattern[str] | None], ...],
) -> bool:
    for kw, pat in specs:
        if kw in lower_text:
            if pat is None or pat.search(lower_text) is not None:
                return True
    return False


def _keyword_match(lower_text: str, keyword: str) -> bool:
    kw = keyword.lower()
    if kw not in lower_text:
        return False
    if kw.isascii() and kw.replace("-", "").replace(" ", "").isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", lower_text) is not None
    return True
