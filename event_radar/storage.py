"""Strict append-only daily-sharded JSONL archive store (L0/L1/L2) and isolated runtime state."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from event_radar.models import L0Event, L1Fact, L2ImpulseRecord, now_utc8_iso
from event_radar.security import SecretLeakGuard

FORBIDDEN_BINARY_EXTENSIONS = (".sqlite", ".sqlite3", ".db", ".pdf", ".png", ".jpg", ".jpeg", ".mp4")


class JsonlArchiveStore:
    """Append-only plain-text daily JSONL archive under `<data_dir>/data/{l0,l1,l2}/YYYY/YYYY-MM-DD.jsonl`."""

    def __init__(
        self,
        data_dir: Path,
        guard: SecretLeakGuard | None = None,
        local_fulltext_dir: Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.guard = guard or SecretLeakGuard()
        self.local_fulltext_dir: Path | None = None
        if local_fulltext_dir is not None:
            resolved_ft = Path(local_fulltext_dir).resolve()
            # Safety guard: NEVER allow fulltext dumps inside the public data repository directory.
            if resolved_ft == self.data_dir or self.data_dir in resolved_ft.parents:
                raise ValueError(
                    "local_fulltext_dir must be strictly outside data_dir to prevent committing fulltext to public Git"
                )
            self.local_fulltext_dir = resolved_ft

    def layer_path(self, layer: str, date_str: str) -> Path:
        if layer not in ("l0", "l1", "l2"):
            raise ValueError(f"Unsupported layer: {layer!r}")
        year = date_str[:4]
        return self.data_dir / "data" / layer / year / f"{date_str}.jsonl"

    def list_dates(self, layer: str) -> list[str]:
        base = self.data_dir / "data" / layer
        if not base.is_dir():
            return []
        dates: list[str] = []
        for path in sorted(base.glob("*/*.jsonl")):
            dates.append(path.stem)
        return sorted(set(dates))

    def _iter_jsonl_dicts(
        self,
        layer: str,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        for date_str in self.list_dates(layer):
            if date_from and date_str < date_from:
                continue
            if date_to and date_str > date_to:
                continue
            path = self.layer_path(layer, date_str)
            if not path.is_file():
                continue
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    yield json.loads(stripped)

    def iter_l0(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[L0Event]:
        for row in self._iter_jsonl_dicts("l0", date_from=date_from, date_to=date_to):
            yield L0Event.from_dict(row)

    def iter_l1(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[L1Fact]:
        for row in self._iter_jsonl_dicts("l1", date_from=date_from, date_to=date_to):
            yield L1Fact.from_dict(row)

    def iter_l2(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[L2ImpulseRecord]:
        for row in self._iter_jsonl_dicts("l2", date_from=date_from, date_to=date_to):
            yield L2ImpulseRecord.from_dict(row)

    @staticmethod
    def _parse_pub_date(iso_str: str) -> datetime | None:
        raw = str(iso_str or "").strip()
        if len(raw) < 10:
            return None
        try:
            return datetime.strptime(raw[:10], "%Y-%m-%d")
        except ValueError:
            return None

    @classmethod
    def _is_content_hash_duplicate(
        cls,
        content_hash: str,
        published_at: str,
        seen_hash_pub_dates: dict[str, set[str]],
        max_pub_gap_days: int = 3,
    ) -> bool:
        existing_dates = seen_hash_pub_dates.get(content_hash)
        if not existing_dates:
            return False
        cur_dt = cls._parse_pub_date(published_at)
        if cur_dt is None or "" in existing_dates:
            return True
        for prev_str in existing_dates:
            prev_dt = cls._parse_pub_date(prev_str)
            if prev_dt is None or abs((cur_dt - prev_dt).days) <= max_pub_gap_days:
                return True
        return False

    def _load_recent_l0_keys(
        self,
        target_dates: set[str],
        dedup_window_days: int,
    ) -> tuple[set[str], set[str], dict[str, set[str]]]:
        dates_to_scan: set[str] = set()
        for date_str in target_dates:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            for offset in range(dedup_window_days + 1):
                dates_to_scan.add((dt - timedelta(days=offset)).strftime("%Y-%m-%d"))

        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        seen_hash_pub_dates: dict[str, set[str]] = {}
        for date_str in sorted(dates_to_scan):
            path = self.layer_path("l0", date_str)
            if not path.is_file():
                continue
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    row = json.loads(stripped)
                    seen_ids.add(str(row.get("event_id", "")))
                    seen_urls.add(str(row.get("url", "")))
                    chash = str(row.get("content_sha256", ""))
                    if chash:
                        pub_day = str(row.get("published_at", ""))[:10]
                        seen_hash_pub_dates.setdefault(chash, set()).add(pub_day)
        return seen_ids, seen_urls, seen_hash_pub_dates

    def append_l0(
        self,
        events: Sequence[L0Event],
        dedup_window_days: int = 7,
        raw_fulltexts: dict[str, str] | None = None,
    ) -> tuple[list[L0Event], int]:
        """Validate, dedup, scan for secret leaks, and strictly append new L0 events."""
        if not events:
            return [], 0

        target_dates = {ev.date_shard() for ev in events}
        seen_ids, seen_urls, seen_hash_pub_dates = self._load_recent_l0_keys(
            target_dates, dedup_window_days
        )

        written: list[L0Event] = []
        skipped = 0
        lines_by_path: dict[Path, list[str]] = {}

        for event in events:
            event.validate()
            if (
                event.event_id in seen_ids
                or event.url in seen_urls
                or self._is_content_hash_duplicate(
                    event.content_sha256, event.published_at, seen_hash_pub_dates
                )
            ):
                skipped += 1
                continue

            serialized = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"))
            self.guard.assert_clean(serialized, context=f"L0:{event.event_id}")

            shard_path = self.layer_path("l0", event.date_shard())
            lines_by_path.setdefault(shard_path, []).append(serialized + "\n")

            seen_ids.add(event.event_id)
            seen_urls.add(event.url)
            seen_hash_pub_dates.setdefault(event.content_sha256, set()).add(
                str(event.published_at or "")[:10]
            )
            written.append(event)

            if self.local_fulltext_dir and raw_fulltexts and event.event_id in raw_fulltexts:
                ft_text = raw_fulltexts[event.event_id].strip()
                if ft_text:
                    ft_dir = self.local_fulltext_dir / event.date_shard()
                    ft_dir.mkdir(parents=True, exist_ok=True)
                    (ft_dir / f"{event.event_id}.txt").write_text(ft_text, encoding="utf-8")

        for shard_path, lines in lines_by_path.items():
            shard_path.parent.mkdir(parents=True, exist_ok=True)
            with shard_path.open("a", encoding="utf-8") as fh:
                fh.writelines(lines)

        return written, skipped

    def append_l1(
        self,
        facts: Sequence[L1Fact],
        event_dates: dict[str, str],
    ) -> tuple[list[L1Fact], int]:
        """Validate, dedup by (event_id, model_version, schema_version), and strictly append L1 facts."""
        if not facts:
            return [], 0

        existing_keys: set[tuple[str, str, str]] = set()
        target_dates = {event_dates[f.event_id] for f in facts if f.event_id in event_dates}
        for date_str in target_dates:
            path = self.layer_path("l1", date_str)
            if not path.is_file():
                continue
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    row = json.loads(stripped)
                    existing_keys.add(
                        (
                            str(row.get("event_id", "")),
                            str(row.get("model_version", "")),
                            str(row.get("schema_version", "")),
                        )
                    )

        written: list[L1Fact] = []
        skipped = 0
        lines_by_path: dict[Path, list[str]] = {}

        for fact in facts:
            fact.validate()
            key = (fact.event_id, fact.model_version, fact.schema_version)
            if key in existing_keys:
                skipped += 1
                continue
            date_str = event_dates.get(fact.event_id)
            if not date_str:
                raise ValueError(f"Missing L0 date shard for L1 event_id={fact.event_id}")

            serialized = json.dumps(fact.to_dict(), ensure_ascii=False, separators=(",", ":"))
            self.guard.assert_clean(serialized, context=f"L1:{fact.event_id}")

            shard_path = self.layer_path("l1", date_str)
            lines_by_path.setdefault(shard_path, []).append(serialized + "\n")
            existing_keys.add(key)
            written.append(fact)

        for shard_path, lines in lines_by_path.items():
            shard_path.parent.mkdir(parents=True, exist_ok=True)
            with shard_path.open("a", encoding="utf-8") as fh:
                fh.writelines(lines)

        return written, skipped

    def append_l2(self, records: Sequence[L2ImpulseRecord]) -> tuple[list[L2ImpulseRecord], int]:
        """Append L2 impulse alignment rows idempotently (monotonic append-only enrichment safe).

        Deduplicates by ``(event_id, target_symbol, horizon_days, benchmark_symbol)`` and also skips
        writes whose ``excess_by_benchmark`` benchmark set is already covered by an existing row.
        This allows adding multi-benchmark excess rows cleanly alongside legacy rows without ever
        mutating historical JSONL lines, while staying 100% idempotent on repeat runs.
        """
        if not records:
            return [], 0

        target_dates = {rec.date_shard() for rec in records}
        existing_coverage: dict[tuple[str, str, int, str], list[frozenset[str]]] = {}
        for date_str in target_dates:
            path = self.layer_path("l2", date_str)
            if not path.is_file():
                continue
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    row = json.loads(stripped)
                    base_key = (
                        str(row.get("event_id", "")),
                        str(row.get("target_symbol", "")),
                        int(row.get("horizon_days", 0)),
                        str(row.get("benchmark_symbol", "")),
                    )
                    raw_bm = row.get("excess_by_benchmark")
                    bm_set = frozenset(str(k) for k in raw_bm.keys()) if isinstance(raw_bm, dict) else frozenset()
                    existing_coverage.setdefault(base_key, []).append(bm_set)

        written: list[L2ImpulseRecord] = []
        skipped = 0
        lines_by_path: dict[Path, list[str]] = {}

        for rec in records:
            base_key = (
                rec.event_id,
                rec.target_symbol,
                rec.horizon_days,
                rec.benchmark_symbol or "",
            )
            bm_set = frozenset(rec.excess_by_benchmark.keys()) if rec.excess_by_benchmark else frozenset()
            prev_sets = existing_coverage.get(base_key, [])
            if any(bm_set <= prev_set for prev_set in prev_sets):
                skipped += 1
                continue
            serialized = json.dumps(rec.to_dict(), ensure_ascii=False, separators=(",", ":"))
            self.guard.assert_clean(serialized, context=f"L2:{rec.event_id}")
            shard_path = self.layer_path("l2", rec.date_shard())
            lines_by_path.setdefault(shard_path, []).append(serialized + "\n")
            existing_coverage.setdefault(base_key, []).append(bm_set)
            written.append(rec)

        for shard_path, lines in lines_by_path.items():
            shard_path.parent.mkdir(parents=True, exist_ok=True)
            with shard_path.open("a", encoding="utf-8") as fh:
                fh.writelines(lines)

        return written, skipped


class NotificationStateStore:
    """Private/ephemeral idempotent notification dedup store (strictly outside public data repo)."""

    def __init__(self, state_dir: Path, retention_days: int = 14) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.file_path = self.state_dir / "notified.jsonl"
        self.retention_days = max(1, int(retention_days))
        self._event_ids: set[str] = set()
        self._title_fps: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.file_path.is_file():
            return
        from event_radar.models import now_utc8, parse_iso_datetime

        cutoff = now_utc8() - timedelta(days=self.retention_days)
        kept_lines: list[str] = []
        pruned = 0
        with self.file_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                notified_at = str(row.get("notified_at") or "").strip()
                if notified_at:
                    try:
                        if parse_iso_datetime(notified_at) < cutoff:
                            pruned += 1
                            continue
                    except ValueError:
                        pass
                kept_lines.append(stripped + "\n")
                if row.get("event_id"):
                    self._event_ids.add(str(row["event_id"]))
                if row.get("title_fingerprint"):
                    self._title_fps.add(str(row["title_fingerprint"]))
        if pruned > 0:
            self.file_path.write_text("".join(kept_lines), encoding="utf-8")

    def is_notified(self, event_id: str, title_fingerprint: str) -> bool:
        return event_id in self._event_ids or title_fingerprint in self._title_fps

    def mark_notified(self, event_id: str, title_fingerprint: str, mode: str = "realtime") -> None:
        if self.is_notified(event_id, title_fingerprint):
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "event_id": event_id,
            "title_fingerprint": title_fingerprint,
            "mode": mode,
            "notified_at": now_utc8_iso(),
        }
        with self.file_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._event_ids.add(event_id)
        self._title_fps.add(title_fingerprint)

    @staticmethod
    def _digest_keys(date_str: str, window: str) -> tuple[str, str]:
        slot = f"digest:{date_str.strip()}:{window.strip().lower()}"
        return slot, f"fp:{slot}"

    def is_digest_sent(self, date_str: str, window: str) -> bool:
        eid, fp = self._digest_keys(date_str, window)
        return self.is_notified(eid, fp)

    def mark_digest_sent(self, date_str: str, window: str) -> None:
        eid, fp = self._digest_keys(date_str, window)
        self.mark_notified(eid, fp, mode="digest")


class ReadOnlyCachedStore:
    """In-memory shard cache over JsonlArchiveStore for read-only multi-view builds (build-views / build-tracker).

    Reads and validates each L0/L1/L2 JSONL date shard at most once per build, cutting redundant disk I/O
    and JSON parsing by ~10x without mutating or caching across runs.
    """

    def __init__(self, inner: JsonlArchiveStore) -> None:
        self._inner = inner
        self.data_dir = inner.data_dir
        self.guard = inner.guard
        self._dates_cache: dict[str, list[str]] = {}
        self._l0_by_date: dict[str, list[L0Event]] = {}
        self._l1_by_date: dict[str, list[L1Fact]] = {}
        self._l2_by_date: dict[str, list[L2ImpulseRecord]] = {}

    @classmethod
    def wrap(cls, store: Any) -> Any:
        if isinstance(store, cls):
            return store
        return cls(store)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def list_dates(self, layer: str) -> list[str]:
        cached = self._dates_cache.get(layer)
        if cached is None:
            cached = self._inner.list_dates(layer)
            self._dates_cache[layer] = cached
        return list(cached)

    def iter_l0(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[L0Event]:
        for d in self.list_dates("l0"):
            if date_from and d < date_from:
                continue
            if date_to and d > date_to:
                continue
            rows = self._l0_by_date.get(d)
            if rows is None:
                rows = list(self._inner.iter_l0(date_from=d, date_to=d))
                self._l0_by_date[d] = rows
            yield from rows

    def iter_l1(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[L1Fact]:
        for d in self.list_dates("l1"):
            if date_from and d < date_from:
                continue
            if date_to and d > date_to:
                continue
            rows = self._l1_by_date.get(d)
            if rows is None:
                rows = list(self._inner.iter_l1(date_from=d, date_to=d))
                self._l1_by_date[d] = rows
            yield from rows

    def iter_l2(
        self,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Iterator[L2ImpulseRecord]:
        for d in self.list_dates("l2"):
            if date_from and d < date_from:
                continue
            if date_to and d > date_to:
                continue
            rows = self._l2_by_date.get(d)
            if rows is None:
                rows = list(self._inner.iter_l2(date_from=d, date_to=d))
                self._l2_by_date[d] = rows
            yield from rows

