"""Configuration loaders (stdlib tomllib + lightweight .env + sector map + runtime watchlist)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_STOCK_CODE_RE = re.compile(r"^(?P<digits>\d{6})(?:\.(?P<exch>SH|SZ|BJ))?$", re.IGNORECASE)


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


class SectorMap:
    """Sector-first mapping from standardized sector tags to ETF/index symbols and keywords."""

    def __init__(self, sectors: list[SectorDefinition], version: str = "sector-map-v1") -> None:
        self.version = version
        self.sectors = sectors
        self.by_name: dict[str, SectorDefinition] = {s.name: s for s in sectors}
        self.by_etf: dict[str, SectorDefinition] = {
            normalize_ashare_code(s.etf_symbol): s for s in sectors if s.etf_symbol
        }

    @classmethod
    def load(cls, path: Path | None = None) -> SectorMap:
        target = path or (project_root() / "rules" / "sector_etf_map.toml")
        data = load_toml(target)
        sectors: list[SectorDefinition] = []
        for entry in data.get("sectors", []):
            sectors.append(
                SectorDefinition(
                    name=str(entry["name"]).strip(),
                    etf_symbol=normalize_ashare_code(str(entry.get("etf_symbol", ""))),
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
        return cls(sectors=sectors, version=str(data.get("version", "sector-map-v1")))

    def resolve_target(self, target: str) -> tuple[str, str]:
        """Resolve a target label or stock/ETF code to (target_symbol, sector_name)."""
        cleaned = target.strip()
        if not cleaned:
            return "", ""
        if cleaned in self.by_name:
            sec = self.by_name[cleaned]
            return sec.etf_symbol, sec.name
        if _STOCK_CODE_RE.match(cleaned):
            norm = normalize_ashare_code(cleaned)
            sec_name = self.by_etf[norm].name if norm in self.by_etf else ""
            return norm, sec_name
        return "", ""

    def match_text(self, text: str) -> tuple[list[str], list[str], bool]:
        """Match text against sectors.

        Returns:
            (direct_sectors, supply_chain_sectors, hit_theme_only_exclusion)
        """
        lower_text = text.lower()
        direct_hits: list[str] = []
        supply_hits: list[str] = []
        excluded = False

        for sec in self.sectors:
            if any(_keyword_match(lower_text, kw) for kw in sec.theme_only_exclusions):
                excluded = True
                continue
            if any(_keyword_match(lower_text, kw) for kw in sec.direct_keywords):
                direct_hits.append(sec.name)
            elif any(_keyword_match(lower_text, kw) for kw in sec.supply_chain_anchors):
                supply_hits.append(sec.name)

        return direct_hits, supply_hits, excluded


def _keyword_match(lower_text: str, keyword: str) -> bool:
    kw = keyword.lower()
    if all(ord(ch) < 128 for ch in kw) and kw.replace("-", "").replace(" ", "").isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", lower_text) is not None
    return kw in lower_text
