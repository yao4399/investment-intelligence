#!/usr/bin/env python3
"""Build a verified compact copy of the index-valuation SQLite database.

Only consecutive revisions with identical analytical content are collapsed.
The source database is never modified by this script.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from index_valuation.storage import (
    CONTENT_HASH_COLUMNS,
    REVISION_COLUMNS,
    SQLiteStore,
    stable_source_name,
)


def content_hash(row: dict[str, Any]) -> str:
    return SQLiteStore._row_hash(pd.Series({key: row.get(key) for key in CONTENT_HASH_COLUMNS}))


def compact_database(source: Path, destination: Path) -> dict[str, Any]:
    source = source.resolve()
    destination = destination.resolve()
    if source == destination:
        raise ValueError("输出数据库不能覆盖源数据库")
    if not source.exists():
        raise FileNotFoundError(source)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    SQLiteStore(str(destination))
    source_connection = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    source_connection.row_factory = sqlite3.Row
    destination_connection = sqlite3.connect(str(destination))
    try:
        destination_connection.execute("PRAGMA journal_mode=WAL")
        destination_connection.execute("PRAGMA synchronous=FULL")
        destination_connection.execute("DELETE FROM ingestion_batch")
        destination_connection.execute("DELETE FROM daily_metric_revision")
        destination_connection.execute("DELETE FROM report_snapshot")
        destination_connection.execute("DELETE FROM live_model_prediction")

        batch_columns = {
            row[1] for row in source_connection.execute("PRAGMA table_info(ingestion_batch)")
        }
        batches = source_connection.execute("SELECT * FROM ingestion_batch").fetchall()
        destination_connection.executemany(
            """INSERT INTO ingestion_batch (
                   batch_id, source_file, row_count, checksum, ingested_at,
                   data_vintage_id, received_at, collection_mode, build_id,
                   archive_file, archive_sha256
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    row["batch_id"], row["source_file"], row["row_count"],
                    row["checksum"], row["ingested_at"],
                    row["data_vintage_id"] if "data_vintage_id" in batch_columns else "legacy-" + row["batch_id"],
                    row["received_at"] if "received_at" in batch_columns else row["ingested_at"],
                    row["collection_mode"] if "collection_mode" in batch_columns else "legacy_import",
                    row["build_id"] if "build_id" in batch_columns else "legacy-unversioned",
                    row["archive_file"] if "archive_file" in batch_columns else None,
                    row["archive_sha256"] if "archive_sha256" in batch_columns else None,
                )
                for row in batches
            ],
        )

        insert_sql = "INSERT INTO daily_metric_revision (%s) VALUES (%s)" % (
            ",".join(REVISION_COLUMNS),
            ",".join("?" for _ in REVISION_COLUMNS),
        )
        cursor = source_connection.execute(
            "SELECT * FROM daily_metric_revision ORDER BY index_id, trade_date, revision_no, ingested_at"
        )
        source_rows = 0
        retained_rows = 0
        logical_rows = 0
        current_key: tuple[str, str] | None = None
        previous_hash: str | None = None
        next_revision = 0
        pending: list[tuple[Any, ...]] = []
        latest_source: dict[tuple[str, str], str] = {}
        revision_map: dict[tuple[str, str, int], int] = {}

        for raw in cursor:
            source_rows += 1
            row = dict(raw)
            row["source"] = stable_source_name(row.get("source"))
            row["effective_at"] = row.get("effective_at") or row["trade_date"]
            row["first_observed_at"] = row.get("first_observed_at") or row["ingested_at"]
            row["data_vintage_id"] = row.get("data_vintage_id") or "legacy-" + row["batch_id"]
            row["vintage_quality"] = row.get("vintage_quality") or "legacy_backfill_unknown"
            key = (str(row["index_id"]), str(row["trade_date"]))
            original_revision = int(row["revision_no"])
            digest = content_hash(row)
            latest_source[key] = digest
            if key != current_key:
                current_key = key
                previous_hash = None
                next_revision = 0
                logical_rows += 1
            if digest == previous_hash:
                revision_map[(key[0], key[1], original_revision)] = next_revision
                continue
            next_revision += 1
            revision_map[(key[0], key[1], original_revision)] = next_revision
            row["revision_no"] = next_revision
            row["payload_hash"] = digest
            pending.append(tuple(row.get(column) for column in REVISION_COLUMNS))
            previous_hash = digest
            retained_rows += 1
            if len(pending) >= 5_000:
                destination_connection.executemany(insert_sql, pending)
                destination_connection.commit()
                pending.clear()
        if pending:
            destination_connection.executemany(insert_sql, pending)

        table_names = {
            row[0] for row in source_connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        receipt_count = 0
        if "live_observation_receipt" in table_names:
            receipts = []
            for raw in source_connection.execute("SELECT * FROM live_observation_receipt"):
                row = dict(raw)
                mapped = revision_map.get(
                    (str(row["index_id"]), str(row["trade_date"]), int(row["revision_no"]))
                )
                if mapped is None:
                    continue
                receipts.append(
                    (
                        row["batch_id"], row["index_id"], row["trade_date"], mapped,
                        row["observed_at"], row["data_vintage_id"],
                        row["vintage_quality"], row["collection_mode"],
                    )
                )
            destination_connection.executemany(
                "INSERT OR IGNORE INTO live_observation_receipt VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                receipts,
            )
            receipt_count = len(receipts)

        snapshots = source_connection.execute(
            "SELECT report_date, market, feature_version, event_definition_version, model_version, payload_json, generated_at FROM report_snapshot"
        ).fetchall()
        destination_connection.executemany(
            "INSERT INTO report_snapshot VALUES (?, ?, ?, ?, ?, ?, ?)",
            [tuple(row) for row in snapshots],
        )
        prediction_count = 0
        if "live_model_prediction" in table_names:
            source_prediction_columns = {
                row[1] for row in source_connection.execute(
                    "PRAGMA table_info(live_model_prediction)"
                )
            }
            destination_prediction_columns = [
                row[1] for row in destination_connection.execute(
                    "PRAGMA table_info(live_model_prediction)"
                )
            ]
            common_columns = [
                column for column in destination_prediction_columns
                if column in source_prediction_columns
            ]
            if common_columns:
                predictions = source_connection.execute(
                    "SELECT %s FROM live_model_prediction" % ",".join(common_columns)
                ).fetchall()
                destination_connection.executemany(
                    "INSERT OR IGNORE INTO live_model_prediction (%s) VALUES (%s)"
                    % (
                        ",".join(common_columns),
                        ",".join("?" for _ in common_columns),
                    ),
                    [tuple(row) for row in predictions],
                )
                prediction_count = len(predictions)
        destination_connection.commit()

        latest_destination: dict[tuple[str, str], str] = {}
        for raw in destination_connection.execute(
            "SELECT %s FROM daily_metric_revision ORDER BY index_id, trade_date, revision_no"
            % ",".join(REVISION_COLUMNS)
        ):
            row = dict(zip(REVISION_COLUMNS, raw))
            latest_destination[(str(row["index_id"]), str(row["trade_date"]))] = content_hash(row)
        if latest_source != latest_destination:
            raise RuntimeError("压缩前后最新逻辑数据不一致，拒绝使用输出数据库")
        integrity = destination_connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"输出数据库完整性检查失败：{integrity}")
        destination_connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        source_connection.close()
        destination_connection.close()

    return {
        "source": str(source),
        "destination": str(destination),
        "source_rows": source_rows,
        "retained_rows": retained_rows,
        "removed_duplicate_revisions": source_rows - retained_rows,
        "logical_rows": logical_rows,
        "report_snapshots": len(snapshots),
        "live_observation_receipts": receipt_count,
        "live_model_predictions": prediction_count,
        "latest_state_equal": True,
        "integrity_check": "ok",
        "source_bytes": source.stat().st_size,
        "destination_bytes": destination.stat().st_size,
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    print(json.dumps(compact_database(args.source, args.destination), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
