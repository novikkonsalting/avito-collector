from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import DB_SCHEMA_VERSION


MIGRATIONS: dict[int, str] = {
    1: """
CREATE TABLE IF NOT EXISTS schema_meta(version INTEGER NOT NULL, applied_at TEXT NOT NULL, notes TEXT);
CREATE TABLE IF NOT EXISTS sellers(seller_key TEXT PRIMARY KEY,seller_id TEXT,seller_url TEXT NOT NULL,identity_quality TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,seller_key TEXT NOT NULL,status TEXT NOT NULL,started_at TEXT NOT NULL,finished_at TEXT,resumed_at TEXT,collector_version TEXT NOT NULL,extraction_semantic_version TEXT NOT NULL,requested_scope_json TEXT NOT NULL,error TEXT,FOREIGN KEY(seller_key) REFERENCES sellers(seller_key));
CREATE TABLE IF NOT EXISTS contour_snapshots(snapshot_id TEXT PRIMARY KEY,run_id TEXT NOT NULL,contour TEXT NOT NULL,state TEXT NOT NULL,history_eligible INTEGER NOT NULL,history_reason TEXT NOT NULL,quality_json TEXT NOT NULL,data_json TEXT NOT NULL,created_at TEXT NOT NULL,semantic_version TEXT NOT NULL,UNIQUE(run_id,contour),FOREIGN KEY(run_id) REFERENCES runs(run_id));
CREATE TABLE IF NOT EXISTS reference_snapshots(seller_key TEXT NOT NULL,contour TEXT NOT NULL,snapshot_id TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(seller_key,contour),FOREIGN KEY(snapshot_id) REFERENCES contour_snapshots(snapshot_id));
CREATE TABLE IF NOT EXISTS history_events(event_id TEXT PRIMARY KEY,event_fingerprint TEXT NOT NULL UNIQUE,seller_key TEXT NOT NULL,contour TEXT NOT NULL,event_type TEXT NOT NULL,entity_key TEXT,current_snapshot_id TEXT NOT NULL,reference_snapshot_id TEXT,event_reason TEXT NOT NULL,event_json TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checkpoints(run_id TEXT NOT NULL,contour TEXT NOT NULL,checkpoint_json TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(run_id,contour));
CREATE TABLE IF NOT EXISTS migration_notes(id INTEGER PRIMARY KEY AUTOINCREMENT,from_version INTEGER,to_version INTEGER,note TEXT,created_at TEXT NOT NULL);
""",
    2: """
CREATE TABLE IF NOT EXISTS item_observations(run_id TEXT NOT NULL,item_id TEXT NOT NULL,item_json TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(run_id,item_id));
CREATE TABLE IF NOT EXISTS review_observations(run_id TEXT NOT NULL,review_key TEXT NOT NULL,review_json TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(run_id,review_key));
CREATE TABLE IF NOT EXISTS seller_observations(run_id TEXT PRIMARY KEY,seller_json TEXT NOT NULL,created_at TEXT NOT NULL);
""",
    3: """
CREATE TABLE IF NOT EXISTS visual_observations(run_id TEXT NOT NULL,entity_type TEXT NOT NULL,entity_key TEXT NOT NULL,role TEXT NOT NULL,file_path TEXT,visual_hash TEXT,hash_method TEXT,metadata_json TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(run_id,entity_type,entity_key,role));
CREATE INDEX IF NOT EXISTS idx_runs_seller ON runs(seller_key,started_at);
CREATE INDEX IF NOT EXISTS idx_history_seller ON history_events(seller_key,created_at);
""",
    4: """
CREATE TABLE IF NOT EXISTS detailed_item_observations(run_id TEXT NOT NULL,item_id TEXT NOT NULL,item_json TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(run_id,item_id));
CREATE INDEX IF NOT EXISTS idx_snapshots_run ON contour_snapshots(run_id,contour);
CREATE INDEX IF NOT EXISTS idx_checkpoints_run ON checkpoints(run_id,updated_at);
""",
    5: """
CREATE TABLE IF NOT EXISTS run_resume_events(id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,resumed_at TEXT NOT NULL,FOREIGN KEY(run_id) REFERENCES runs(run_id));
CREATE INDEX IF NOT EXISTS idx_run_resume_events ON run_resume_events(run_id,resumed_at);
""",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        current = self.schema_version()
        if current > DB_SCHEMA_VERSION:
            self.conn.close()
            raise RuntimeError(
                f"Unsupported database schema {current}; collector supports <= {DB_SCHEMA_VERSION}"
            )
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self):
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def schema_version(self) -> int:
        try:
            row = self.conn.execute("SELECT MAX(version) v FROM schema_meta").fetchone()
            return int(row["v"] or 0)
        except sqlite3.OperationalError:
            return 0

    def migrate(self) -> None:
        current = self.schema_version()
        if current > DB_SCHEMA_VERSION:
            raise RuntimeError(
                f"Unsupported database schema {current}; collector supports <= {DB_SCHEMA_VERSION}"
            )
        original = current
        for version in range(current + 1, DB_SCHEMA_VERSION + 1):
            try:
                # Explicit transaction keeps each schema migration atomic.
                self.conn.executescript("BEGIN IMMEDIATE;\n" + MIGRATIONS[version])
                self.conn.execute(
                    "INSERT INTO schema_meta(version,applied_at,notes) VALUES(?,?,?)",
                    (version, now(), f"migration {version}"),
                )
                if version == 4 and original and original < 4:
                    self.conn.execute(
                        "INSERT INTO migration_notes(from_version,to_version,note,created_at) VALUES(?,?,?,?)",
                        (
                            original,
                            4,
                            "Legacy item_observations are retained as-is. Their rows are not guessed/copied into detailed_item_observations because older rows may conflate catalog and detail semantics.",
                            now(),
                        ),
                    )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        self.integrity_check()

    def integrity_check(self) -> bool:
        row = self.conn.execute("PRAGMA integrity_check").fetchone()[0]
        if row != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {row}")
        return True

    def upsert_seller(
        self,
        seller_key: str,
        seller_url: str,
        seller_id: str | None = None,
        identity_quality: str = "LOW",
    ) -> None:
        ts = now()
        self.conn.execute(
            """
            INSERT INTO sellers(seller_key,seller_id,seller_url,identity_quality,created_at,updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(seller_key) DO UPDATE SET
                seller_id=COALESCE(excluded.seller_id,sellers.seller_id),
                seller_url=excluded.seller_url,
                identity_quality=CASE
                    WHEN sellers.identity_quality='HIGH' THEN sellers.identity_quality
                    ELSE excluded.identity_quality
                END,
                updated_at=excluded.updated_at
            """,
            (seller_key, seller_id, seller_url, identity_quality, ts, ts),
        )
        self.conn.commit()

    def create_run(
        self,
        run_id: str,
        seller_key: str,
        status: str,
        collector_version: str,
        semantic_version: str,
        requested_scope: dict,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO runs(run_id,seller_key,status,started_at,collector_version,extraction_semantic_version,requested_scope_json)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                run_id,
                seller_key,
                status,
                now(),
                collector_version,
                semantic_version,
                json.dumps(requested_scope, ensure_ascii=False),
            ),
        )
        self.conn.commit()

    def update_run(
        self,
        run_id: str,
        status: str,
        *,
        finished: bool = False,
        error: str | None = None,
        resumed: bool = False,
    ) -> None:
        fields = ["status=?"]
        values: list[object] = [status]
        if finished:
            fields.append("finished_at=?")
            values.append(now())
        resume_ts = None
        if resumed:
            resume_ts = now()
            fields.append("resumed_at=?")
            values.append(resume_ts)
        if error is not None:
            fields.append("error=?")
            values.append(error)
        values.append(run_id)
        with self.tx() as conn:
            conn.execute(f"UPDATE runs SET {','.join(fields)} WHERE run_id=?", values)
            if resume_ts is not None:
                conn.execute("INSERT INTO run_resume_events(run_id,resumed_at) VALUES(?,?)", (run_id, resume_ts))

    def get_run(self, run_id: str):
        return self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()

    def save_snapshot(
        self,
        run_id: str,
        contour: str,
        quality: dict,
        data: dict,
        semantic_version: str,
    ) -> str:
        snapshot_id = f"{run_id}:{contour}"
        payload = json.dumps(data, ensure_ascii=False)
        quality_json = json.dumps(quality, ensure_ascii=False)
        # A COMPLETE contour is final for this run; history-linked snapshots are immutable as well.
        existing = self.conn.execute("SELECT state FROM contour_snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        if existing and existing["state"] == "COMPLETE":
            return snapshot_id
        locked = self.conn.execute(
            """
            SELECT 1 FROM reference_snapshots WHERE snapshot_id=?
            UNION
            SELECT 1 FROM history_events WHERE current_snapshot_id=? OR reference_snapshot_id=?
            LIMIT 1
            """,
            (snapshot_id, snapshot_id, snapshot_id),
        ).fetchone()
        if locked:
            return snapshot_id
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO contour_snapshots(
                    snapshot_id,run_id,contour,state,history_eligible,history_reason,
                    quality_json,data_json,created_at,semantic_version
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(run_id,contour) DO UPDATE SET
                    state=excluded.state,
                    history_eligible=excluded.history_eligible,
                    history_reason=excluded.history_reason,
                    quality_json=excluded.quality_json,
                    data_json=excluded.data_json,
                    created_at=excluded.created_at,
                    semantic_version=excluded.semantic_version
                """,
                (
                    snapshot_id,
                    run_id,
                    contour,
                    quality["state"],
                    int(quality["history_eligible"]),
                    quality["history_reason"],
                    quality_json,
                    payload,
                    now(),
                    semantic_version,
                ),
            )
        return snapshot_id

    def snapshot(self, snapshot_id: str):
        return self.conn.execute(
            "SELECT * FROM contour_snapshots WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()

    def snapshot_for_run(self, run_id: str, contour: str):
        return self.conn.execute(
            "SELECT * FROM contour_snapshots WHERE run_id=? AND contour=?",
            (run_id, contour),
        ).fetchone()

    def snapshot_locked(self, snapshot_id: str) -> bool:
        return bool(
            self.conn.execute(
                """
                SELECT 1 FROM reference_snapshots WHERE snapshot_id=?
                UNION
                SELECT 1 FROM history_events WHERE current_snapshot_id=? OR reference_snapshot_id=?
                LIMIT 1
                """,
                (snapshot_id, snapshot_id, snapshot_id),
            ).fetchone()
        )

    def reference(self, seller_key: str, contour: str):
        return self.conn.execute(
            """
            SELECT cs.*
            FROM reference_snapshots r
            JOIN contour_snapshots cs ON cs.snapshot_id=r.snapshot_id
            WHERE r.seller_key=? AND r.contour=?
            """,
            (seller_key, contour),
        ).fetchone()

    def commit_history(
        self,
        seller_key: str,
        contour: str,
        current_snapshot_id: str,
        events: list[dict],
        expected_reference_snapshot_id: str | None | object = "__ANY__",
    ) -> str | None:
        current = self.snapshot(current_snapshot_id)
        if not current or not current["history_eligible"]:
            raise ValueError("Only history-eligible snapshot may advance reference")
        reference = self.reference(seller_key, contour)
        reference_id = reference["snapshot_id"] if reference else None
        if reference and reference["semantic_version"] != current["semantic_version"]:
            baseline_only = bool(events) and all(e.get("event_type") == "BASELINE_CREATED" for e in events)
            if not baseline_only:
                raise ValueError(
                    "Incompatible extraction semantics require a baseline-only history commit: reference="
                    f"{reference['semantic_version']} current={current['semantic_version']}"
                )
        if expected_reference_snapshot_id != "__ANY__" and reference_id != expected_reference_snapshot_id:
            raise RuntimeError(
                f"Reference changed concurrently: expected {expected_reference_snapshot_id}, got {reference_id}"
            )
        with self.tx() as conn:
            tx_ref_row = conn.execute(
                "SELECT snapshot_id FROM reference_snapshots WHERE seller_key=? AND contour=?",
                (seller_key, contour),
            ).fetchone()
            tx_ref = tx_ref_row["snapshot_id"] if tx_ref_row else None
            if expected_reference_snapshot_id != "__ANY__" and tx_ref != expected_reference_snapshot_id:
                raise RuntimeError(
                    "Reference changed concurrently in transaction: "
                    f"expected {expected_reference_snapshot_id}, got {tx_ref}"
                )
            for event in events:
                event_id = event.get("event_id") or str(uuid.uuid4())
                fingerprint = hashlib.sha256(
                    f"{event['event_type']}|{event.get('entity_key') or ''}|{current_snapshot_id}".encode()
                ).hexdigest()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO history_events(
                        event_id,event_fingerprint,seller_key,contour,event_type,entity_key,
                        current_snapshot_id,reference_snapshot_id,event_reason,event_json,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        event_id,
                        fingerprint,
                        seller_key,
                        contour,
                        event["event_type"],
                        event.get("entity_key"),
                        current_snapshot_id,
                        reference_id,
                        event["event_reason"],
                        json.dumps(event, ensure_ascii=False),
                        now(),
                    ),
                )
            conn.execute(
                """
                INSERT INTO reference_snapshots(seller_key,contour,snapshot_id,updated_at)
                VALUES(?,?,?,?)
                ON CONFLICT(seller_key,contour) DO UPDATE SET
                    snapshot_id=excluded.snapshot_id,
                    updated_at=excluded.updated_at
                """,
                (seller_key, contour, current_snapshot_id, now()),
            )
        return reference_id

    def save_checkpoint(self, run_id: str, contour: str, data: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO checkpoints(run_id,contour,checkpoint_json,updated_at)
            VALUES(?,?,?,?)
            ON CONFLICT(run_id,contour) DO UPDATE SET
                checkpoint_json=excluded.checkpoint_json,
                updated_at=excluded.updated_at
            """,
            (run_id, contour, json.dumps(data, ensure_ascii=False), now()),
        )
        self.conn.commit()

    def checkpoint(self, run_id: str, contour: str):
        return self.conn.execute(
            "SELECT * FROM checkpoints WHERE run_id=? AND contour=?", (run_id, contour)
        ).fetchone()

    def clear_checkpoint(self, run_id: str, contour: str) -> None:
        self.conn.execute(
            "DELETE FROM checkpoints WHERE run_id=? AND contour=?", (run_id, contour)
        )
        self.conn.commit()

    def save_item(self, run_id: str, item_id: str, data: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO item_observations(run_id,item_id,item_json,created_at)
            VALUES(?,?,?,?)
            ON CONFLICT(run_id,item_id) DO UPDATE SET item_json=excluded.item_json
            """,
            (run_id, item_id, json.dumps(data, ensure_ascii=False), now()),
        )
        self.conn.commit()

    def save_detailed_item(self, run_id: str, item_id: str, data: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO detailed_item_observations(run_id,item_id,item_json,created_at)
            VALUES(?,?,?,?)
            ON CONFLICT(run_id,item_id) DO UPDATE SET item_json=excluded.item_json
            """,
            (run_id, item_id, json.dumps(data, ensure_ascii=False), now()),
        )
        self.conn.commit()

    def save_review(self, run_id: str, key: str, data: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO review_observations(run_id,review_key,review_json,created_at)
            VALUES(?,?,?,?)
            ON CONFLICT(run_id,review_key) DO UPDATE SET review_json=excluded.review_json
            """,
            (run_id, key, json.dumps(data, ensure_ascii=False), now()),
        )
        self.conn.commit()

    def save_seller_obs(self, run_id: str, data: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO seller_observations(run_id,seller_json,created_at)
            VALUES(?,?,?)
            ON CONFLICT(run_id) DO UPDATE SET seller_json=excluded.seller_json
            """,
            (run_id, json.dumps(data, ensure_ascii=False), now()),
        )
        self.conn.commit()

    def save_visual(
        self,
        run_id: str,
        entity_type: str,
        entity_key: str,
        role: str,
        file_path: str | None,
        visual_hash: str | None,
        method: str | None,
        metadata: dict,
    ) -> None:
        # Resume may improve UNKNOWN visual metadata, but must not overwrite a known hash/path with NULL.
        self.conn.execute(
            """
            INSERT INTO visual_observations(
                run_id,entity_type,entity_key,role,file_path,visual_hash,hash_method,metadata_json,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id,entity_type,entity_key,role) DO UPDATE SET
                file_path=COALESCE(visual_observations.file_path,excluded.file_path),
                visual_hash=COALESCE(visual_observations.visual_hash,excluded.visual_hash),
                hash_method=COALESCE(visual_observations.hash_method,excluded.hash_method),
                metadata_json=CASE WHEN visual_observations.visual_hash IS NULL THEN excluded.metadata_json ELSE visual_observations.metadata_json END
            """,
            (
                run_id,
                entity_type,
                entity_key,
                role,
                file_path,
                visual_hash,
                method,
                json.dumps(metadata, ensure_ascii=False),
                now(),
            ),
        )
        self.conn.commit()

    def history_for_run(self, run_id: str):
        return self.conn.execute(
            "SELECT * FROM history_events WHERE current_snapshot_id LIKE ? ORDER BY created_at",
            (run_id + ":%",),
        ).fetchall()

    def catalog_item_dicts(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT item_json FROM item_observations WHERE run_id=? ORDER BY created_at,item_id",
            (run_id,),
        ).fetchall()
        return [json.loads(row["item_json"]) for row in rows]

    def detailed_item_dicts(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT item_json FROM detailed_item_observations WHERE run_id=? ORDER BY created_at,item_id",
            (run_id,),
        ).fetchall()
        return [json.loads(row["item_json"]) for row in rows]

    def review_dicts(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT review_json FROM review_observations WHERE run_id=? ORDER BY created_at,review_key",
            (run_id,),
        ).fetchall()
        return [json.loads(row["review_json"]) for row in rows]
