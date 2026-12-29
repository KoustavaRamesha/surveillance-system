from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from config import DATABASE_PATH, INCIDENT_STATUSES

# Source types: live monitoring, video analysis (replay), demo mode.
SOURCE_TYPES = ("live", "replay", "demo")


def get_connection(db_path: Path = DATABASE_PATH) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.row_factory = sqlite3.Row
    return connection


def _ensure_source_columns(connection: sqlite3.Connection) -> None:
    """Add source tracking columns to older databases."""
    existing = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(incidents)").fetchall()
    }
    if "source_type" not in existing:
        connection.execute(
            "ALTER TABLE incidents ADD COLUMN source_type TEXT NOT NULL DEFAULT 'live'"
        )
    if "session_id" not in existing:
        connection.execute("ALTER TABLE incidents ADD COLUMN session_id TEXT")


def create_incidents_table(db_path: Path = DATABASE_PATH) -> None:
    sql = """
    CREATE TABLE IF NOT EXISTS incidents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        incident_uuid TEXT,
        timestamp TEXT NOT NULL,
        event_type TEXT NOT NULL,
        severity TEXT NOT NULL,
        zone TEXT NOT NULL,
        confidence REAL NOT NULL,
        recommendation TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'Open',
        evidence_image_path TEXT,
        original_image_path TEXT,
        camera_id TEXT,
        camera_name TEXT,
        camera_location TEXT,
        acknowledged_at TEXT,
        resolved_at TEXT,
        operator_note TEXT,
        source_type TEXT NOT NULL DEFAULT 'live',
        session_id TEXT
    )
    """
    try:
        with get_connection(db_path) as connection:
            connection.execute(sql)
            _ensure_source_columns(connection)
            connection.commit()
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to create incidents table: {exc}") from exc


def add_incident(
    event_type: str,
    severity: str,
    zone: str,
    confidence: float,
    recommendation: str,
    evidence_image_path: str,
    status: str = "Open",
    timestamp: str | None = None,
    camera_id: str | None = None,
    camera_name: str | None = None,
    db_path: Path = DATABASE_PATH,
    source_type: str = "live",
    session_id: str | None = None,
) -> int:
    if status not in INCIDENT_STATUSES:
        raise ValueError(f"Unsupported incident status: {status}")
    if source_type not in SOURCE_TYPES:
        raise ValueError(f"Unsupported incident source type: {source_type}")
    incident_timestamp = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sql = """
    INSERT INTO incidents (
        incident_uuid, timestamp, event_type, severity, zone, confidence, recommendation, status, evidence_image_path, camera_id, camera_name, camera_location, source_type, session_id
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    try:
        with get_connection(db_path) as connection:
            _ensure_source_columns(connection)
            incident_uuid = uuid4().hex[:12]
            cursor = connection.execute(
                sql,
                (
                    incident_uuid,
                    incident_timestamp,
                    event_type,
                    severity,
                    zone,
                    confidence,
                    recommendation,
                    status,
                    evidence_image_path,
                    camera_id,
                    camera_name,
                    None,
                    source_type,
                    session_id,
                ),
            )
            connection.commit()
            return int(cursor.lastrowid)
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to add incident: {exc}") from exc


def read_incidents(
    db_path: Path = DATABASE_PATH,
    severity: str | None = None,
    status: str | None = None,
    source_type: str | None = None,
) -> list[dict[str, Any]]:
    query = "SELECT * FROM incidents"
    filters: list[str] = []
    params: list[Any] = []

    if severity:
        filters.append("severity = ?")
        params.append(severity)
    if status:
        filters.append("status = ?")
        params.append(status)
    if source_type:
        filters.append("COALESCE(source_type, 'live') = ?")
        params.append(source_type)
    if filters:
        query += " WHERE " + " AND ".join(filters)
    query += " ORDER BY timestamp DESC, id DESC"

    try:
        with get_connection(db_path) as connection:
            rows = connection.execute(query, params).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to read incidents: {exc}") from exc


def read_unresolved_incidents(
    db_path: Path = DATABASE_PATH,
    source_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return every unresolved incident, independent of recent history limits."""
    query = "SELECT * FROM incidents WHERE status != 'Resolved'"
    params: list[Any] = []
    if source_type:
        query += " AND COALESCE(source_type, 'live') = ?"
        params.append(source_type)
    query += " ORDER BY timestamp DESC, id DESC"
    try:
        with get_connection(db_path) as connection:
            rows = connection.execute(query, params).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to read unresolved incidents: {exc}") from exc


def read_recent_incidents(
    db_path: Path = DATABASE_PATH,
    limit: int = 25,
    source_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return the newest incidents, limited in SQL."""
    query = "SELECT * FROM incidents"
    params: list[Any] = []
    if source_type:
        query += " WHERE COALESCE(source_type, 'live') = ?"
        params.append(source_type)
    query += " ORDER BY timestamp DESC, id DESC LIMIT ?"
    params.append(int(limit))
    try:
        with get_connection(db_path) as connection:
            rows = connection.execute(query, params).fetchall()
            return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to read recent incidents: {exc}") from exc


def update_incident_status(
    incident_id: int,
    status: str,
    db_path: Path = DATABASE_PATH,
) -> None:
    if status not in INCIDENT_STATUSES:
        raise ValueError(f"Unsupported incident status: {status}")
    try:
        with get_connection(db_path) as connection:
            connection.execute(
                "UPDATE incidents SET status = ? WHERE id = ?",
                (status, incident_id),
            )
            connection.commit()
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to update incident: {exc}") from exc
