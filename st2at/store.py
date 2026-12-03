"""SQLite persistence layer for managed ChatGPT accounts, settings, and logs."""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


DEFAULT_SETTINGS: dict[str, str] = {
    "auto_refresh_enabled": "true",
    "refresh_check_interval_sec": "300",
    "refresh_before_expiry_min": "7200",
    "batch_concurrency": "5",
    "fallback_relogin": "true",
    "auto_sync_grok": "true",
    "grok_api_url": "",
    "grok_api_token": "",
    "proxy_strategy": "least_used",
    "max_proxy_retries": "3",
    "webdav_enabled": "false",
    "webdav_url": "",
    "webdav_username": "",
    "webdav_password": "",
    "webdav_remote_dir": "/st2at-backups",
    "webdav_verify_tls": "true",
    "webdav_use_proxy": "false",
    "webdav_encrypt_enabled": "true",
    "webdav_encrypt_password": "",
    "webdav_interval_min": "360",
    "webdav_on_change_enabled": "true",
    "webdav_skip_if_unchanged": "true",
    "webdav_retention_count": "20",
    "webdav_retention_days": "30",
}


class AccountStore:
    """Thread-safe SQLite repository for accounts, settings, and activity logs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None
        if self.db_path != ":memory:":
            parent = Path(self.db_path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
            return self._memory_conn
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _close(self, conn: sqlite3.Connection) -> None:
        if conn is not self._memory_conn:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email TEXT UNIQUE NOT NULL,
                        password TEXT NOT NULL DEFAULT '',
                        totp_secret TEXT NOT NULL DEFAULT '',
                        workspace_id TEXT NOT NULL DEFAULT '',
                        session_token TEXT NOT NULL DEFAULT '',
                        access_token TEXT NOT NULL DEFAULT '',
                        id_token TEXT NOT NULL DEFAULT '',
                        session_json TEXT NOT NULL DEFAULT '',
                        account_id TEXT NOT NULL DEFAULT '',
                        plan_type TEXT NOT NULL DEFAULT '',
                        expires_at TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending',
                        last_error TEXT NOT NULL DEFAULT '',
                        assigned_node TEXT NOT NULL DEFAULT '',
                        custom_proxy TEXT NOT NULL DEFAULT '',
                        proxy_region TEXT NOT NULL DEFAULT 'JP',
                        auto_refresh INTEGER NOT NULL DEFAULT 1,
                        synced_to_downstream INTEGER NOT NULL DEFAULT 0,
                        last_login_at TEXT NOT NULL DEFAULT '',
                        last_refresh_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
                    CREATE INDEX IF NOT EXISTS idx_accounts_assigned_node ON accounts(assigned_node);
                    CREATE INDEX IF NOT EXISTS idx_accounts_created_at ON accounts(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_accounts_expires_at ON accounts(expires_at);

                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS activity_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account_id INTEGER,
                        email TEXT NOT NULL DEFAULT '',
                        action TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'info',
                        proxy_used TEXT NOT NULL DEFAULT '',
                        message TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_logs_created_at ON activity_logs(created_at DESC);
                    """
                )
                existing_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()
                }
                if "session_json" not in existing_cols:
                    conn.execute("ALTER TABLE accounts ADD COLUMN session_json TEXT NOT NULL DEFAULT ''")
                env_defaults = {
                    **DEFAULT_SETTINGS,
                    "grok_api_url": os.getenv("ST2AT_GROK_API_URL", "").strip(),
                    "grok_api_token": os.getenv("ST2AT_GROK_API_TOKEN", "").strip(),
                }
                for key, val in env_defaults.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                        (key, str(val)),
                    )
                conn.commit()
            finally:
                self._close(conn)

    # ── Settings ──────────────────────────────────────────────────────────

    def get_settings(self) -> dict[str, str]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT key, value FROM settings").fetchall()
                result = dict(DEFAULT_SETTINGS)
                for row in rows:
                    result[str(row["key"])] = str(row["value"])
                if not result.get("grok_api_url"):
                    result["grok_api_url"] = os.getenv("ST2AT_GROK_API_URL", "").strip()
                if not result.get("grok_api_token"):
                    result["grok_api_token"] = os.getenv("ST2AT_GROK_API_TOKEN", "").strip()
                return result
            finally:
                self._close(conn)

    def update_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        with self._lock:
            conn = self._connect()
            try:
                for key, value in updates.items():
                    if key not in DEFAULT_SETTINGS:
                        continue
                    if isinstance(value, bool):
                        str_val = "true" if value else "false"
                    else:
                        str_val = str(value).strip()
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, str_val),
                    )
                conn.commit()
            finally:
                self._close(conn)
        return self.get_settings()

    # ── Accounts ──────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_account(row: sqlite3.Row, refresh_before_min: int = 360) -> dict[str, Any]:
        item = dict(row)
        item["auto_refresh"] = bool(item.get("auto_refresh", 1))
        item["synced_to_downstream"] = bool(item.get("synced_to_downstream", 0))
        item["has_session_token"] = bool(item.get("session_token"))
        item["has_access_token"] = bool(item.get("access_token"))
        item["has_session_json"] = bool(item.get("session_json"))
        item["has_credentials"] = bool(item.get("password") and item.get("totp_secret"))

        now = datetime.now(timezone.utc)
        exp_dt = parse_iso_dt(item.get("expires_at"))
        remaining_sec: int | None = None
        computed_status = item.get("status") or "pending"
        if exp_dt is not None:
            remaining_sec = int((exp_dt - now).total_seconds())
            if computed_status not in {"refreshing", "error"}:
                if remaining_sec <= 0:
                    computed_status = "expired"
                elif remaining_sec <= refresh_before_min * 60:
                    computed_status = "expiring"
                elif item.get("access_token"):
                    computed_status = "active"
        elif computed_status == "active" and not item.get("access_token"):
            computed_status = "pending"

        item["remaining_seconds"] = remaining_sec
        item["computed_status"] = computed_status
        return item

    def list_accounts(
        self,
        *,
        search: str = "",
        status: str = "all",
        refresh_before_min: int = 360,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        imported_from: str = "",
        imported_to: str = "",
    ) -> list[dict[str, Any]]:
        sort_col_map = {
            "created_at": "created_at",
            "updated_at": "updated_at",
            "expires_at": "expires_at",
            "last_refresh_at": "last_refresh_at",
            "email": "email",
            "id": "id",
        }
        sort_col = sort_col_map.get((sort_by or "created_at").strip().lower(), "created_at")
        direction = "ASC" if (sort_order or "desc").strip().lower() == "asc" else "DESC"
        order_sql = f"{sort_col} {direction}, id {direction}" if sort_col != "id" else f"id {direction}"

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM accounts ORDER BY {order_sql}"
                ).fetchall()
            finally:
                self._close(conn)

        items = [self._row_to_account(r, refresh_before_min) for r in rows]
        keyword = search.strip().lower()
        if keyword:
            items = [
                a
                for a in items
                if keyword in a["email"].lower()
                or keyword in (a.get("assigned_node") or "").lower()
                or keyword in (a.get("account_id") or "").lower()
                or keyword in (a.get("plan_type") or "").lower()
                or keyword in (a.get("last_error") or "").lower()
            ]
        if status and status != "all":
            items = [a for a in items if a["computed_status"] == status]

        from_raw = (imported_from or "").strip()
        to_raw = (imported_to or "").strip()
        from_dt: datetime | None = None
        to_dt: datetime | None = None
        if from_raw:
            if len(from_raw) == 10 and from_raw[4] == "-" and from_raw[7] == "-":
                from_dt = parse_iso_dt(f"{from_raw}T00:00:00+00:00")
            else:
                from_dt = parse_iso_dt(from_raw)
        if to_raw:
            if len(to_raw) == 10 and to_raw[4] == "-" and to_raw[7] == "-":
                to_dt = parse_iso_dt(f"{to_raw}T23:59:59.999999+00:00")
            else:
                to_dt = parse_iso_dt(to_raw)

        if from_dt is not None or to_dt is not None:
            filtered: list[dict[str, Any]] = []
            for a in items:
                cdt = parse_iso_dt(a.get("created_at"))
                if cdt is None:
                    continue
                if from_dt is not None and cdt < from_dt:
                    continue
                if to_dt is not None and cdt > to_dt:
                    continue
                filtered.append(a)
            items = filtered
        return items

    def get_account(
        self, account_id: int, *, refresh_before_min: int = 360
    ) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE id = ?", (int(account_id),)
                ).fetchone()
            finally:
                self._close(conn)
        return self._row_to_account(row, refresh_before_min) if row else None

    def get_account_by_email(
        self, email: str, *, refresh_before_min: int = 360
    ) -> dict[str, Any] | None:
        normalized = email.strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE email = ?", (normalized,)
                ).fetchone()
            finally:
                self._close(conn)
        return self._row_to_account(row, refresh_before_min) if row else None

    def upsert_account(
        self,
        *,
        email: str,
        password: str = "",
        totp_secret: str = "",
        workspace_id: str = "",
        session_token: str = "",
        access_token: str = "",
        id_token: str = "",
        account_id: str = "",
        plan_type: str = "",
        expires_at: str = "",
        assigned_node: str = "",
        custom_proxy: str = "",
        proxy_region: str = "JP",
        auto_refresh: bool = True,
    ) -> tuple[dict[str, Any], bool]:
        """Insert or update an account by email. Returns (account, created)."""
        normalized = email.strip().lower()
        if not normalized or "@" not in normalized:
            raise ValueError(f"无效邮箱: {email}")

        now = utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    "SELECT * FROM accounts WHERE email = ?", (normalized,)
                ).fetchone()
                if existing is None:
                    initial_status = "active" if access_token else "pending"
                    cur = conn.execute(
                        """
                        INSERT INTO accounts (
                            email, password, totp_secret, workspace_id,
                            session_token, access_token, id_token,
                            account_id, plan_type, expires_at, status,
                            assigned_node, custom_proxy, proxy_region,
                            auto_refresh, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            normalized,
                            password.strip(),
                            totp_secret.strip(),
                            workspace_id.strip(),
                            session_token.strip(),
                            access_token.strip(),
                            id_token.strip(),
                            account_id.strip(),
                            plan_type.strip(),
                            expires_at.strip(),
                            initial_status,
                            assigned_node.strip(),
                            custom_proxy.strip(),
                            (proxy_region or "JP").strip().upper(),
                            1 if auto_refresh else 0,
                            now,
                            now,
                        ),
                    )
                    conn.commit()
                    row = conn.execute(
                        "SELECT * FROM accounts WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                    return self._row_to_account(row), True

                # Merge non-empty fields on existing account
                updates: dict[str, Any] = {"updated_at": now}
                if password.strip():
                    updates["password"] = password.strip()
                if totp_secret.strip():
                    updates["totp_secret"] = totp_secret.strip()
                if workspace_id.strip():
                    updates["workspace_id"] = workspace_id.strip()
                if session_token.strip():
                    updates["session_token"] = session_token.strip()
                if access_token.strip():
                    updates["access_token"] = access_token.strip()
                    updates["status"] = "active"
                if id_token.strip():
                    updates["id_token"] = id_token.strip()
                if account_id.strip():
                    updates["account_id"] = account_id.strip()
                if plan_type.strip():
                    updates["plan_type"] = plan_type.strip()
                if expires_at.strip():
                    updates["expires_at"] = expires_at.strip()
                if assigned_node.strip() and not existing["assigned_node"]:
                    updates["assigned_node"] = assigned_node.strip()
                if custom_proxy.strip():
                    updates["custom_proxy"] = custom_proxy.strip()
                if proxy_region.strip():
                    updates["proxy_region"] = proxy_region.strip().upper()

                cols = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE accounts SET {cols} WHERE id = ?",
                    [*updates.values(), existing["id"]],
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM accounts WHERE id = ?", (existing["id"],)
                ).fetchone()
                return self._row_to_account(row), False
            finally:
                self._close(conn)

    def update_account(self, account_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "email",
            "password",
            "totp_secret",
            "workspace_id",
            "session_token",
            "access_token",
            "id_token",
            "session_json",
            "account_id",
            "plan_type",
            "expires_at",
            "status",
            "last_error",
            "assigned_node",
            "custom_proxy",
            "proxy_region",
            "auto_refresh",
            "synced_to_downstream",
            "last_login_at",
            "last_refresh_at",
        }
        clean: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k in {"auto_refresh", "synced_to_downstream"}:
                clean[k] = 1 if bool(v) else 0
            elif k == "email":
                clean[k] = str(v).strip().lower()
            elif k == "proxy_region":
                clean[k] = str(v).strip().upper() or "JP"
            else:
                clean[k] = str(v)
        if not clean:
            return self.get_account(account_id)
        clean["updated_at"] = utc_now_iso()

        with self._lock:
            conn = self._connect()
            try:
                cols = ", ".join(f"{k} = ?" for k in clean)
                cur = conn.execute(
                    f"UPDATE accounts SET {cols} WHERE id = ?",
                    [*clean.values(), int(account_id)],
                )
                conn.commit()
                if cur.rowcount == 0:
                    return None
                row = conn.execute(
                    "SELECT * FROM accounts WHERE id = ?", (int(account_id),)
                ).fetchone()
                return self._row_to_account(row) if row else None
            finally:
                self._close(conn)

    def delete_account(self, account_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM accounts WHERE id = ?", (int(account_id),)
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                self._close(conn)

    def delete_accounts(self, account_ids: list[int]) -> int:
        if not account_ids:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                placeholders = ",".join("?" for _ in account_ids)
                cur = conn.execute(
                    f"DELETE FROM accounts WHERE id IN ({placeholders})",
                    [int(i) for i in account_ids],
                )
                conn.commit()
                return cur.rowcount
            finally:
                self._close(conn)

    def node_assignment_counts(self) -> dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT assigned_node, COUNT(*) AS cnt FROM accounts "
                    "WHERE assigned_node != '' GROUP BY assigned_node"
                ).fetchall()
                return {str(r["assigned_node"]): int(r["cnt"]) for r in rows}
            finally:
                self._close(conn)

    def accounts_due_for_refresh(self, refresh_before_min: int) -> list[dict[str, Any]]:
        """Return auto-refresh-enabled accounts whose AT is missing, expired, or near expiry."""
        accounts = self.list_accounts(refresh_before_min=refresh_before_min)
        cutoff = datetime.now(timezone.utc) + timedelta(minutes=refresh_before_min)
        due: list[dict[str, Any]] = []
        for acc in accounts:
            if not acc["auto_refresh"]:
                continue
            if acc["status"] == "refreshing":
                continue
            # Need either ST or (password + totp) to refresh/login
            if not acc["has_session_token"] and not acc["has_credentials"]:
                continue
            if not acc["access_token"]:
                due.append(acc)
                continue
            exp_dt = parse_iso_dt(acc.get("expires_at"))
            if exp_dt is None or exp_dt <= cutoff:
                due.append(acc)
        return due

    # ── Activity Logs ─────────────────────────────────────────────────────

    def add_log(
        self,
        *,
        action: str,
        status: str = "info",
        message: str = "",
        account_id: int | None = None,
        email: str = "",
        proxy_used: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO activity_logs (
                        account_id, email, action, status, proxy_used, message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        email,
                        action,
                        status,
                        proxy_used,
                        message[:1000],
                        now,
                    ),
                )
                # Keep table bounded to latest 1000 rows
                conn.execute(
                    """
                    DELETE FROM activity_logs
                    WHERE id NOT IN (
                        SELECT id FROM activity_logs ORDER BY id DESC LIMIT 1000
                    )
                    """
                )
                conn.commit()
            finally:
                self._close(conn)

    def list_logs(self, *, limit: int = 100, action: str = "") -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self._lock:
            conn = self._connect()
            try:
                if action and action != "all":
                    rows = conn.execute(
                        "SELECT * FROM activity_logs WHERE action = ? "
                        "ORDER BY id DESC LIMIT ?",
                        (action, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM activity_logs ORDER BY id DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return [dict(r) for r in rows]
            finally:
                self._close(conn)
