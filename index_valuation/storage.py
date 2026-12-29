from __future__ import annotations

import contextlib
import hashlib
import gzip
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

import numpy as np
import pandas as pd

from .peg import GROWTH_FIELDS


REQUIRED_COLUMNS = {
    "trade_date",
    "index_id",
    "market",
    "sector",
    "close",
    "total_return_close",
    "pe_ttm",
    "pb_lf",
    "dividend_yield_ttm",
}

OPTIONAL_DEFAULTS = {
    **GROWTH_FIELDS,
    "parent_index_id": None,
    "ps_ttm": np.nan,
    "methodology_id": "unspecified",
    "source": "upstream",
    "known_at": None,
    "revision_no": 1,
    "is_backfilled": 0,
    "profitable_weight": np.nan,
    "top10_weight": np.nan,
    "return_series_kind": "total_return",
    "valuation_as_of_date": None,
    "effective_at": None,
    "observed_at": None,
    "data_vintage_id": None,
    "vintage_quality": "legacy_backfill_unknown",
    "collection_mode": "manual_import",
    "risk_free_10y": np.nan,
    "risk_free_as_of_date": None,
    "risk_free_source": None,
    "risk_free_null_reason": "not_provided",
}

# Only fields that change the analytical meaning of an observation belong in
# this hash.  Retrieval timestamps, cache modes and vintage labels are stored
# separately; including them previously created a new revision for every
# identical scheduled download.
ANALYTICAL_HASH_COLUMNS = (
    *GROWTH_FIELDS,
    "index_id",
    "trade_date",
    "market",
    "sector",
    "parent_index_id",
    "close",
    "total_return_close",
    "pe_ttm",
    "pb_lf",
    "ps_ttm",
    "dividend_yield_ttm",
    "risk_free_10y",
    "risk_free_as_of_date",
    "risk_free_source",
    "risk_free_null_reason",
    "profitable_weight",
    "top10_weight",
    "return_series_kind",
    "valuation_as_of_date",
    "methodology_id",
    "source",
)

HASH_DECIMALS = {
    # Public price feeds repeatedly jitter adjusted history below one cent.
    # Such changes do not alter an investable daily return but used to create
    # tens of thousands of fake revisions.
    "close": 2,
    "total_return_close": 2,
    "pe_ttm": 4,
    "pb_lf": 4,
    "ps_ttm": 4,
    "dividend_yield_ttm": 8,
    "risk_free_10y": 8,
    "profitable_weight": 8,
    "top10_weight": 8,
}

# Backwards-compatible export used by the compaction script.
CONTENT_HASH_COLUMNS = ANALYTICAL_HASH_COLUMNS

REVISION_COLUMNS = (
    *GROWTH_FIELDS,
    "index_id", "trade_date", "revision_no", "market", "sector",
    "parent_index_id", "close", "total_return_close", "pe_ttm", "pb_lf",
    "ps_ttm", "dividend_yield_ttm", "risk_free_10y",
    "risk_free_as_of_date", "risk_free_source", "risk_free_null_reason",
    "profitable_weight", "top10_weight",
    "return_series_kind", "valuation_as_of_date", "methodology_id", "source",
    "known_at", "is_backfilled", "effective_at", "first_observed_at",
    "data_vintage_id", "vintage_quality", "batch_id", "payload_hash",
    "ingested_at",
)

VINTAGE_QUALITIES = {
    "provider_point_in_time",
    "live_observed",
    "live_observed_cached_valuation",
    "backfilled_latest",
    "legacy_backfill_unknown",
}


def runtime_build_id() -> str:
    explicit = os.environ.get("INDEX_VALUATION_BUILD_ID")
    if explicit:
        return explicit
    try:
        payload = json.loads((Path.cwd() / "build_manifest.json").read_text(encoding="utf-8"))
        return str(payload.get("build_id") or "development-unversioned")
    except (OSError, ValueError, TypeError):
        return "development-unversioned"


def stable_source_name(value: object) -> str:
    """Remove retrieval state from legacy source labels, not provenance."""
    text = str(value or "upstream")
    return re.sub(
        r" \((?:fresh_cache|cached_after_provider_failure)\)$", "", text
    )


class ValidationError(ValueError):
    pass


class SQLiteStore:
    def __init__(self, path: str, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._init_schema()

    def connect(self) -> sqlite3.Connection:
        connection = (
            sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            if self.read_only
            else sqlite3.connect(str(self.path), timeout=10)
        )
        connection.execute("PRAGMA busy_timeout=10000")
        if self.read_only:
            connection.execute("PRAGMA query_only=ON")
        connection.row_factory = sqlite3.Row
        return connection

    @contextlib.contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _init_schema(self) -> None:
        with self.session() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS ingestion_batch (
                    batch_id TEXT PRIMARY KEY,
                    source_file TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    checksum TEXT NOT NULL,
                    ingested_at TEXT NOT NULL,
                    data_vintage_id TEXT,
                    received_at TEXT,
                    collection_mode TEXT,
                    build_id TEXT,
                    archive_file TEXT,
                    archive_sha256 TEXT
                );

                CREATE TABLE IF NOT EXISTS daily_metric_revision (
                    index_id TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    revision_no INTEGER NOT NULL,
                    market TEXT NOT NULL,
                    sector TEXT NOT NULL,
                    parent_index_id TEXT,
                    close REAL NOT NULL,
                    total_return_close REAL NOT NULL,
                    pe_ttm REAL,
                    pb_lf REAL,
                    ps_ttm REAL,
                    dividend_yield_ttm REAL,
                    risk_free_10y REAL,
                    risk_free_as_of_date TEXT,
                    risk_free_source TEXT,
                    risk_free_null_reason TEXT,
                    profitable_weight REAL,
                    top10_weight REAL,
                    return_series_kind TEXT NOT NULL DEFAULT 'total_return',
                    valuation_as_of_date TEXT,
                    methodology_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    known_at TEXT NOT NULL,
                    is_backfilled INTEGER NOT NULL DEFAULT 0,
                    effective_at TEXT,
                    first_observed_at TEXT,
                    data_vintage_id TEXT,
                    vintage_quality TEXT NOT NULL DEFAULT 'legacy_backfill_unknown',
                    batch_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    ingested_at TEXT NOT NULL,
                    PRIMARY KEY (index_id, trade_date, revision_no),
                    FOREIGN KEY (batch_id) REFERENCES ingestion_batch(batch_id)
                );

                CREATE INDEX IF NOT EXISTS idx_metric_date
                ON daily_metric_revision(trade_date, index_id);

                CREATE TABLE IF NOT EXISTS live_observation_receipt (
                    batch_id TEXT NOT NULL,
                    index_id TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    revision_no INTEGER NOT NULL,
                    observed_at TEXT NOT NULL,
                    data_vintage_id TEXT NOT NULL,
                    vintage_quality TEXT NOT NULL,
                    collection_mode TEXT NOT NULL,
                    PRIMARY KEY (batch_id, index_id, trade_date)
                );

                CREATE INDEX IF NOT EXISTS idx_live_receipt_point
                ON live_observation_receipt(index_id, trade_date, observed_at);

                CREATE TABLE IF NOT EXISTS report_snapshot (
                    report_date TEXT NOT NULL,
                    market TEXT NOT NULL,
                    feature_version TEXT NOT NULL,
                    event_definition_version TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    PRIMARY KEY (
                        report_date, market, feature_version,
                        event_definition_version, model_version
                    )
                );

                CREATE TABLE IF NOT EXISTS report_run (
                    run_id TEXT PRIMARY KEY,
                    report_date TEXT NOT NULL, market TEXT NOT NULL,
                    feature_version TEXT NOT NULL, event_definition_version TEXT NOT NULL,
                    model_version TEXT NOT NULL, payload_json TEXT NOT NULL,
                    generated_at TEXT NOT NULL, saved_at TEXT NOT NULL
                );
                INSERT OR IGNORE INTO report_run
                    SELECT 'legacy:' || rowid, report_date, market, feature_version,
                        event_definition_version, model_version, payload_json, generated_at,
                        strftime('%Y-%m-%dT%H:%M:%fZ', 'now') FROM report_snapshot;
                CREATE TABLE IF NOT EXISTS live_outcome (
                    outcome_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL,
                    saved_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS live_model_prediction (
                    report_date TEXT NOT NULL,
                    index_id TEXT NOT NULL,
                    feature_version TEXT NOT NULL,
                    event_definition_version TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    market TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    data_vintage_id TEXT,
                    vintage_quality TEXT NOT NULL,
                    total_return_close REAL NOT NULL,
                    running_high REAL NOT NULL,
                    probability_high_6m REAL,
                    baseline_probability_high_6m REAL,
                    probability_high_12m REAL,
                    baseline_probability_high_12m REAL,
                    expected_return_6m REAL,
                    baseline_return_6m REAL,
                    positive_probability_6m REAL,
                    baseline_positive_probability_6m REAL,
                    severe_drawdown_probability_6m REAL,
                    baseline_severe_drawdown_probability_6m REAL,
                    entry_adverse_p10_6m REAL,
                    baseline_entry_adverse_p10_6m REAL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (
                        report_date, index_id, feature_version,
                        event_definition_version, model_version
                    )
                );

                CREATE INDEX IF NOT EXISTS idx_live_prediction_index_date
                ON live_model_prediction(index_id, report_date);
                """
            )
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(daily_metric_revision)")
            }
            if "return_series_kind" not in columns:
                connection.execute(
                    "ALTER TABLE daily_metric_revision ADD COLUMN return_series_kind TEXT NOT NULL DEFAULT 'total_return'"
                )
            if "valuation_as_of_date" not in columns:
                connection.execute(
                    "ALTER TABLE daily_metric_revision ADD COLUMN valuation_as_of_date TEXT"
                )
            revision_additions = {
                **{key: ("REAL" if key in ("expected_earnings_growth_pct", "earnings_growth_horizon_years") else "TEXT") for key in GROWTH_FIELDS},
                "effective_at": "TEXT",
                "first_observed_at": "TEXT",
                "data_vintage_id": "TEXT",
                "vintage_quality": "TEXT NOT NULL DEFAULT 'legacy_backfill_unknown'",
                "risk_free_10y": "REAL",
                "risk_free_as_of_date": "TEXT",
                "risk_free_source": "TEXT",
                "risk_free_null_reason": "TEXT",
            }
            for column, definition in revision_additions.items():
                if column not in columns:
                    connection.execute(
                        "ALTER TABLE daily_metric_revision ADD COLUMN %s %s"
                        % (column, definition)
                    )
            batch_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(ingestion_batch)")
            }
            batch_additions = {
                "data_vintage_id": "TEXT",
                "received_at": "TEXT",
                "collection_mode": "TEXT",
                "build_id": "TEXT",
                "archive_file": "TEXT",
                "archive_sha256": "TEXT",
            }
            for column, definition in batch_additions.items():
                if column not in batch_columns:
                    connection.execute(
                        "ALTER TABLE ingestion_batch ADD COLUMN %s %s"
                        % (column, definition)
                    )
            # Legacy databases recorded a synthetic trade-day end as known_at.
            # Preserve it for audit but never promote it to true PIT evidence.
            connection.execute(
                """UPDATE daily_metric_revision
                   SET effective_at = COALESCE(effective_at, trade_date),
                       first_observed_at = COALESCE(first_observed_at, ingested_at),
                       data_vintage_id = COALESCE(data_vintage_id, 'legacy-' || batch_id),
                       vintage_quality = COALESCE(vintage_quality, 'legacy_backfill_unknown')
                """
            )
            connection.execute(
                """CREATE INDEX IF NOT EXISTS idx_metric_first_observed
                   ON daily_metric_revision(first_observed_at, index_id, trade_date)"""
            )

    @staticmethod
    def _normalize_frame(frame: pd.DataFrame) -> pd.DataFrame:
        missing = REQUIRED_COLUMNS.difference(frame.columns)
        if missing:
            raise ValidationError("missing required columns: %s" % sorted(missing))

        result = frame.copy()
        for column, default in OPTIONAL_DEFAULTS.items():
            if column not in result:
                result[column] = default

        result["trade_date"] = pd.to_datetime(result["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
        now = datetime.now(timezone.utc).isoformat()
        result["observed_at"] = result["observed_at"].fillna(now)
        result["known_at"] = result["known_at"].fillna(result["observed_at"])
        result["effective_at"] = result["effective_at"].fillna(result["trade_date"])
        result["data_vintage_id"] = result["data_vintage_id"].fillna(
            "manual-%s" % hashlib.sha256(now.encode("utf-8")).hexdigest()[:20]
        )
        result["valuation_as_of_date"] = result["valuation_as_of_date"].fillna(result["trade_date"])
        result["valuation_as_of_date"] = pd.to_datetime(
            result["valuation_as_of_date"], errors="raise"
        ).dt.strftime("%Y-%m-%d")
        risk_free_dates = pd.to_datetime(result["risk_free_as_of_date"], errors="coerce")
        result["risk_free_as_of_date"] = risk_free_dates.dt.strftime("%Y-%m-%d")
        result["revision_no"] = pd.to_numeric(result["revision_no"], errors="raise").astype(int)

        for column in ["known_at", "observed_at"]:
            parsed = pd.to_datetime(result[column], errors="coerce", utc=True)
            if parsed.isna().any():
                raise ValidationError("%s must be a timezone-aware timestamp" % column)
            result[column] = parsed.map(lambda value: value.isoformat())
        if not result["vintage_quality"].isin(VINTAGE_QUALITIES).all():
            invalid = sorted(set(result.loc[~result["vintage_quality"].isin(VINTAGE_QUALITIES), "vintage_quality"]))
            raise ValidationError("invalid vintage_quality: %s" % invalid)
        result["source"] = result["source"].map(stable_source_name)

        numeric_columns = [
            "expected_earnings_growth_pct", "earnings_growth_horizon_years",
            "close", "total_return_close", "pe_ttm", "pb_lf", "ps_ttm",
            "dividend_yield_ttm", "risk_free_10y", "profitable_weight", "top10_weight",
        ]
        for column in numeric_columns:
            result[column] = pd.to_numeric(result[column], errors="coerce")

        if result[["index_id", "market", "sector"]].isna().any().any():
            raise ValidationError("index_id, market and sector cannot be null")
        if result[["close", "total_return_close"]].isna().any().any() or (result[["close", "total_return_close"]] <= 0).any().any():
            raise ValidationError("close and total_return_close must be positive")
        for column in ["pe_ttm", "pb_lf", "ps_ttm"]:
            invalid = result[column].notna() & (result[column] <= 0)
            if invalid.any():
                raise ValidationError("%s must be positive or null" % column)
        invalid_yield = result["dividend_yield_ttm"].notna() & ~result["dividend_yield_ttm"].between(0, 0.30)
        if invalid_yield.any():
            raise ValidationError("dividend_yield_ttm must be a decimal between 0 and 0.30")
        invalid_rate = result["risk_free_10y"].notna() & ~result["risk_free_10y"].between(-0.05, 0.30)
        if invalid_rate.any():
            raise ValidationError("risk_free_10y must be a decimal between -0.05 and 0.30")
        has_rate = result["risk_free_10y"].notna()
        missing_rate_lineage = has_rate & (
            result["risk_free_as_of_date"].isna() | result["risk_free_source"].isna()
        )
        if missing_rate_lineage.any():
            raise ValidationError("risk_free_10y requires risk_free_as_of_date and risk_free_source")
        result.loc[has_rate, "risk_free_null_reason"] = None
        for column in ["profitable_weight", "top10_weight"]:
            invalid = result[column].notna() & ~result[column].between(0, 1)
            if invalid.any():
                raise ValidationError("%s must be between 0 and 1" % column)

        duplicate_keys = result.duplicated(["index_id", "trade_date", "revision_no"], keep=False)
        if duplicate_keys.any():
            raise ValidationError("duplicate index_id/trade_date/revision_no in input batch")

        result["ingested_at"] = now
        return result

    @staticmethod
    def _row_hash(row: pd.Series) -> str:
        fields = {}
        for key in ANALYTICAL_HASH_COLUMNS:
            value = row.get(key)
            if pd.isna(value):
                fields[key] = None
            elif key == "source":
                fields[key] = stable_source_name(value)
            elif key in HASH_DECIMALS:
                rounded = round(float(value), HASH_DECIMALS[key])
                fields[key] = 0.0 if rounded == 0 else rounded
            else:
                fields[key] = value
        payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def ingest_csv(self, input_path: str) -> str:
        input_file = Path(input_path)
        raw_bytes = input_file.read_bytes()
        checksum = hashlib.sha256(raw_bytes).hexdigest()
        batch_id = checksum[:20]
        frame = self._normalize_frame(pd.read_csv(input_file, low_memory=False))
        frame["batch_id"] = batch_id
        frame["payload_hash"] = frame.apply(self._row_hash, axis=1)

        frame["first_observed_at"] = frame["observed_at"]
        columns = list(REVISION_COLUMNS)
        vintage_ids = sorted(set(str(value) for value in frame["data_vintage_id"]))
        archive_id = vintage_ids[0] if len(vintage_ids) == 1 else batch_id
        safe_archive_id = re.sub(r"[^A-Za-z0-9_.-]", "_", archive_id)
        archive_root = self.path.parent / "vintages"
        archive_root.mkdir(parents=True, exist_ok=True)
        archive_path = archive_root / (safe_archive_id + ".csv.gz")
        compressed = gzip.compress(raw_bytes, compresslevel=6, mtime=0)
        archive_sha256 = hashlib.sha256(compressed).hexdigest()
        if not archive_path.exists():
            temporary_archive = archive_root / (
                ".%s.%d.%s.tmp" % (archive_path.name, os.getpid(), uuid.uuid4().hex[:8])
            )
            try:
                temporary_archive.write_bytes(compressed)
                os.replace(temporary_archive, archive_path)
            finally:
                if temporary_archive.exists():
                    temporary_archive.unlink()
        placeholders = ",".join("?" for _ in columns)
        insert_sql = "INSERT INTO daily_metric_revision (%s) VALUES (%s)" % (
            ",".join(columns), placeholders
        )

        with self.session() as connection:
            existing_batch = connection.execute(
                "SELECT checksum FROM ingestion_batch WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if existing_batch:
                return batch_id

            collection_modes = sorted(set(str(value) for value in frame["collection_mode"]))
            connection.execute(
                """INSERT INTO ingestion_batch (
                       batch_id, source_file, row_count, checksum, ingested_at,
                       data_vintage_id, received_at, collection_mode, build_id,
                       archive_file, archive_sha256
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id,
                    str(input_file),
                    len(frame),
                    checksum,
                    frame["ingested_at"].iloc[0],
                    vintage_ids[0] if len(vintage_ids) == 1 else "mixed",
                    min(frame["observed_at"]),
                    collection_modes[0] if len(collection_modes) == 1 else "mixed",
                    runtime_build_id(),
                    str(archive_path),
                    archive_sha256,
                ),
            )

            for _, row in frame.iterrows():
                key = (row["index_id"], row["trade_date"], int(row["revision_no"]))
                existing = connection.execute(
                    """SELECT * FROM daily_metric_revision
                       WHERE index_id = ? AND trade_date = ?
                       ORDER BY revision_no DESC, ingested_at DESC
                       LIMIT 1""",
                    key[:2],
                ).fetchone()
                if existing:
                    existing_content_hash = self._row_hash(pd.Series(dict(existing)))
                    if existing_content_hash == row["payload_hash"]:
                        revision_no = int(existing["revision_no"])
                        if str(row["vintage_quality"]).startswith("live_observed"):
                            connection.execute(
                                """INSERT OR IGNORE INTO live_observation_receipt
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    batch_id, row["index_id"], row["trade_date"], revision_no,
                                    row["observed_at"], row["data_vintage_id"],
                                    row["vintage_quality"], row["collection_mode"],
                                ),
                            )
                        continue
                    # Public feeds can revise back history without supplying a
                    # revision number. Preserve the existing vintage and append
                    # the changed payload as the next revision.
                    row = row.copy()
                    row["revision_no"] = int(existing["revision_no"]) + 1
                values = [None if pd.isna(row[column]) else row[column] for column in columns]
                connection.execute(insert_sql, values)
                if str(row["vintage_quality"]).startswith("live_observed"):
                    connection.execute(
                        """INSERT OR IGNORE INTO live_observation_receipt
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            batch_id, row["index_id"], row["trade_date"],
                            int(row["revision_no"]), row["observed_at"],
                            row["data_vintage_id"], row["vintage_quality"],
                            row["collection_mode"],
                        ),
                    )
        return batch_id

    def load_latest(self, as_of_date: Optional[str] = None, markets: Optional[Iterable[str]] = None) -> pd.DataFrame:
        clauses = []
        params = []
        if as_of_date:
            clauses.append("trade_date <= ?")
            params.append(pd.Timestamp(as_of_date).strftime("%Y-%m-%d"))
        if markets:
            values = list(markets)
            clauses.append("market IN (%s)" % ",".join("?" for _ in values))
            params.extend(values)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        query = """
            SELECT * FROM (
                SELECT d.*,
                       EXISTS(
                           SELECT 1 FROM live_observation_receipt r
                           WHERE r.index_id = d.index_id
                             AND r.trade_date = d.trade_date
                             AND r.revision_no = d.revision_no
                       ) AS has_live_observation,
                       (
                           SELECT MAX(r.observed_at) FROM live_observation_receipt r
                           WHERE r.index_id = d.index_id
                             AND r.trade_date = d.trade_date
                             AND r.revision_no = d.revision_no
                       ) AS last_live_observed_at,
                       (
                           SELECT r.vintage_quality FROM live_observation_receipt r
                           WHERE r.index_id = d.index_id
                             AND r.trade_date = d.trade_date
                             AND r.revision_no = d.revision_no
                           ORDER BY r.observed_at DESC LIMIT 1
                       ) AS latest_live_vintage_quality,
                       (
                           SELECT r.data_vintage_id FROM live_observation_receipt r
                           WHERE r.index_id = d.index_id
                             AND r.trade_date = d.trade_date
                             AND r.revision_no = d.revision_no
                           ORDER BY r.observed_at DESC LIMIT 1
                       ) AS latest_live_data_vintage_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY index_id, trade_date
                           ORDER BY revision_no DESC, ingested_at DESC
                       ) AS row_number
                FROM daily_metric_revision d
                %s
            ) ranked
            WHERE row_number = 1
            ORDER BY index_id, trade_date
        """ % where
        with self.session() as connection:
            frame = pd.read_sql_query(query, connection, params=params)
        if not frame.empty:
            frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        return frame

    def load_as_known(
        self, cutoff_at: str, markets: Optional[Iterable[str]] = None
    ) -> pd.DataFrame:
        """Load only revisions genuinely observed by the requested timestamp.

        Legacy backfills become available at their ingestion timestamp, never at
        the synthetic historical trade-day timestamp stored in old known_at.
        """
        cutoff = pd.Timestamp(cutoff_at)
        if cutoff.tzinfo is None:
            cutoff = cutoff.tz_localize("UTC")
        cutoff_text = cutoff.tz_convert("UTC").isoformat()
        clauses = ["julianday(first_observed_at) <= julianday(?)"]
        params = [cutoff_text]
        if markets:
            values = list(markets)
            clauses.append("market IN (%s)" % ",".join("?" for _ in values))
            params.extend(values)
        query = """
            SELECT * FROM (
                SELECT d.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY index_id, trade_date
                           ORDER BY julianday(first_observed_at) DESC, revision_no DESC
                       ) AS row_number
                FROM daily_metric_revision d
                WHERE %s
            ) ranked
            WHERE row_number = 1
            ORDER BY index_id, trade_date
        """ % " AND ".join(clauses)
        with self.session() as connection:
            frame = pd.read_sql_query(query, connection, params=params)
        if not frame.empty:
            frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        return frame

    def save_report(self, report: dict) -> None:
        metadata = report["metadata"]
        metadata.setdefault("run_id", str(uuid.uuid4()))
        metadata.setdefault("saved_at", datetime.now(timezone.utc).isoformat())
        payload = json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self.session() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO report_run VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    metadata["run_id"], metadata["report_date"], metadata["market"], metadata["feature_version"],
                    metadata["event_definition_version"], metadata["model_version"],
                    payload, metadata["generated_at"], metadata["saved_at"],
                ),
            )
            if metadata.get("prediction_mode") != "live_frozen_v2":
                return
            for item in report.get("sectors", []):
                item = dict(item, prediction_mode="live_frozen_v2")
                confirmed = item.get("time_to_high", {}).get("confirmed_high", {})
                benchmark = confirmed.get("unconditional_benchmark", {})
                robust = item.get("robust_forecast_6m", {})
                path = robust.get("path_risk", {})
                vintage = item.get("data_vintage", {})
                position = item.get("position", {})
                connection.execute(
                    """INSERT OR IGNORE INTO live_model_prediction (
                           report_date, index_id, feature_version,
                           event_definition_version, model_version, market,
                           generated_at, data_vintage_id, vintage_quality,
                           total_return_close, running_high,
                           probability_high_6m, baseline_probability_high_6m,
                           probability_high_12m, baseline_probability_high_12m,
                           expected_return_6m, baseline_return_6m,
                           positive_probability_6m, baseline_positive_probability_6m,
                           severe_drawdown_probability_6m,
                           baseline_severe_drawdown_probability_6m,
                           entry_adverse_p10_6m, baseline_entry_adverse_p10_6m,
                           payload_json
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item["trade_date"], item["index_id"], metadata["feature_version"],
                        metadata["event_definition_version"], metadata["model_version"],
                        metadata["market"], metadata["generated_at"],
                        vintage.get("latest_data_vintage_id"),
                        vintage.get("pit_quality", "research_backfill_only"),
                        position.get("total_return_close"), position.get("running_high"),
                        confirmed.get("probabilities", {}).get("126"),
                        benchmark.get("probabilities", {}).get("126"),
                        confirmed.get("probabilities", {}).get("252"),
                        benchmark.get("probabilities", {}).get("252"),
                        robust.get("expected_return"), robust.get("baseline_expected_return"),
                        robust.get("positive_probability"),
                        robust.get("baseline_positive_probability"),
                        path.get("severe_drawdown_probability"),
                        path.get("baseline_severe_drawdown_probability"),
                        path.get("entry_adverse_p10"),
                        path.get("baseline_entry_adverse_p10"),
                        json.dumps(item, ensure_ascii=False, sort_keys=True, allow_nan=False),
                    ),
                )

    def load_live_predictions(
        self, index_id: Optional[str] = None, model_version: Optional[str] = None
    ) -> pd.DataFrame:
        clauses = []
        params = []
        if index_id:
            clauses.append("index_id = ?")
            params.append(index_id)
        if model_version:
            clauses.append("model_version = ?")
            params.append(model_version)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.session() as connection:
            frame = pd.read_sql_query(
                "SELECT * FROM live_model_prediction%s ORDER BY index_id, report_date" % where,
                connection,
                params=params,
            )
        if not frame.empty:
            frame["report_date"] = pd.to_datetime(frame["report_date"])
        return frame

    def load_report_snapshots(
        self, report_date: Optional[str] = None, market: Optional[str] = None,
        known_at: Optional[str] = None
    ) -> list:
        clauses = []
        params = []
        if report_date:
            clauses.append("report_date <= ?")
            params.append(pd.Timestamp(report_date).strftime("%Y-%m-%d"))
        if market:
            clauses.append("market = ?")
            params.append(market)
        if known_at:
            clauses.append("julianday(saved_at) <= julianday(?)")
            params.append(pd.Timestamp(known_at).isoformat())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        query = (
            "SELECT payload_json, saved_at FROM report_run%s "
            "ORDER BY report_date DESC, julianday(saved_at) DESC, rowid DESC"
        ) % where
        with self.session() as connection:
            rows = connection.execute(query, params).fetchall()
        # SQLite julianday rounds to milliseconds; retain microsecond cutoff precision.
        return [json.loads(row["payload_json"]) for row in rows
                if known_at is None or pd.to_datetime(row["saved_at"], utc=True) <= pd.to_datetime(known_at, utc=True)]

    def freeze_outcome(self, outcome_id: str, candidate: Optional[dict] = None) -> Optional[dict]:
        with self.session() as connection:
            if candidate is not None:
                connection.execute(
                    "INSERT OR IGNORE INTO live_outcome VALUES (?, ?, ?)",
                    (outcome_id, json.dumps(candidate, allow_nan=False, sort_keys=True),
                     datetime.now(timezone.utc).isoformat()),
                )
            row = connection.execute(
                "SELECT payload_json FROM live_outcome WHERE outcome_id=?", (outcome_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None
