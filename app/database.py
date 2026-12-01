"""SQLite WAL persistence layer for VoxGlass TTS Gateway."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import DB_PATH, DEFAULT_SETTINGS


class Database:
    """Thread-safe SQLite WAL database wrapper."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'admin',
                    permissions TEXT NOT NULL DEFAULT '[]',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    totp_secret TEXT DEFAULT NULL,
                    totp_enabled INTEGER NOT NULL DEFAULT 0,
                    recovery_codes TEXT NOT NULL DEFAULT '[]',
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT 'console',
                    created_at REAL NOT NULL,
                    last_login_at REAL DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    csrf_token TEXT NOT NULL,
                    ip_address TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
                CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at);

                CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT UNIQUE NOT NULL,
                    password_hash TEXT DEFAULT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    rate_limit_rpm INTEGER NOT NULL DEFAULT 60,
                    daily_char_limit INTEGER NOT NULL DEFAULT 0,
                    chars_used_today INTEGER NOT NULL DEFAULT 0,
                    usage_day TEXT NOT NULL DEFAULT '',
                    total_requests INTEGER NOT NULL DEFAULT 0,
                    total_chars INTEGER NOT NULL DEFAULT 0,
                    allowed_engines TEXT NOT NULL DEFAULT '["*"]',
                    ip_allowlist TEXT NOT NULL DEFAULT '[]',
                    expires_at REAL DEFAULT NULL,
                    created_by TEXT NOT NULL DEFAULT 'admin',
                    created_at REAL NOT NULL,
                    last_used_at REAL DEFAULT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_apikeys_hash ON api_keys(key_hash);

                CREATE TABLE IF NOT EXISTS custom_routes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    path TEXT UNIQUE NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    auth_mode TEXT NOT NULL DEFAULT 'none',
                    password_hash TEXT DEFAULT NULL,
                    api_key_id INTEGER DEFAULT NULL,
                    default_engine TEXT NOT NULL DEFAULT 'edge',
                    default_voice TEXT NOT NULL DEFAULT 'ru-RU-SvetlanaNeural',
                    default_speed REAL NOT NULL DEFAULT 1.0,
                    default_pitch REAL NOT NULL DEFAULT 0.0,
                    default_volume REAL NOT NULL DEFAULT 1.0,
                    default_format TEXT NOT NULL DEFAULT 'mp3',
                    allow_overrides INTEGER NOT NULL DEFAULT 1,
                    allowed_methods TEXT NOT NULL DEFAULT '["GET","POST"]',
                    rate_limit_rpm INTEGER NOT NULL DEFAULT 60,
                    max_text_length INTEGER NOT NULL DEFAULT 5000,
                    total_requests INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT 'admin',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (api_key_id) REFERENCES api_keys(id) ON DELETE SET NULL
                );
                CREATE INDEX IF NOT EXISTS idx_custom_routes_path ON custom_routes(path);

                CREATE TABLE IF NOT EXISTS ip_bans (
                    ip TEXT PRIMARY KEY,
                    reason TEXT NOT NULL DEFAULT '',
                    banned_by TEXT NOT NULL DEFAULT 'system',
                    created_at REAL NOT NULL,
                    expires_at REAL DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    ip_address TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    details TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts DESC);

                CREATE TABLE IF NOT EXISTS installed_models (
                    id TEXT PRIMARY KEY,
                    engine TEXT NOT NULL,
                    name TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'multi',
                    local_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    meta TEXT NOT NULL DEFAULT '{}',
                    installed_at REAL NOT NULL
                );
                """
            )
            now = time.time()
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    # --- Settings ---
    def get_setting(self, key: str, default: str = "") -> str:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else DEFAULT_SETTINGS.get(key, default)

    def get_all_settings(self) -> dict[str, str]:
        with self.connection() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            out = dict(DEFAULT_SETTINGS)
            for r in rows:
                out[r["key"]] = r["value"]
            return out

    def set_setting(self, key: str, value: Any) -> None:
        val_str = str(value).lower() if isinstance(value, bool) else str(value)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, val_str, time.time()),
            )

    def set_settings_bulk(self, mapping: dict[str, Any]) -> None:
        now = time.time()
        with self.transaction() as conn:
            for key, value in mapping.items():
                val_str = str(value).lower() if isinstance(value, bool) else str(value)
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (key, val_str, now),
                )

    # --- Users ---
    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            return self._row_to_user(row) if row else None

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
            return [self._row_to_user(r) for r in rows]

    def count_superadmins(self) -> int:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'superadmin' AND is_active = 1"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def create_user(
        self,
        username: str,
        password_hash: str,
        role: str,
        permissions: list[str],
        created_by: str = "console",
    ) -> dict[str, Any]:
        now = time.time()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO users (username, password_hash, role, permissions, is_active, created_by, created_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (username.strip(), password_hash, role, json.dumps(permissions), created_by, now),
            )
            uid = cur.lastrowid
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return self._row_to_user(row)

    def update_user(self, user_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "password_hash",
            "permissions",
            "is_active",
            "totp_secret",
            "totp_enabled",
            "recovery_codes",
            "failed_attempts",
            "locked_until",
            "last_login_at",
            "role",
        }
        updates = {}
        for k, v in fields.items():
            if k in allowed:
                if k in ("permissions", "recovery_codes") and not isinstance(v, str):
                    updates[k] = json.dumps(v)
                elif isinstance(v, bool):
                    updates[k] = 1 if v else 0
                else:
                    updates[k] = v
        if not updates:
            return self.get_user_by_id(user_id)
        cols = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [user_id]
        with self.transaction() as conn:
            conn.execute(f"UPDATE users SET {cols} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row) if row else None

    def delete_user(self, user_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cur.rowcount > 0

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["permissions"] = json.loads(d.get("permissions") or "[]")
        d["recovery_codes"] = json.loads(d.get("recovery_codes") or "[]")
        d["is_active"] = bool(d.get("is_active", 0))
        d["totp_enabled"] = bool(d.get("totp_enabled", 0))
        return d

    # --- Sessions ---
    def create_session(
        self,
        token_hash: str,
        user_id: int,
        csrf_token: str,
        ip_address: str,
        user_agent: str,
        ttl_seconds: int,
    ) -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                """
                INSERT INTO sessions (token_hash, user_id, csrf_token, ip_address, user_agent, created_at, last_seen_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (token_hash, user_id, csrf_token, ip_address, user_agent[:256], now, now, now + ttl_seconds),
            )

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        now = time.time()
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE token_hash = ? AND expires_at > ?",
                (token_hash, now),
            ).fetchone()
            return dict(row) if row else None

    def touch_session(self, token_hash: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (time.time(), token_hash))

    def delete_session(self, token_hash: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def delete_user_sessions(self, user_id: int, keep_hash: str | None = None) -> int:
        with self.transaction() as conn:
            if keep_hash:
                cur = conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                    (user_id, keep_hash),
                )
            else:
                cur = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            return cur.rowcount

    def list_user_sessions(self, user_id: int) -> list[dict[str, Any]]:
        now = time.time()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT token_hash, ip_address, user_agent, created_at, last_seen_at, expires_at "
                "FROM sessions WHERE user_id = ? AND expires_at > ? ORDER BY last_seen_at DESC",
                (user_id, now),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- API Keys ---
    def create_api_key(
        self,
        name: str,
        key_prefix: str,
        key_hash: str,
        password_hash: str | None = None,
        rate_limit_rpm: int = 60,
        daily_char_limit: int = 0,
        allowed_engines: list[str] | None = None,
        ip_allowlist: list[str] | None = None,
        expires_at: float | None = None,
        created_by: str = "admin",
    ) -> dict[str, Any]:
        now = time.time()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO api_keys (
                    name, key_prefix, key_hash, password_hash, is_active,
                    rate_limit_rpm, daily_char_limit, allowed_engines,
                    ip_allowlist, expires_at, created_by, created_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    key_prefix,
                    key_hash,
                    password_hash,
                    rate_limit_rpm,
                    daily_char_limit,
                    json.dumps(allowed_engines or ["*"]),
                    json.dumps(ip_allowlist or []),
                    expires_at,
                    created_by,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_api_key(row)

    def get_api_key_by_hash(self, key_hash: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)).fetchone()
            return self._row_to_api_key(row) if row else None

    def get_api_key_by_id(self, key_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            return self._row_to_api_key(row) if row else None

    def list_api_keys(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM api_keys ORDER BY id DESC").fetchall()
            return [self._row_to_api_key(r) for r in rows]

    def update_api_key(self, key_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "name",
            "password_hash",
            "is_active",
            "rate_limit_rpm",
            "daily_char_limit",
            "allowed_engines",
            "ip_allowlist",
            "expires_at",
        }
        updates = {}
        for k, v in fields.items():
            if k in allowed:
                if k in ("allowed_engines", "ip_allowlist") and not isinstance(v, str):
                    updates[k] = json.dumps(v)
                elif isinstance(v, bool):
                    updates[k] = 1 if v else 0
                else:
                    updates[k] = v
        if not updates:
            return self.get_api_key_by_id(key_id)
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self.transaction() as conn:
            conn.execute(f"UPDATE api_keys SET {cols} WHERE id = ?", list(updates.values()) + [key_id])
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            return self._row_to_api_key(row) if row else None

    def record_api_key_usage(self, key_id: int, chars: int, day_str: str) -> None:
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute("SELECT usage_day, chars_used_today FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            if not row:
                return
            used = chars if row["usage_day"] != day_str else int(row["chars_used_today"]) + chars
            conn.execute(
                """
                UPDATE api_keys
                SET usage_day = ?, chars_used_today = ?, total_requests = total_requests + 1,
                    total_chars = total_chars + ?, last_used_at = ?
                WHERE id = ?
                """,
                (day_str, used, chars, now, key_id),
            )

    def delete_api_key(self, key_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            return cur.rowcount > 0

    @staticmethod
    def _row_to_api_key(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_active"] = bool(d.get("is_active", 0))
        d["has_password"] = bool(d.get("password_hash"))
        d["allowed_engines"] = json.loads(d.get("allowed_engines") or '["*"]')
        d["ip_allowlist"] = json.loads(d.get("ip_allowlist") or "[]")
        return d

    # --- Custom Editable Routes ---
    @staticmethod
    def normalize_route_path(path: str) -> str:
        clean = "/" + path.strip().lstrip("/")
        if len(clean) > 1:
            clean = clean.rstrip("/")
        return clean

    def create_custom_route(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        path = self.normalize_route_path(data["path"])
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO custom_routes (
                    name, path, enabled, auth_mode, password_hash, api_key_id,
                    default_engine, default_voice, default_speed, default_pitch,
                    default_volume, default_format, allow_overrides, allowed_methods,
                    rate_limit_rpm, max_text_length, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("name", path),
                    path,
                    1 if data.get("enabled", True) else 0,
                    data.get("auth_mode", "none"),
                    data.get("password_hash"),
                    data.get("api_key_id"),
                    data.get("default_engine", "edge"),
                    data.get("default_voice", "ru-RU-SvetlanaNeural"),
                    float(data.get("default_speed", 1.0)),
                    float(data.get("default_pitch", 0.0)),
                    float(data.get("default_volume", 1.0)),
                    data.get("default_format", "mp3"),
                    1 if data.get("allow_overrides", True) else 0,
                    json.dumps(data.get("allowed_methods", ["GET", "POST"])),
                    int(data.get("rate_limit_rpm", 60)),
                    int(data.get("max_text_length", 5000)),
                    data.get("created_by", "admin"),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM custom_routes WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_route(row)

    def get_custom_route_by_path(self, path: str) -> dict[str, Any] | None:
        norm = self.normalize_route_path(path)
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM custom_routes WHERE path = ?", (norm,)).fetchone()
            return self._row_to_route(row) if row else None

    def get_custom_route_by_id(self, route_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM custom_routes WHERE id = ?", (route_id,)).fetchone()
            return self._row_to_route(row) if row else None

    def list_custom_routes(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM custom_routes ORDER BY id DESC").fetchall()
            return [self._row_to_route(r) for r in rows]

    def update_custom_route(self, route_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "name",
            "path",
            "enabled",
            "auth_mode",
            "password_hash",
            "api_key_id",
            "default_engine",
            "default_voice",
            "default_speed",
            "default_pitch",
            "default_volume",
            "default_format",
            "allow_overrides",
            "allowed_methods",
            "rate_limit_rpm",
            "max_text_length",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "path":
                updates[k] = self.normalize_route_path(str(v))
            elif k == "allowed_methods" and not isinstance(v, str):
                updates[k] = json.dumps(v)
            elif isinstance(v, bool):
                updates[k] = 1 if v else 0
            else:
                updates[k] = v
        if not updates:
            return self.get_custom_route_by_id(route_id)
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self.transaction() as conn:
            conn.execute(f"UPDATE custom_routes SET {cols} WHERE id = ?", list(updates.values()) + [route_id])
            row = conn.execute("SELECT * FROM custom_routes WHERE id = ?", (route_id,)).fetchone()
            return self._row_to_route(row) if row else None

    def increment_custom_route_hits(self, route_id: int) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE custom_routes SET total_requests = total_requests + 1 WHERE id = ?", (route_id,))

    def delete_custom_route(self, route_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM custom_routes WHERE id = ?", (route_id,))
            return cur.rowcount > 0

    @staticmethod
    def _row_to_route(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled", 0))
        d["allow_overrides"] = bool(d.get("allow_overrides", 1))
        d["has_password"] = bool(d.get("password_hash"))
        d["allowed_methods"] = json.loads(d.get("allowed_methods") or '["GET","POST"]')
        return d

    # --- IP Bans ---
    def is_ip_banned(self, ip: str) -> dict[str, Any] | None:
        now = time.time()
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM ip_bans WHERE ip = ?", (ip,)).fetchone()
            if not row:
                return None
            exp = row["expires_at"]
            if exp is not None and exp <= now:
                conn.execute("DELETE FROM ip_bans WHERE ip = ?", (ip,))
                return None
            return dict(row)

    def ban_ip(self, ip: str, reason: str = "", banned_by: str = "admin", duration_sec: int | None = None) -> None:
        now = time.time()
        exp = (now + duration_sec) if duration_sec else None
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO ip_bans (ip, reason, banned_by, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(ip) DO UPDATE SET reason=excluded.reason, banned_by=excluded.banned_by,
                created_at=excluded.created_at, expires_at=excluded.expires_at
                """,
                (ip.strip(), reason, banned_by, now, exp),
            )

    def unban_ip(self, ip: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM ip_bans WHERE ip = ?", (ip.strip(),))
            return cur.rowcount > 0

    def list_ip_bans(self) -> list[dict[str, Any]]:
        now = time.time()
        with self.transaction() as conn:
            conn.execute("DELETE FROM ip_bans WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
            rows = conn.execute("SELECT * FROM ip_bans ORDER BY created_at DESC").fetchall()
            return [dict(r) for r in rows]

    # --- Audit Logs ---
    def log_audit(
        self,
        actor: str,
        action: str,
        target: str = "",
        ip_address: str = "",
        user_agent: str = "",
        status: str = "ok",
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (ts, actor, action, target, ip_address, user_agent, status, details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    actor,
                    action,
                    target,
                    ip_address,
                    user_agent[:256],
                    status,
                    json.dumps(details or {}, ensure_ascii=False),
                ),
            )

    def list_audit_logs(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY ts DESC LIMIT ? OFFSET ?",
                (min(limit, 500), max(offset, 0)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["details"] = json.loads(d["details"])
                except Exception:
                    d["details"] = {}
                out.append(d)
            return out

    # --- Installed Models ---
    def upsert_installed_model(
        self,
        model_id: str,
        engine: str,
        name: str,
        language: str,
        local_path: str,
        size_bytes: int,
        meta: dict[str, Any] | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO installed_models (id, engine, name, language, local_path, size_bytes, meta, installed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name, language=excluded.language, local_path=excluded.local_path,
                    size_bytes=excluded.size_bytes, meta=excluded.meta, installed_at=excluded.installed_at
                """,
                (model_id, engine, name, language, local_path, size_bytes, json.dumps(meta or {}), time.time()),
            )

    def list_installed_models(self, engine: str | None = None) -> list[dict[str, Any]]:
        with self.connection() as conn:
            if engine:
                rows = conn.execute(
                    "SELECT * FROM installed_models WHERE engine = ? ORDER BY installed_at DESC",
                    (engine,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM installed_models ORDER BY installed_at DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["meta"] = json.loads(d.get("meta") or "{}")
                out.append(d)
            return out

    def delete_installed_model(self, model_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM installed_models WHERE id = ?", (model_id,))
            return cur.rowcount > 0
