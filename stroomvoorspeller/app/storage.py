"""Local durable storage for the Stroomvoorspeller Home Assistant App.

All timestamps are stored as UTC ISO-8601 strings with an explicit ``Z``. A
price row always identifies one 15 minute interval and its originating tariff
entity. Hourly history is stored separately and can never be mistaken for a
measured quarter.
"""
from __future__ import annotations

import json
import base64
import hashlib
import os
import sqlite3
import threading
import zlib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

UTC = timezone.utc
RETENTION_DAYS = 180
COMPACT_VERSION = 3
SHARE_DATABASE_DIR = Path('/share/stroomvoorspeller')
MEDIA_DATABASE_DIR = Path('/media/stroomvoorspeller')
_SNAPSHOT_ZLIB_V1 = b"\x01"

_COMPACT_POINTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS forecast_point_runs (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL UNIQUE REFERENCES forecast_runs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS forecast_point_details (
  id INTEGER PRIMARY KEY, source TEXT NOT NULL, quality TEXT NOT NULL, reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_point_details_reason ON forecast_point_details(source,quality,reason);
CREATE UNIQUE INDEX IF NOT EXISTS idx_point_details_without_reason ON forecast_point_details(source,quality) WHERE reason IS NULL;
CREATE TABLE IF NOT EXISTS forecast_point_values (
  run_key INTEGER NOT NULL REFERENCES forecast_point_runs(id) ON DELETE CASCADE,
  start_utc TEXT NOT NULL, end_utc TEXT NOT NULL, price REAL, lower_price REAL, upper_price REAL,
  detail_id INTEGER NOT NULL REFERENCES forecast_point_details(id),
  PRIMARY KEY(run_key,start_utc)
) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS forecast_points AS
  SELECT r.run_id,p.start_utc,p.end_utc,p.price,p.lower_price,p.upper_price,d.source,d.quality,d.reason
  FROM forecast_point_runs r JOIN forecast_point_values p ON p.run_key=r.id
  JOIN forecast_point_details d ON d.id=p.detail_id;
"""

_LEGACY_POINTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS forecast_points (
  run_id TEXT NOT NULL REFERENCES forecast_runs(id) ON DELETE CASCADE,
  start_utc TEXT NOT NULL, end_utc TEXT NOT NULL, price REAL,
  lower_price REAL, upper_price REAL, source TEXT NOT NULL,
  quality TEXT NOT NULL, reason TEXT, PRIMARY KEY(run_id, start_utc)
) WITHOUT ROWID;
"""


def _encode_snapshot(raw: str) -> str | bytes:
    data = raw.encode("utf-8")
    packed = _SNAPSHOT_ZLIB_V1 + hashlib.sha256(data).digest() + zlib.compress(data)
    return packed if len(packed) < len(data) else raw


def _snapshot_text(raw: str | bytes) -> str:
    if isinstance(raw, str):
        return raw
    if raw[:1] != _SNAPSHOT_ZLIB_V1:
        raise ValueError("Onbekend formaat van bronopname")
    try:
        data = zlib.decompress(raw[33:])
    except zlib.error as exc:
        raise ValueError("Bronopname is beschadigd") from exc
    if hashlib.sha256(data).digest() != raw[1:33]:
        raise ValueError("Controle van bronopname mislukt")
    return data.decode("utf-8")


def decode_snapshot_payload(raw: str | bytes) -> Any:
    return json.loads(_snapshot_text(raw))


def price_archive_key(entity_id: str, price_field: str = "tax_included",
                      tariff_unit: str | None = None) -> str:
    """Return the durable namespace for one entity/field/unit price series."""
    return f"{entity_id}|price_field={price_field}|unit={tariff_unit or 'unspecified'}"


def utc_iso(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class Store:
    """SQLite repository. Production callers pass ``/data`` via DATA_DIR."""

    def __init__(self, data_dir: str | Path | None = None, *, database_dir: str | Path | None = None):
        self.data_dir = Path(data_dir or os.environ.get("DATA_DIR", "/data"))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        configured_db = database_dir or (os.environ.get("DATABASE_DIR") if data_dir is None else None)
        if configured_db:
            db_dir = Path(configured_db)
            if data_dir is None and db_dir == SHARE_DATABASE_DIR:
                if not SHARE_DATABASE_DIR.parent.is_mount():
                    raise RuntimeError("De Home Assistant-sharemap is niet gekoppeld; database wordt niet op een tijdelijke locatie aangemaakt")
                if not MEDIA_DATABASE_DIR.parent.is_mount() and not (db_dir / "stroomvoorspeller.sqlite3").exists():
                    raise RuntimeError("De Home Assistant-mediamap is niet gekoppeld; een bestaande database kan niet worden gecontroleerd")
            db_dir.mkdir(parents=True, exist_ok=True)
            self.path = db_dir / "stroomvoorspeller.sqlite3"
            legacy_paths = [self.data_dir / "stroomvoorspeller.sqlite3"]
            if data_dir is None and db_dir == SHARE_DATABASE_DIR:
                legacy_paths.insert(0, MEDIA_DATABASE_DIR / "stroomvoorspeller.sqlite3")
            if not self.path.exists():
                for legacy in legacy_paths:
                    if legacy.exists():
                        self._migrate_database(legacy, self.path)
                        break
        else:
            self.path = self.data_dir / "stroomvoorspeller.sqlite3"
        self._lock = threading.RLock()
        self._init_db()

    @staticmethod
    def _migrate_database(source: Path, destination: Path) -> None:
        # SQLite backup includes committed WAL pages. Publish only after verification.
        temporary = destination.with_name(destination.name + ".migration")
        try:
            temporary.unlink(missing_ok=True)
            with sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=20) as old:
                with sqlite3.connect(temporary, timeout=20) as new:
                    old.backup(new)
                    if new.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("De gemigreerde database is niet intact")
            with temporary.open("rb") as persisted:
                os.fsync(persisted.fileno())
            os.replace(temporary, destination)
            directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(directory_fd)
            finally: os.close(directory_fd)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        # The destination is durable and verified; remove the old app copy and WAL.
        for suffix in ("-wal", "-shm", "-journal", ""):
            Path(str(source) + suffix).unlink(missing_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=20000")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            new_database = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone() is None
            if version > COMPACT_VERSION:
                raise ValueError("Deze Stroomvoorspeller-versie kan het databaseformaat niet openen")
            db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS forecast_quality (scope TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings (
              key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quarter_prices (
              entity_id TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
              price REAL NOT NULL, unit TEXT NOT NULL, source TEXT NOT NULL,
              observed_at TEXT NOT NULL, published_at TEXT, quality TEXT NOT NULL DEFAULT 'valid',
              PRIMARY KEY(entity_id, start_utc), CHECK(end_utc > start_utc)
            );
            CREATE INDEX IF NOT EXISTS idx_prices_start ON quarter_prices(start_utc);
            CREATE TABLE IF NOT EXISTS quarter_price_revisions (
              entity_id TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
              price REAL NOT NULL, unit TEXT NOT NULL, source TEXT NOT NULL,
              observed_at TEXT NOT NULL, published_at TEXT, quality TEXT NOT NULL DEFAULT 'valid',
              PRIMARY KEY(entity_id,start_utc,observed_at), CHECK(end_utc > start_utc)
            );
            CREATE INDEX IF NOT EXISTS idx_price_revisions_asof ON quarter_price_revisions(entity_id,observed_at,start_utc);
            CREATE TABLE IF NOT EXISTS hourly_history (
              entity_id TEXT NOT NULL, start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
              price REAL NOT NULL, unit TEXT NOT NULL, source TEXT NOT NULL,
              observed_at TEXT NOT NULL, PRIMARY KEY(entity_id, start_utc)
            );
            CREATE TABLE IF NOT EXISTS input_snapshots (
              id INTEGER PRIMARY KEY AUTOINCREMENT, issued_at TEXT NOT NULL,
              source TEXT NOT NULL, payload_json TEXT NOT NULL, error TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_snapshots_issued ON input_snapshots(issued_at);
            CREATE INDEX IF NOT EXISTS idx_snapshots_source_issued ON input_snapshots(source,issued_at,id);
            CREATE TABLE IF NOT EXISTS forecast_runs (
              id TEXT PRIMARY KEY, issued_at TEXT NOT NULL, model_version TEXT NOT NULL,
              quality TEXT NOT NULL, reasons_json TEXT NOT NULL, inputs_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_runs_issued ON forecast_runs(issued_at);
            CREATE INDEX IF NOT EXISTS idx_runs_version_issued ON forecast_runs(model_version,issued_at);
            CREATE TABLE IF NOT EXISTS forecast_history_chunks (
              id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE, payload BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS forecast_history_refs (
              run_id TEXT NOT NULL REFERENCES forecast_runs(id) ON DELETE CASCADE,
              position INTEGER NOT NULL,
              chunk_id INTEGER NOT NULL REFERENCES forecast_history_chunks(id),
              PRIMARY KEY(run_id, position)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS idx_history_refs_chunk ON forecast_history_refs(chunk_id);
            CREATE TRIGGER IF NOT EXISTS delete_unreferenced_forecast_history
            AFTER DELETE ON forecast_history_refs BEGIN
              DELETE FROM forecast_history_chunks WHERE id=OLD.chunk_id
                AND NOT EXISTS (SELECT 1 FROM forecast_history_refs WHERE chunk_id=OLD.chunk_id);
            END;
            CREATE TABLE IF NOT EXISTS weather_blobs (
              id INTEGER PRIMARY KEY, digest BLOB UNIQUE NOT NULL, payload BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS forecast_weather_refs (
              run_id TEXT PRIMARY KEY REFERENCES forecast_runs(id) ON DELETE CASCADE,
              blob_id INTEGER NOT NULL REFERENCES weather_blobs(id)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS idx_weather_refs_blob ON forecast_weather_refs(blob_id);
            CREATE TRIGGER IF NOT EXISTS delete_unused_weather AFTER DELETE ON forecast_weather_refs BEGIN
              DELETE FROM weather_blobs WHERE id=OLD.blob_id
                AND NOT EXISTS (SELECT 1 FROM forecast_weather_refs WHERE blob_id=OLD.blob_id);
            END;
            CREATE TABLE IF NOT EXISTS epex_evidence_blocks (
              id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE, payload BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS epex_evidence_refs (
              run_id TEXT NOT NULL REFERENCES forecast_runs(id) ON DELETE CASCADE,
              kind TEXT NOT NULL CHECK(kind IN ('training_blocks','target_blocks')),
              position INTEGER NOT NULL,
              block_id INTEGER NOT NULL REFERENCES epex_evidence_blocks(id),
              PRIMARY KEY(run_id,kind,position)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS idx_epex_evidence_block ON epex_evidence_refs(block_id);
            CREATE TRIGGER IF NOT EXISTS delete_unused_epex_evidence AFTER DELETE ON epex_evidence_refs BEGIN
              DELETE FROM epex_evidence_blocks WHERE id=OLD.block_id
                AND NOT EXISTS (SELECT 1 FROM epex_evidence_refs WHERE block_id=OLD.block_id);
            END;
            CREATE TABLE IF NOT EXISTS source_status (
              source TEXT PRIMARY KEY, last_success TEXT, last_attempt TEXT,
              error TEXT, detail_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS season_daily (
              day TEXT NOT NULL, method TEXT NOT NULL, model_version TEXT NOT NULL,
              lead_days INTEGER NOT NULL, n INTEGER NOT NULL, total_error REAL NOT NULL, total_bias REAL NOT NULL,
              PRIMARY KEY(day,method,model_version,lead_days)
            ) WITHOUT ROWID;
            """ + (
                _COMPACT_POINTS_SCHEMA + f"PRAGMA user_version={COMPACT_VERSION};" if new_database else
                _LEGACY_POINTS_SCHEMA if version < COMPACT_VERSION else ""
            ))

    def read_quality(self, scope):
        with closing(self._connect()) as db:
            row = db.execute("SELECT payload FROM forecast_quality WHERE scope=?", (scope,)).fetchone()
        return json.loads(row[0]) if row else None

    def write_quality(self, scope, quality):
        with self._lock, closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO forecast_quality VALUES(?,?)",
                       (scope, json.dumps(quality, allow_nan=False)))

    def get_settings(self) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute("SELECT key,value_json FROM settings").fetchall()
        return {r["key"]: json.loads(r["value_json"]) for r in rows}

    def set_settings(self, values: Mapping[str, Any]) -> dict[str, Any]:
        now = utc_iso(datetime.now(UTC))
        with self._lock, self._connect() as db:
            for key, value in values.items():
                db.execute("INSERT INTO settings(key,value_json,updated_at) VALUES(?,?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                           (key, json.dumps(value, separators=(",", ":"), allow_nan=False), now))
        return self.get_settings()

    def upsert_quarters(self, rows: Iterable[Mapping[str, Any]], *, count_changed=False) -> int:
        items = []
        changed = 0
        for r in rows:
            start, end = utc_iso(r["start_utc"]), utc_iso(r["end_utc"])
            if datetime.fromisoformat(end.replace("Z", "+00:00")) - datetime.fromisoformat(start.replace("Z", "+00:00")) != timedelta(minutes=15):
                raise ValueError("quarter interval must be exactly 15 minutes")
            price = float(r["price"])
            if not (-100_000 <= price <= 100_000):
                raise ValueError("price outside accepted numeric bounds")
            items.append((str(r["entity_id"]), start, end, price, str(r.get("unit", "")),
                          str(r.get("source", "forecast")), utc_iso(r["observed_at"]),
                          utc_iso(r["published_at"]) if r.get("published_at") else None,
                          str(r.get("quality", "valid"))))
        with self._lock, self._connect() as db:
            for item in items:
                entity_id, start, end, price, unit, source, observed, published, quality = item
                old = db.execute("SELECT * FROM quarter_prices WHERE entity_id=? AND start_utc=?", (entity_id,start)).fetchone()
                # Repeated polls of an unchanged published price do not move its
                # first-seen/publication time forward. A changed value receives
                # a new immutable point-in-time revision.
                if old and old["price"] == price and old["unit"] == unit and old["end_utc"] == end:
                    published = old["published_at"]
                    if old["source"] == source and old["quality"] == quality:
                        continue
                changed += 1
                revision = (entity_id,start,end,price,unit,source,observed,published,quality)
                db.execute("INSERT OR IGNORE INTO quarter_price_revisions VALUES(?,?,?,?,?,?,?,?,?)", revision)
                db.execute("""INSERT INTO quarter_prices(entity_id,start_utc,end_utc,price,unit,source,observed_at,published_at,quality)
                  VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(entity_id,start_utc) DO UPDATE SET
                  end_utc=excluded.end_utc,price=excluded.price,unit=excluded.unit,source=excluded.source,
                  observed_at=excluded.observed_at,published_at=excluded.published_at,quality=excluded.quality""", revision)
        return changed if count_changed else len(items)

    def upsert_hourly(self, rows: Iterable[Mapping[str, Any]]) -> int:
        items = [(str(r["entity_id"]), utc_iso(r["start_utc"]), utc_iso(r["end_utc"]), float(r["price"]),
                  str(r.get("unit", "")), str(r.get("source", "history_api")), utc_iso(r["observed_at"])) for r in rows]
        with self._lock, self._connect() as db:
            db.executemany("""INSERT INTO hourly_history VALUES(?,?,?,?,?,?,?) ON CONFLICT(entity_id,start_utc)
              DO UPDATE SET end_utc=excluded.end_utc,price=excluded.price,unit=excluded.unit,
              source=excluded.source,observed_at=excluded.observed_at""", items)
        return len(items)

    def quarters(self, entity_id: str, start: datetime | None = None, end: datetime | None = None,
                 *, as_of: datetime | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM quarter_prices WHERE entity_id=?"
        args: list[Any] = [entity_id]
        if start:
            sql += " AND start_utc>=?"; args.append(utc_iso(start))
        if end:
            sql += " AND start_utc<?"; args.append(utc_iso(end))
        if as_of:
            # Immutable revisions make as-of reads stable after later updates.
            with self._connect() as db:
                rows = db.execute("""SELECT r.* FROM quarter_price_revisions r
                    JOIN (SELECT entity_id,start_utc,MAX(observed_at) observed_at
                          FROM quarter_price_revisions WHERE entity_id=? AND observed_at<=?
                          GROUP BY entity_id,start_utc) latest
                    ON latest.entity_id=r.entity_id AND latest.start_utc=r.start_utc AND latest.observed_at=r.observed_at
                    WHERE r.entity_id=? AND r.start_utc>=COALESCE(?,r.start_utc)
                      AND r.start_utc<COALESCE(?, '9999-12-31T00:00:00Z')
                      AND (r.published_at IS NULL OR r.published_at<=?) ORDER BY r.start_utc""",
                    (entity_id,utc_iso(as_of),entity_id,utc_iso(start) if start else None,
                     utc_iso(end) if end else None,utc_iso(as_of))).fetchall()
            return [dict(r) for r in rows]
        sql += " ORDER BY start_utc"
        with self._connect() as db:
            rows = db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def hourly(self, entity_id: str, start: datetime | None = None, end: datetime | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM hourly_history WHERE entity_id=?"; args: list[Any] = [entity_id]
        if start: sql += " AND start_utc>=?"; args.append(utc_iso(start))
        if end: sql += " AND start_utc<?"; args.append(utc_iso(end))
        sql += " ORDER BY start_utc"
        with self._connect() as db: rows = db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def save_snapshot(self, issued_at: datetime, source: str, payload: Any, error: str | None = None) -> int:
        raw = json.dumps(payload, separators=(",", ":"), allow_nan=False)
        with self._lock, self._connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] >= COMPACT_VERSION:
                raw = _encode_snapshot(raw)
            cur = db.execute("INSERT INTO input_snapshots(issued_at,source,payload_json,error) VALUES(?,?,?,?)",
                             (utc_iso(issued_at), source, raw, error))
            return int(cur.lastrowid)

    def latest_snapshot(self, source: str, successful_only: bool = False, *, as_of: datetime | None = None) -> dict[str, Any] | None:
        with self._connect() as db:
            sql = "SELECT * FROM input_snapshots WHERE source=?"
            args = [source]
            if as_of is not None: sql += " AND issued_at<=?"; args.append(utc_iso(as_of))
            if successful_only: sql += " AND error IS NULL"
            sql += " ORDER BY issued_at DESC,id DESC LIMIT 1"
            row = db.execute(sql, args).fetchone()
        if not row:
            return None
        item = dict(row)
        item["payload"] = decode_snapshot_payload(item.pop("payload_json"))
        return item

    def save_forecast(self, run_id: str, issued_at: datetime, model_version: str, quality: str,
                      reasons: list[str], inputs: Mapping[str, Any], points: Iterable[Mapping[str, Any]]) -> None:
        compact_inputs = dict(inputs)
        weather = compact_inputs.get("weather_snapshot")
        if isinstance(weather, dict):
            del compact_inputs["weather_snapshot"]
            compact_inputs["weather_shared"] = True
        history = compact_inputs.pop("history", None)
        if history is not None:
            compact_inputs["history_chunked"] = True
        evidence = compact_inputs.get("epex_evidence")
        if evidence is not None:
            compact_inputs["epex_evidence"] = {
                key: value for key, value in evidence.items() if key not in {"training_blocks", "target_blocks"}
            }
            compact_inputs["epex_evidence_shared"] = True
        with self._lock, closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO forecast_runs VALUES(?,?,?,?,?,?)",
                       (run_id, utc_iso(issued_at), model_version, quality,
                        json.dumps(reasons, separators=(",", ":")),
                        json.dumps(compact_inputs, separators=(",", ":"), allow_nan=False, default=str)))
            if isinstance(weather, dict):
                self._save_weather(db, run_id, weather)
            if history is not None:
                self._save_forecast_history(db, run_id, history)
            if evidence is not None:
                self._save_epex_evidence(db, run_id, evidence)
            rows = [(utc_iso(p["start_utc"]), utc_iso(p["end_utc"]), p.get("price"), p.get("lower"), p.get("upper"),
                     str(p.get("source", "model")), str(p.get("quality", quality)), p.get("reason")) for p in points]
            if db.execute("PRAGMA user_version").fetchone()[0] < COMPACT_VERSION:
                db.executemany("INSERT INTO forecast_points VALUES(?,?,?,?,?,?,?,?,?)",
                               ((run_id, *row) for row in rows))
            elif rows:
                self._save_compact_points(db, run_id, rows)

    @staticmethod
    def _save_compact_points(db, run_id, rows):
        run_key = db.execute("INSERT INTO forecast_point_runs(run_id) VALUES(?)", (run_id,)).lastrowid
        details = {}
        for detail in dict.fromkeys(row[5:] for row in rows):
            db.execute("INSERT OR IGNORE INTO forecast_point_details(source,quality,reason) VALUES(?,?,?)", detail)
            details[detail] = db.execute(
                "SELECT id FROM forecast_point_details WHERE source=? AND quality=? AND reason IS ?", detail
            ).fetchone()[0]
        db.executemany("INSERT INTO forecast_point_values VALUES(?,?,?,?,?,?,?)",
                       ((run_key, *row[:5], details[row[5:]]) for row in rows))

    @staticmethod
    def _save_epex_evidence(db, run_id, evidence):
        for kind in ("training_blocks", "target_blocks"):
            for position, block in enumerate(evidence[kind]):
                raw = base64.b64decode(block, validate=True)
                digest = hashlib.sha256(raw).digest()
                row = db.execute("SELECT id FROM epex_evidence_blocks WHERE digest=?", (digest,)).fetchone()
                block_id = row[0] if row else db.execute(
                    "INSERT INTO epex_evidence_blocks(digest,payload) VALUES(?,?)", (digest, raw)
                ).lastrowid
                db.execute("INSERT INTO epex_evidence_refs VALUES(?,?,?,?)", (run_id, kind, position, block_id))

    @staticmethod
    def _save_weather(db, run_id, weather):
        raw = json.dumps(weather, separators=(",", ":"), sort_keys=True, allow_nan=False, default=str).encode()
        digest = hashlib.sha256(raw).digest()
        row = db.execute("SELECT id FROM weather_blobs WHERE digest=?", (digest,)).fetchone()
        blob_id = row[0] if row else db.execute("INSERT INTO weather_blobs(digest,payload) VALUES(?,?)",
                                               (digest, zlib.compress(raw))).lastrowid
        db.execute("INSERT INTO forecast_weather_refs VALUES(?,?)", (run_id, blob_id))

    @staticmethod
    def _read_weather(db, run_id, inputs):
        if inputs.pop("weather_shared", False):
            row = db.execute("SELECT b.payload FROM forecast_weather_refs r JOIN weather_blobs b ON b.id=r.blob_id "
                             "WHERE r.run_id=?", (run_id,)).fetchone()
            if row is None:
                raise ValueError("Gedeeld weerblok ontbreekt")
            inputs["weather_snapshot"] = json.loads(zlib.decompress(row[0]))

    @staticmethod
    def _save_forecast_history(db: sqlite3.Connection, run_id: str, history: Iterable[Mapping[str, Any]]) -> None:
        # Align on calendar days so rolling windows reuse all unchanged days.
        for position, (_, rows) in enumerate(groupby(history, key=lambda row: str(row.get("start_utc", ""))[:10])):
            packed = json.dumps(list(rows), separators=(",", ":"), sort_keys=True,
                                allow_nan=False, default=str).encode("utf-8")
            digest = hashlib.sha256(packed).digest()
            existing = db.execute("SELECT id FROM forecast_history_chunks WHERE digest=?", (digest,)).fetchone()
            chunk_id = existing["id"] if existing else db.execute(
                "INSERT INTO forecast_history_chunks(digest,payload) VALUES(?,?)",
                (digest, zlib.compress(packed)),
            ).lastrowid
            db.execute("INSERT INTO forecast_history_refs VALUES(?,?,?)", (run_id, position, chunk_id))

    @staticmethod
    def _decode_forecast_history(db: sqlite3.Connection, run_id: str, inputs: dict, *, include_history: bool = True,
                                 include_epex_evidence: bool = False) -> None:
        Store._read_weather(db, run_id, inputs)
        if inputs.pop("epex_evidence_shared", False) and include_epex_evidence:
            manifest = inputs["epex_evidence"]
            for kind in ("training_blocks", "target_blocks"):
                manifest[kind] = []
            refs = db.execute("""
                SELECT r.kind,b.digest,b.payload FROM epex_evidence_refs r
                JOIN epex_evidence_blocks b ON b.id=r.block_id WHERE r.run_id=? ORDER BY r.kind,r.position
            """, (run_id,))
            for kind, digest, raw in refs:
                if hashlib.sha256(raw).digest() != digest:
                    raise ValueError(f"Controle van Epex-invoer mislukt voor run {run_id}")
                manifest[kind].append(base64.b64encode(raw).decode("ascii"))
        chunked = inputs.pop("history_chunked", False)
        compressed = inputs.pop("history_zlib_b64", None)
        if not include_history:
            inputs.pop("history", None)
        elif chunked:
            chunks = db.execute("""SELECT c.payload FROM forecast_history_refs r
                JOIN forecast_history_chunks c ON c.id=r.chunk_id
                WHERE r.run_id=? ORDER BY r.position""", (run_id,))
            inputs["history"] = [row for chunk in chunks for row in json.loads(zlib.decompress(chunk["payload"]))]
        elif compressed:
            inputs["history"] = json.loads(zlib.decompress(base64.b64decode(compressed)))

    def latest_forecast(self, entity_id: str | None = None, price_field: str | None = None,
                        tariff_unit: str | None = None, *, method: str | None = None,
                        evaluation_mode: str = "live", model_version: str | None = None,
                        include_history: bool = True, include_points: bool = True, include_epex_evidence: bool = False,
                        since: datetime | None = None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        version_clause = " AND model_version=?" if model_version is not None else ""
        since_clause = " AND issued_at>=?" if since is not None else ""
        scope = ([model_version] if model_version is not None else []) + ([utc_iso(since)] if since is not None else [])
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            run = db.execute("""SELECT * FROM forecast_runs WHERE
                COALESCE(json_extract(inputs_json,'$.evaluation_mode'),'live')=?
                AND (? IS NULL OR COALESCE(json_extract(inputs_json,'$.method'),'local')=?)
                AND (? IS NULL OR json_extract(inputs_json,'$.tariff_entity')=?)
                AND (? IS NULL OR COALESCE(json_extract(inputs_json,'$.price_field'),'tax_included')=?)
                AND (? IS NULL OR json_extract(inputs_json,'$.tariff_unit')=?)
                """ + version_clause + since_clause + " ORDER BY issued_at DESC,rowid DESC LIMIT 1",
                (evaluation_mode, method, method, entity_id, entity_id, price_field, price_field,
                 tariff_unit, tariff_unit, *scope)).fetchone()
            if not run: return None, []
            points = db.execute("SELECT * FROM forecast_points WHERE run_id=? ORDER BY start_utc",
                                (run["id"],)).fetchall() if include_points else []
            d = dict(run); d["reasons"] = json.loads(d.pop("reasons_json")); d["inputs"] = json.loads(d.pop("inputs_json"))
            self._decode_forecast_history(db, run["id"], d["inputs"], include_history=include_history,
                                          include_epex_evidence=include_epex_evidence)
        return d, [dict(p) for p in points]

    def forecast_snapshots(self, entity_id: str | None = None,
                           since_issued: datetime | None = None,
                           price_field: str | None = None,
                           tariff_unit: str | None = None, *, method: str | None = None,
                           evaluation_mode: str = "live", model_version: str | None = None) -> list[dict[str, Any]]:
        """Return retained point-in-time input snapshots for walk-forward evaluation."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            if since_issued:
                runs = db.execute("SELECT * FROM forecast_runs WHERE issued_at>=? ORDER BY issued_at",
                                  (utc_iso(since_issued),))
            else:
                runs = db.execute("SELECT * FROM forecast_runs ORDER BY issued_at")
            result = []
            for row in runs:
                try:
                    inputs = json.loads(row["inputs_json"])
                    if inputs.get("evaluation_mode", "live") != evaluation_mode: continue
                    if method is not None and inputs.get("method", "local") != method: continue
                    if model_version is not None and row["model_version"] != model_version: continue
                    if entity_id is not None and inputs.get("tariff_entity") != entity_id: continue
                    if price_field is not None and inputs.get("price_field", "tax_included") != price_field: continue
                    if tariff_unit is not None and inputs.get("tariff_unit") != tariff_unit: continue
                    self._decode_forecast_history(db, row["id"], inputs)
                    # Backtests replay the normalized values passed to the model.
                    if "weather_model" in inputs:
                        inputs["weather"] = inputs.get("weather_model")
                    elif "weather_snapshot" in inputs:
                        inputs["weather"] = inputs.get("weather_snapshot")
                    result.append({"id": row["id"], "issued_at": row["issued_at"], "quality": row["quality"],
                                   "model_version": row["model_version"], "inputs": inputs, **inputs})
                except (ValueError, zlib.error):
                    continue
        return result

    def stored_forecasts(self, entity_id: str, since_issued: datetime,
                         price_field: str | None = None,
                         tariff_unit: str | None = None, **scope: Any) -> list[dict[str, Any]]:
        """Point-in-time snapshots paired with the exact predictions saved for each run."""
        snapshots = {s["id"]: s for s in self.forecast_snapshots(entity_id, since_issued, price_field, tariff_unit, **scope)}
        if not snapshots: return []
        with self._connect() as db:
            rows = db.execute("""SELECT r.id,r.issued_at,p.start_utc,p.end_utc,p.price,p.lower_price,p.upper_price
              FROM forecast_runs r JOIN forecast_points p ON p.run_id=r.id
              WHERE r.issued_at>=? ORDER BY r.issued_at,p.start_utc""", (utc_iso(since_issued),)).fetchall()
        by_issue: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if row["id"] in snapshots:
                by_issue.setdefault(row["id"], []).append(dict(row))
        return [{**snapshots[run_id], "points": by_issue.get(run_id, [])}
                for run_id in sorted(snapshots, key=lambda key: snapshots[key]["issued_at"])]

    def daily_stored_forecasts(self, entity_id: str, since_issued: datetime, ended_by: datetime,
                               price_field: str, tariff_unit: str,
                               timezone_name: str = "Europe/Amsterdam", *, method: str | None = None,
                               evaluation_mode: str = "live", model_version: str | None = None,
                               include_history: bool = False) -> list[dict[str, Any]]:
        """Return one point-in-time forecast per local day without inflating all snapshots.

        Run selection needs only issue timestamps and the three namespace
        fields. The compressed model history is deliberately not decoded.
        Selected runs' points are then fetched in one bounded query.
        """
        zone = ZoneInfo(timezone_name)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            version_clause = " AND model_version=?" if model_version is not None else ""
            candidates = db.execute("""SELECT id,issued_at FROM forecast_runs
                WHERE issued_at>=? AND issued_at<=?
                  AND json_extract(inputs_json,'$.tariff_entity')=?
                  AND COALESCE(json_extract(inputs_json,'$.price_field'),'tax_included')=?
                  AND (? IS NULL OR json_extract(inputs_json,'$.tariff_unit')=?)
                  AND COALESCE(json_extract(inputs_json,'$.evaluation_mode'),'live')=?
                  AND (? IS NULL OR COALESCE(json_extract(inputs_json,'$.method'),'local')=?)
                """ + version_clause + " ORDER BY issued_at,rowid DESC",
                (utc_iso(since_issued), utc_iso(ended_by), entity_id, price_field, tariff_unit, tariff_unit,
                 evaluation_mode, method, method, *([model_version] if model_version is not None else []))).fetchall()
            by_day: dict[Any, list[Any]] = {}
            for row in candidates:
                issued = datetime.fromisoformat(row["issued_at"].replace("Z", "+00:00"))
                by_day.setdefault(issued.astimezone(zone).date(), []).append(row)
            selected = []
            for day, rows in sorted(by_day.items()):
                noon = datetime.combine(day, datetime.min.time(), zone) + timedelta(hours=12)
                selected.append(min(rows, key=lambda row: (
                    abs((datetime.fromisoformat(row["issued_at"].replace("Z", "+00:00"))
                         - noon.astimezone(UTC)).total_seconds()), row["issued_at"])))
            if not selected:
                return []
            ids = [row["id"] for row in selected]
            placeholders = ",".join("?" for _ in ids)
            point_rows = db.execute(f"""SELECT run_id,start_utc,end_utc,price,lower_price,upper_price
                FROM forecast_points WHERE run_id IN ({placeholders}) ORDER BY start_utc""", ids).fetchall()
            histories = {}
            if include_history:
                for row in db.execute(f"SELECT id,inputs_json FROM forecast_runs WHERE id IN ({placeholders})", ids):
                    inputs = json.loads(row["inputs_json"])
                    self._decode_forecast_history(db, row["id"], inputs)
                    histories[row["id"]] = inputs.get("history", [])
        points_by_run: dict[str, list[dict[str, Any]]] = {}
        for row in point_rows:
            point = dict(row)
            point["lower"] = point.pop("lower_price")
            point["upper"] = point.pop("upper_price")
            points_by_run.setdefault(row["run_id"], []).append(point)
        result = [{"id": row["id"], "issued_at": row["issued_at"],
                   "points": points_by_run.get(row["id"], [])} for row in selected]
        if include_history:
            for run in result:
                run["history"] = histories[run["id"]]
        return result

    def common_daily_forecasts(self, entity_id, since, until, price_field, tariff_unit, versions, mode):
        """Choose a shared issue first, then one shared cohort per local day.

        Selecting each method's nearest-noon run independently can throw away
        valid common runs when methods have different update frequencies.
        Only metadata is scanned; histories are not decompressed.
        """
        if not versions: return {}
        zone = ZoneInfo("Europe/Amsterdam")
        with self._connect() as db:
            candidates = db.execute("""SELECT id,issued_at,model_version,
                COALESCE(json_extract(inputs_json,'$.method'),'local') AS method
                FROM forecast_runs WHERE issued_at>=? AND issued_at<=?
                AND json_extract(inputs_json,'$.tariff_entity')=?
                AND COALESCE(json_extract(inputs_json,'$.price_field'),'tax_included')=?
                AND (? IS NULL OR json_extract(inputs_json,'$.tariff_unit')=?)
                AND COALESCE(json_extract(inputs_json,'$.evaluation_mode'),'live')=?
                ORDER BY issued_at,rowid DESC""",
                (utc_iso(since),utc_iso(until),entity_id,price_field,tariff_unit,tariff_unit,mode)).fetchall()
            origins = {m: {} for m in versions}
            for row in candidates:
                method = row['method']
                if method in versions and row['model_version'] == versions[method]:
                    origins[method].setdefault(row['issued_at'], row['id'])
            shared = set.intersection(*(set(rows) for rows in origins.values()))
            by_day = {}
            for stamp in shared:
                issued = datetime.fromisoformat(stamp.replace('Z','+00:00'))
                day = issued.astimezone(zone).date()
                noon = datetime.combine(day,datetime.min.time(),zone)+timedelta(hours=12)
                priority = (abs((issued-noon).total_seconds()),stamp)
                if day not in by_day or priority < by_day[day][0]: by_day[day] = (priority, stamp)
            selected = [row[1] for _,row in sorted(by_day.items())]
            if not selected: return {m: [] for m in versions}
            ids = [origins[m][stamp] for m in versions for stamp in selected]
            marks = ','.join('?' for _ in ids)
            points = db.execute(f"SELECT run_id,start_utc,price FROM forecast_points WHERE run_id IN ({marks}) ORDER BY start_utc",ids).fetchall()
            grouped = {}
            for row in points: grouped.setdefault(row['run_id'],[]).append(dict(row))
            return {m: [{'issued_at':stamp,'points':grouped.get(origins[m][stamp],[])} for stamp in selected] for m in versions}

    def actual_quarters(self, entity_id: str, ended_by: datetime) -> dict[str, float]:
        """Final locally archived quarter prices whose complete interval ended by time."""
        end = utc_iso(ended_by)
        with self._connect() as db:
            rows = db.execute("SELECT start_utc,end_utc,price FROM quarter_prices "
                              "WHERE entity_id=? AND end_utc<=? AND quality IN ('valid','published') ORDER BY start_utc", (entity_id,end)).fetchall()
        return {row["start_utc"]: float(row["price"]) for row in rows}

    def published_quarters(self, entity_id: str, known_by: datetime, *, since: datetime | None = None) -> dict[str, float]:
        """Published tariffs known by this time, including future price intervals.

        Day-ahead tariffs can be compared with an earlier forecast as soon as
        Home Assistant publishes them; consumption of the quarter is irrelevant.
        """
        cutoff = utc_iso(known_by)
        lower = utc_iso(since) if since is not None else ""
        with self._connect() as db:
            rows = db.execute("SELECT start_utc,price FROM quarter_prices "
                              "WHERE entity_id=? AND quality IN ('valid','published') AND observed_at<=? "
                              "AND (published_at IS NULL OR published_at<=?) AND start_utc>=? ORDER BY start_utc",
                              (entity_id, cutoff, cutoff, lower)).fetchall()
        return {row["start_utc"]: float(row["price"]) for row in rows}

    def set_source_status(self, source: str, *, success: bool, attempted_at: datetime,
                          error: str | None = None, detail: Mapping[str, Any] | None = None) -> None:
        now = utc_iso(attempted_at)
        with self._lock, self._connect() as db:
            previous = db.execute("SELECT last_success FROM source_status WHERE source=?", (source,)).fetchone()
            last_success = now if success else (previous[0] if previous else None)
            db.execute("INSERT INTO source_status VALUES(?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
                       "last_success=excluded.last_success,last_attempt=excluded.last_attempt,error=excluded.error,detail_json=excluded.detail_json",
                       (source, last_success, now, error, json.dumps(detail or {}, separators=(",", ":"))))

    def source_statuses(self) -> dict[str, dict[str, Any]]:
        with self._connect() as db: rows = db.execute("SELECT * FROM source_status").fetchall()
        return {r["source"]: {**dict(r), "detail": json.loads(r["detail_json"])} for r in rows}

    def archive_summary(self, entity_id: str) -> dict[str, Any]:
        with self._connect() as db:
            row = db.execute("SELECT COUNT(*) n,MIN(start_utc) first,MAX(end_utc) last FROM quarter_prices WHERE entity_id=? AND quality IN ('valid','published')", (entity_id,)).fetchone()
        expected = 0
        ratio = 0.0
        if row["first"] and row["last"]:
            seconds = (datetime.fromisoformat(row["last"].replace("Z", "+00:00")) - datetime.fromisoformat(row["first"].replace("Z", "+00:00"))).total_seconds()
            expected = max(1, int(round(seconds / 900)))
            ratio = min(1.0, row["n"] / expected)
        return {"quarter_count": row["n"], "first_start": row["first"], "last_end": row["last"],
                "coverage_days": round((datetime.fromisoformat(row["last"].replace("Z", "+00:00")) - datetime.fromisoformat(row["first"].replace("Z", "+00:00"))).total_seconds()/86400, 2) if row["first"] and row["last"] else 0,
                "expected_quarters": expected, "coverage_ratio": round(ratio, 4), "coverage_95": ratio >= 0.95}

    def prune(self, now: datetime | None = None) -> int:
        cutoff = utc_iso((now or datetime.now(UTC)) - timedelta(days=RETENTION_DAYS))
        with self._lock, self._connect() as db:
            a = db.execute("DELETE FROM input_snapshots WHERE issued_at<?", (cutoff,)).rowcount
            db.execute("DELETE FROM forecast_runs WHERE issued_at<?", (cutoff,))
            # Price observations are the durable archive and are intentionally never pruned.
        return a

    def known_and_latest_forecast(self, entity_id: str, start: datetime, end: datetime,
                                  price_field: str | None = None,
                                  tariff_unit: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        known = self.quarters(entity_id, start, end)
        run, points = self.latest_forecast(entity_id, price_field, tariff_unit)
        if run:
            lower, upper = utc_iso(start), utc_iso(end)
            points = [p for p in points if lower <= p["start_utc"] < upper]
        return known, points


class MethodStore:
    """Read-only view: active-model scores/bands never mix methods or versions."""

    def __init__(self, store: Store, method: str, model_version: str | None = None):
        self.store, self.method, self.model_version = store, method, model_version

    def __getattr__(self, name):
        return getattr(self.store, name)

    def daily_stored_forecasts(self, *args, **kwargs):
        return self.store.daily_stored_forecasts(*args, **kwargs, method=self.method,
                                                model_version=self.model_version)

    def stored_forecasts(self, *args, **kwargs):
        return self.store.stored_forecasts(*args, **kwargs, method=self.method,
                                          model_version=self.model_version)
