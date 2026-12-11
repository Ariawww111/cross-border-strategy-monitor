"""SQLite single-file state database (WAL mode) with transactional anti-miss guarantees."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import uuid

from strategy_monitor.models import (
    AppChangeKind,
    AppState,
    DiffBundle,
    PlatformName,
    RunMode,
    RunRecord,
    RunStatus,
    SeverityLevel,
    SourceFetchStatus,
    utc_now,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    sources_ok INTEGER NOT NULL DEFAULT 0,
    sources_degraded INTEGER NOT NULL DEFAULT 0,
    new_article_count INTEGER NOT NULL DEFAULT 0,
    app_change_count INTEGER NOT NULL DEFAULT 0,
    highest_severity TEXT NOT NULL DEFAULT '常规',
    email_sent INTEGER NOT NULL DEFAULT 0,
    archive_dir TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS seen_articles (
    article_uid TEXT PRIMARY KEY,
    canonical_url TEXT NOT NULL UNIQUE,
    title_hash TEXT NOT NULL,
    source_id TEXT NOT NULL,
    layer TEXT NOT NULL,
    confidence_tier TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT,
    first_seen_at TEXT NOT NULL,
    committed_run_id TEXT NOT NULL REFERENCES runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_seen_articles_title_hash
    ON seen_articles(title_hash);
CREATE INDEX IF NOT EXISTS idx_seen_articles_committed_run
    ON seen_articles(committed_run_id);

CREATE TABLE IF NOT EXISTS app_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    track_id INTEGER NOT NULL,
    bundle_id TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL,
    track_name TEXT NOT NULL,
    version TEXT NOT NULL,
    release_date TEXT,
    release_notes TEXT NOT NULL DEFAULT '',
    is_boilerplate INTEGER NOT NULL DEFAULT 0,
    track_view_url TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL,
    committed_run_id TEXT NOT NULL REFERENCES runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_app_snapshots_source_id
    ON app_snapshots(source_id, snapshot_id DESC);
"""


def _dt_to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _iso_to_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def generate_run_id(now: datetime | None = None) -> str:
    """Generate a sortable, collision-safe run identifier."""
    ts = (now or utc_now()).strftime("%Y%m%d_%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    return f"run_{ts}_{suffix}"


class StateStorage:
    """OS-agnostic SQLite state store implementing transactional baseline advancement.

    Fingerprints in ``seen_articles`` and snapshots in ``app_snapshots`` are written
    ONLY inside ``commit_run_state()`` in a single atomic SQLite transaction together
    with ``runs.status = 'completed'``. If LLM analysis, archiving, or email delivery
    fails beforehand, the baseline never advances and subsequent retries will not miss
    any incremental signals.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def _managed_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create tables and indexes idempotently."""
        with self._managed_conn() as conn:
            conn.executescript(_SCHEMA_SQL)

    def get_journal_mode(self) -> str:
        """Return active SQLite journal mode (expected: 'wal')."""
        with self._managed_conn() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def has_completed_baseline(self) -> bool:
        """Return True iff at least one non-dry-run baseline/incremental run completed."""
        with self._managed_conn() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM runs
                WHERE status = ?
                  AND mode IN (?, ?)
                LIMIT 1
                """,
                (
                    RunStatus.COMPLETED.value,
                    RunMode.BASELINE.value,
                    RunMode.INCREMENTAL.value,
                ),
            ).fetchone()
            return row is not None

    def start_run(
        self,
        *,
        mode: RunMode,
        run_id: str | None = None,
        started_at: datetime | None = None,
    ) -> RunRecord:
        """Insert a new ``running`` record in ``runs`` without touching baseline tables."""
        now = started_at or utc_now()
        rid = run_id or generate_run_id(now)
        record = RunRecord(
            run_id=rid,
            started_at=now,
            mode=mode,
            status=RunStatus.RUNNING,
        )
        with self._managed_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, started_at, finished_at, mode, status,
                        sources_ok, sources_degraded, new_article_count,
                        app_change_count, highest_severity, email_sent,
                        archive_dir, error_summary
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.run_id,
                        _dt_to_iso(record.started_at),
                        None,
                        record.mode.value,
                        record.status.value,
                        0,
                        0,
                        0,
                        0,
                        record.highest_severity.value,
                        0,
                        "",
                        "",
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return record

    def get_run(self, run_id: str) -> RunRecord | None:
        """Fetch a ``RunRecord`` by ``run_id``."""
        with self._managed_conn() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_run_record(row)

    @staticmethod
    def _row_to_run_record(row: sqlite3.Row) -> RunRecord:
        started_dt = _iso_to_dt(row["started_at"])
        assert started_dt is not None
        return RunRecord(
            run_id=row["run_id"],
            started_at=started_dt,
            finished_at=_iso_to_dt(row["finished_at"]),
            mode=RunMode(row["mode"]),
            status=RunStatus(row["status"]),
            sources_ok=int(row["sources_ok"]),
            sources_degraded=int(row["sources_degraded"]),
            new_article_count=int(row["new_article_count"]),
            app_change_count=int(row["app_change_count"]),
            highest_severity=SeverityLevel(row["highest_severity"]),
            email_sent=bool(row["email_sent"]),
            archive_dir=str(row["archive_dir"] or ""),
            error_summary=str(row["error_summary"] or ""),
        )

    def load_seen_fingerprints(self) -> tuple[set[str], set[str]]:
        """Load all committed ``canonical_url`` and ``title_hash`` sets."""
        with self._managed_conn() as conn:
            rows = conn.execute(
                "SELECT canonical_url, title_hash FROM seen_articles"
            ).fetchall()
        urls = {str(r["canonical_url"]) for r in rows}
        hashes = {str(r["title_hash"]) for r in rows}
        return (urls, hashes)

    def load_latest_app_snapshots(self) -> dict[str, AppState]:
        """Load the latest committed ``AppState`` snapshot per ``source_id``."""
        with self._managed_conn() as conn:
            rows = conn.execute(
                """
                SELECT a.*
                FROM app_snapshots AS a
                INNER JOIN (
                    SELECT source_id, MAX(snapshot_id) AS max_id
                    FROM app_snapshots
                    GROUP BY source_id
                ) AS latest
                ON a.snapshot_id = latest.max_id
                """
            ).fetchall()

        snapshots: dict[str, AppState] = {}
        for row in rows:
            captured_dt = _iso_to_dt(row["captured_at"])
            assert captured_dt is not None
            source_id = str(row["source_id"])
            snapshots[source_id] = AppState(
                source_id=source_id,
                source_name=str(row["source_name"] or source_id),
                track_id=int(row["track_id"]),
                bundle_id=str(row["bundle_id"] or ""),
                platform=PlatformName(row["platform"]),
                track_name=str(row["track_name"]),
                version=str(row["version"]),
                release_date=_iso_to_dt(row["release_date"]),
                release_notes=str(row["release_notes"] or ""),
                is_boilerplate=bool(row["is_boilerplate"]),
                track_view_url=str(row["track_view_url"] or ""),
                captured_at=captured_dt,
            )
        return snapshots

    def commit_run_state(
        self,
        run_id: str,
        bundle: DiffBundle,
        *,
        highest_severity: SeverityLevel = SeverityLevel.ROUTINE,
        email_sent: bool = False,
        archive_dir: str = "",
        finished_at: datetime | None = None,
    ) -> RunRecord:
        """Atomically persist new article fingerprints, App snapshots, and run completion.

        When ``bundle.run_mode == RunMode.DRY_RUN``, only the ``runs`` record is marked
        completed and baseline tables (``seen_articles``, ``app_snapshots``) remain untouched.
        """
        done_at = finished_at or utc_now()
        sources_ok = sum(
            1 for h in bundle.source_health if h.status == SourceFetchStatus.OK
        )
        sources_degraded = sum(
            1
            for h in bundle.source_health
            if h.status in (SourceFetchStatus.DEGRADED, SourceFetchStatus.FAILED)
        )
        app_change_count = sum(
            1
            for d in bundle.app_diffs
            if d.change_kind in (AppChangeKind.SUBSTANTIVE, AppChangeKind.ROUTINE_BUGFIX)
        )

        with self._managed_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT 1 FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if existing is None:
                    raise KeyError(f"Cannot commit unknown run_id: {run_id!r}")

                if bundle.run_mode != RunMode.DRY_RUN:
                    for item in bundle.new_articles:
                        if not item.article_uid or not item.canonical_url or not item.title_hash:
                            raise ValueError(
                                f"RawItem missing computed fingerprints before commit: {item.url!r}"
                            )
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO seen_articles (
                                article_uid, canonical_url, title_hash, source_id,
                                layer, confidence_tier, title, published_at,
                                first_seen_at, committed_run_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                item.article_uid,
                                item.canonical_url,
                                item.title_hash,
                                item.source_id,
                                item.layer.value,
                                item.confidence_tier.value,
                                item.title,
                                _dt_to_iso(item.published_at),
                                _dt_to_iso(item.fetched_at),
                                run_id,
                            ),
                        )

                    for diff_item in bundle.app_diffs:
                        if diff_item.change_kind == AppChangeKind.UNCHANGED:
                            continue
                        cur = diff_item.current
                        conn.execute(
                            """
                            INSERT INTO app_snapshots (
                                source_id, source_name, track_id, bundle_id,
                                platform, track_name, version, release_date,
                                release_notes, is_boilerplate, track_view_url,
                                captured_at, committed_run_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                cur.source_id,
                                cur.source_name,
                                cur.track_id,
                                cur.bundle_id,
                                cur.platform.value,
                                cur.track_name,
                                cur.version,
                                _dt_to_iso(cur.release_date),
                                cur.release_notes,
                                int(cur.is_boilerplate),
                                cur.track_view_url,
                                _dt_to_iso(cur.captured_at),
                                run_id,
                            ),
                        )

                conn.execute(
                    """
                    UPDATE runs
                    SET finished_at = ?,
                        mode = ?,
                        status = ?,
                        sources_ok = ?,
                        sources_degraded = ?,
                        new_article_count = ?,
                        app_change_count = ?,
                        highest_severity = ?,
                        email_sent = ?,
                        archive_dir = ?,
                        error_summary = ''
                    WHERE run_id = ?
                    """,
                    (
                        _dt_to_iso(done_at),
                        bundle.run_mode.value,
                        RunStatus.COMPLETED.value,
                        sources_ok,
                        sources_degraded,
                        len(bundle.new_articles),
                        app_change_count,
                        highest_severity.value,
                        int(email_sent),
                        archive_dir,
                        run_id,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        updated = self.get_run(run_id)
        assert updated is not None
        return updated

    def fail_run(
        self,
        run_id: str,
        *,
        error_summary: str,
        finished_at: datetime | None = None,
    ) -> RunRecord:
        """Mark a run as ``failed`` without advancing any article or App baselines."""
        done_at = finished_at or utc_now()
        with self._managed_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT 1 FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if existing is None:
                    raise KeyError(f"Cannot mark unknown run_id as failed: {run_id!r}")
                conn.execute(
                    """
                    UPDATE runs
                    SET finished_at = ?,
                        status = ?,
                        error_summary = ?
                    WHERE run_id = ?
                    """,
                    (
                        _dt_to_iso(done_at),
                        RunStatus.FAILED.value,
                        error_summary[:2000],
                        run_id,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        updated = self.get_run(run_id)
        assert updated is not None
        return updated

    def count_seen_articles(self) -> int:
        """Return total number of committed article fingerprints."""
        with self._managed_conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM seen_articles").fetchone()
            return int(row[0]) if row else 0

    def count_app_snapshots(self) -> int:
        """Return total number of committed App snapshots."""
        with self._managed_conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM app_snapshots").fetchone()
            return int(row[0]) if row else 0
