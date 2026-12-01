"""WebDAV automated backup, AES-256-GCM encryption, retention pruning, and safe restore."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

from .store import AccountStore, utc_now_iso

MAGIC = b"ST2B"
FORMAT_VERSION = 1
PBKDF2_ITERATIONS = 310_000
BACKUP_PREFIX = "st2at-"
BACKUP_FILE_RE = re.compile(
    r"^st2at-(\d{8}-\d{6})(?:-(enc|plain))?\.(st2bak|tar\.gz)$"
)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int, *, low: int = 0, high: int = 100000) -> int:
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _derive_key(password: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return kdf.derive(password.encode("utf-8"))


def encrypt_bytes(plaintext: bytes, password: str) -> bytes:
    if not password:
        raise ValueError("加密口令不能为空")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = _derive_key(password, salt)
    aes = AESGCM(key)
    ciphertext = aes.encrypt(nonce, plaintext, MAGIC + bytes([FORMAT_VERSION]))
    return MAGIC + bytes([FORMAT_VERSION]) + salt + nonce + ciphertext


def decrypt_bytes(blob: bytes, password: str) -> bytes:
    if not password:
        raise ValueError("该备份已加密，请输入解密口令")
    if len(blob) < 4 + 1 + 16 + 12 + 16 or blob[:4] != MAGIC:
        raise ValueError("无效的加密备份文件头")
    version = blob[4]
    if version != FORMAT_VERSION:
        raise ValueError(f"不支持的备份加密格式版本: {version}")
    salt = blob[5:21]
    nonce = blob[21:33]
    ciphertext = blob[33:]
    key = _derive_key(password, salt)
    aes = AESGCM(key)
    try:
        return aes.decrypt(nonce, ciphertext, MAGIC + bytes([version]))
    except Exception as exc:
        raise ValueError("解密失败：口令错误或备份文件已损坏") from exc


def is_encrypted_blob(blob: bytes) -> bool:
    return len(blob) >= 5 and blob[:4] == MAGIC


class WebDAVClient:
    """Lightweight RFC-4918 WebDAV client built on requests."""

    def __init__(
        self,
        *,
        base_url: str,
        username: str = "",
        password: str = "",
        remote_dir: str = "/st2at-backups",
        verify_tls: bool = True,
        proxy_url: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        raw = base_url.strip().rstrip("/")
        if not raw or not raw.startswith(("http://", "https://")):
            raise ValueError("WebDAV 地址必须以 http:// 或 https:// 开头")
        self.base_url = raw
        self.username = username.strip()
        self.password = password
        cleaned_dir = "/" + remote_dir.strip().strip("/") if remote_dir.strip().strip("/") else ""
        self.remote_dir = cleaned_dir
        self.verify_tls = verify_tls
        self.proxy_url = proxy_url or None
        self.timeout = timeout

    def _session_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "verify": self.verify_tls,
            "timeout": self.timeout,
        }
        if self.username or self.password:
            kwargs["auth"] = (self.username, self.password)
        if self.proxy_url:
            kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
        else:
            kwargs["proxies"] = {"http": None, "https": None}
        return kwargs

    def _encode_path(self, rel_path: str) -> str:
        parts = [quote(p, safe="") for p in rel_path.strip("/").split("/") if p]
        return "/" + "/".join(parts) if parts else ""

    def url_for(self, filename: str = "") -> str:
        dir_part = self._encode_path(self.remote_dir)
        file_part = ("/" + quote(filename.lstrip("/"), safe="")) if filename else ""
        return f"{self.base_url}{dir_part}{file_part}"

    def ensure_dir(self) -> dict[str, Any]:
        """Recursively create remote_dir via MKCOL. Returns status info."""
        if not self.remote_dir:
            return {"ok": True, "created": False}
        segments = [s for s in self.remote_dir.strip("/").split("/") if s]
        built = ""
        created_any = False
        for seg in segments:
            built += "/" + quote(seg, safe="")
            target = f"{self.base_url}{built}/"
            resp = requests.request("MKCOL", target, **self._session_kwargs())
            if resp.status_code in {200, 201, 204}:
                created_any = True
            elif resp.status_code in {301, 302, 405, 409}:
                # 405 Method Not Allowed / 301 means directory already exists on most DAV servers
                continue
            elif resp.status_code in {401, 403}:
                raise PermissionError(f"WebDAV 认证或目录权限不足 (HTTP {resp.status_code})")
            else:
                # Verify via PROPFIND whether the directory actually exists
                check = requests.request(
                    "PROPFIND",
                    target,
                    headers={"Depth": "0"},
                    **self._session_kwargs(),
                )
                if check.status_code not in {200, 207}:
                    raise RuntimeError(
                        f"创建远程目录 {built} 失败 (MKCOL HTTP {resp.status_code})"
                    )
        return {"ok": True, "created": created_any}

    def test_connection(self) -> dict[str, Any]:
        """3-step connection diagnostics: Auth -> Directory -> Write/Delete permission."""
        t0 = time.perf_counter()
        steps: list[dict[str, Any]] = []

        # Step 1: Reachability & Auth
        try:
            resp = requests.request(
                "PROPFIND",
                self.base_url + "/",
                headers={"Depth": "0"},
                **self._session_kwargs(),
            )
            if resp.status_code in {401, 403}:
                steps.append(
                    {"name": "auth", "label": "连接与认证", "ok": False, "detail": f"认证失败 (HTTP {resp.status_code})，请检查用户名/应用密码"}
                )
                return {
                    "ok": False,
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "steps": steps,
                    "error": f"WebDAV 认证失败 (HTTP {resp.status_code})",
                }
            if resp.status_code >= 400 and resp.status_code != 405:
                # Some servers only accept OPTIONS on root
                opt = requests.request("OPTIONS", self.base_url + "/", **self._session_kwargs())
                if opt.status_code >= 400:
                    steps.append(
                        {"name": "auth", "label": "连接与认证", "ok": False, "detail": f"服务端返回 HTTP {resp.status_code}"}
                    )
                    return {
                        "ok": False,
                        "latency_ms": int((time.perf_counter() - t0) * 1000),
                        "steps": steps,
                        "error": f"WebDAV 服务异常 (HTTP {resp.status_code})",
                    }
            steps.append(
                {"name": "auth", "label": "连接与认证", "ok": True, "detail": f"认证通过 (HTTP {resp.status_code})"}
            )
        except Exception as exc:
            steps.append({"name": "auth", "label": "连接与认证", "ok": False, "detail": str(exc)})
            return {
                "ok": False,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "steps": steps,
                "error": f"无法连接 WebDAV: {exc}",
            }

        # Step 2: Ensure target directory
        try:
            dir_res = self.ensure_dir()
            steps.append(
                {
                    "name": "directory",
                    "label": "备份目录检查",
                    "ok": True,
                    "detail": f"目录 {self.remote_dir or '/'} " + ("已自动创建" if dir_res.get("created") else "就绪"),
                }
            )
        except Exception as exc:
            steps.append({"name": "directory", "label": "备份目录检查", "ok": False, "detail": str(exc)})
            return {
                "ok": False,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "steps": steps,
                "error": str(exc),
            }

        # Step 3: Write & Delete probe
        probe_name = f".st2at-probe-{secrets.token_hex(4)}.tmp"
        probe_url = self.url_for(probe_name)
        try:
            put_resp = requests.put(probe_url, data=b"st2at-webdav-probe", **self._session_kwargs())
            if put_resp.status_code not in {200, 201, 204}:
                raise RuntimeError(f"写入探测失败 (HTTP {put_resp.status_code})")
            del_resp = requests.delete(probe_url, **self._session_kwargs())
            if del_resp.status_code not in {200, 202, 204, 404}:
                raise RuntimeError(f"删除探测失败 (HTTP {del_resp.status_code})")
            steps.append(
                {"name": "rw", "label": "读写删除权限", "ok": True, "detail": "上传与清理测试通过"}
            )
        except Exception as exc:
            steps.append({"name": "rw", "label": "读写删除权限", "ok": False, "detail": str(exc)})
            return {
                "ok": False,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "steps": steps,
                "error": str(exc),
            }

        return {
            "ok": True,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "steps": steps,
            "error": "",
        }

    def upload(self, filename: str, data: bytes) -> None:
        self.ensure_dir()
        url = self.url_for(filename)
        resp = requests.put(
            url,
            data=data,
            headers={"Content-Type": "application/octet-stream"},
            **self._session_kwargs(),
        )
        if resp.status_code not in {200, 201, 204}:
            raise RuntimeError(f"WebDAV 上传失败 (HTTP {resp.status_code}): {resp.text[:200]}")

    def download(self, filename: str) -> bytes:
        url = self.url_for(filename)
        resp = requests.get(url, **self._session_kwargs())
        if resp.status_code != 200:
            raise RuntimeError(f"WebDAV 下载失败 (HTTP {resp.status_code})")
        return resp.content

    def delete(self, filename: str) -> None:
        url = self.url_for(filename)
        resp = requests.delete(url, **self._session_kwargs())
        if resp.status_code not in {200, 202, 204, 404}:
            raise RuntimeError(f"WebDAV 删除失败 (HTTP {resp.status_code})")

    def list_backups(self) -> list[dict[str, Any]]:
        target = self.url_for() + "/"
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:">'
            "<d:prop><d:getcontentlength/><d:getlastmodified/><d:resourcetype/></d:prop>"
            "</d:propfind>"
        )
        resp = requests.request(
            "PROPFIND",
            target,
            data=body.encode("utf-8"),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            **self._session_kwargs(),
        )
        if resp.status_code == 404:
            return []
        if resp.status_code not in {200, 207}:
            raise RuntimeError(f"读取远端备份列表失败 (HTTP {resp.status_code})")

        items: list[dict[str, Any]] = []
        root = ET.fromstring(resp.content)
        for response_el in root.iter():
            if not response_el.tag.endswith("}response") and response_el.tag != "response":
                continue
            href = ""
            size = 0
            last_mod = ""
            is_dir = False
            for child in response_el.iter():
                tag = child.tag.split("}")[-1].lower()
                if tag == "href" and child.text:
                    href = unquote(child.text.strip())
                elif tag == "getcontentlength" and child.text:
                    try:
                        size = int(child.text.strip())
                    except ValueError:
                        size = 0
                elif tag == "getlastmodified" and child.text:
                    last_mod = child.text.strip()
                elif tag == "collection":
                    is_dir = True

            if is_dir or not href:
                continue
            path_part = urlsplit(href).path.rstrip("/")
            name = path_part.split("/")[-1] if path_part else ""
            match = BACKUP_FILE_RE.match(name)
            if not match:
                continue
            ts_str, mode_tag, ext = match.groups()
            created_iso = ""
            try:
                dt = datetime.strptime(ts_str, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
                created_iso = dt.isoformat()
            except ValueError:
                created_iso = last_mod

            items.append(
                {
                    "filename": name,
                    "size": size,
                    "encrypted": ext == "st2bak" or mode_tag == "enc",
                    "created_at": created_iso,
                    "last_modified": last_mod,
                }
            )

        items.sort(key=lambda x: x["filename"], reverse=True)
        return items


class BackupManager:
    """Manages SQLite hot snapshots, WebDAV auto-backup scheduling, retention, and safe restore."""

    def __init__(self, *, store: AccountStore, default_proxy_url: str | None = None) -> None:
        self.store = store
        self.default_proxy_url = default_proxy_url or None
        self._lock = asyncio.Lock()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._debounce_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_backup_at: str = ""
        self._next_backup_at: str = ""
        self._last_status: str = "idle"
        self._last_message: str = ""
        self._last_filename: str = ""
        self._last_size: int = 0
        self._last_sha256: str = ""
        self._running_backup: bool = False

    def _snapshots_dir(self) -> Path:
        if self.store.db_path == ":memory:":
            base = Path(tempfile.gettempdir()) / "st2at_snapshots"
        else:
            base = Path(self.store.db_path).expanduser().resolve().parent / "snapshots"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def get_config(self) -> dict[str, Any]:
        cfg = self.store.get_settings()
        return {
            "enabled": _as_bool(cfg.get("webdav_enabled"), False),
            "url": cfg.get("webdav_url") or "",
            "username": cfg.get("webdav_username") or "",
            "password": cfg.get("webdav_password") or "",
            "remote_dir": cfg.get("webdav_remote_dir") or "/st2at-backups",
            "verify_tls": _as_bool(cfg.get("webdav_verify_tls"), True),
            "use_proxy": _as_bool(cfg.get("webdav_use_proxy"), False),
            "encrypt_enabled": _as_bool(cfg.get("webdav_encrypt_enabled"), True),
            "encrypt_password": cfg.get("webdav_encrypt_password") or "",
            "interval_min": _as_int(cfg.get("webdav_interval_min"), 360, low=5, high=43200),
            "on_change_enabled": _as_bool(cfg.get("webdav_on_change_enabled"), True),
            "skip_if_unchanged": _as_bool(cfg.get("webdav_skip_if_unchanged"), True),
            "retention_count": _as_int(cfg.get("webdav_retention_count"), 20, low=1, high=500),
            "retention_days": _as_int(cfg.get("webdav_retention_days"), 30, low=0, high=3650),
        }

    def public_config(self) -> dict[str, Any]:
        c = self.get_config()
        return {
            "enabled": c["enabled"],
            "url": c["url"],
            "username": c["username"],
            "password_configured": bool(c["password"]),
            "remote_dir": c["remote_dir"],
            "verify_tls": c["verify_tls"],
            "use_proxy": c["use_proxy"],
            "encrypt_enabled": c["encrypt_enabled"],
            "encrypt_password_configured": bool(c["encrypt_password"]),
            "interval_min": c["interval_min"],
            "on_change_enabled": c["on_change_enabled"],
            "skip_if_unchanged": c["skip_if_unchanged"],
            "retention_count": c["retention_count"],
            "retention_days": c["retention_days"],
            "status": self.status(),
        }

    def status(self) -> dict[str, Any]:
        c = self.get_config()
        return {
            "enabled": c["enabled"],
            "configured": bool(c["url"]),
            "running": self._running_backup,
            "last_backup_at": self._last_backup_at,
            "next_backup_at": self._next_backup_at,
            "last_status": self._last_status,
            "last_message": self._last_message,
            "last_filename": self._last_filename,
            "last_size": self._last_size,
            "encrypt_enabled": c["encrypt_enabled"] and bool(c["encrypt_password"]),
        }

    def _build_client(self, override: dict[str, Any] | None = None) -> WebDAVClient:
        c = self.get_config()
        if override:
            for k, v in override.items():
                if v is not None and not (k in {"password", "encrypt_password"} and v == ""):
                    c[k] = v
        proxy_url = self.default_proxy_url if c["use_proxy"] else None
        return WebDAVClient(
            base_url=c["url"],
            username=c["username"],
            password=c["password"],
            remote_dir=c["remote_dir"],
            verify_tls=c["verify_tls"],
            proxy_url=proxy_url,
        )

    # ── SQLite Safe Hot Snapshot & Archive ────────────────────────────────

    def _create_verified_snapshot_sync(self, dest_path: Path) -> dict[str, Any]:
        """Use SQLite backup API to create a consistent hot snapshot + PRAGMA integrity_check."""
        with self.store._lock:
            src_conn = self.store._connect()
            dst_conn = sqlite3.connect(str(dest_path))
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()
                self.store._close(src_conn)

        # Verify snapshot integrity & gather stats
        check_conn = sqlite3.connect(str(dest_path))
        try:
            integrity = check_conn.execute("PRAGMA integrity_check;").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                raise RuntimeError(f"SQLite 完整性校验失败: {integrity}")
            total_accounts = int(
                check_conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            )
            active_accounts = int(
                check_conn.execute(
                    "SELECT COUNT(*) FROM accounts WHERE access_token != ''"
                ).fetchone()[0]
            )
            # Compute logical content hash (accounts + settings) for change dedup
            rows_a = check_conn.execute(
                "SELECT id, email, password, totp_secret, workspace_id, session_token, "
                "access_token, expires_at, assigned_node, custom_proxy, auto_refresh "
                "FROM accounts ORDER BY id"
            ).fetchall()
            rows_s = check_conn.execute(
                "SELECT key, value FROM settings ORDER BY key"
            ).fetchall()
            h = hashlib.sha256()
            h.update(json.dumps({"accounts": rows_a, "settings": rows_s}, sort_keys=True).encode("utf-8"))
            content_sha = h.hexdigest()
        finally:
            check_conn.close()

        db_bytes = dest_path.read_bytes()
        return {
            "db_size": len(db_bytes),
            "db_sha256": hashlib.sha256(db_bytes).hexdigest(),
            "content_sha256": content_sha,
            "total_accounts": total_accounts,
            "active_accounts": active_accounts,
            "integrity": "ok",
        }

    def _build_backup_package_sync(
        self, *, encrypt: bool, encrypt_password: str
    ) -> tuple[str, bytes, dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        ts = now_dt.strftime("%Y%m%d-%H%M%S")

        with tempfile.TemporaryDirectory(prefix="st2at_bak_") as tmp:
            tmp_dir = Path(tmp)
            db_file = tmp_dir / "st2at.db"
            meta = self._create_verified_snapshot_sync(db_file)
            manifest = {
                "app": "st2at",
                "format_version": FORMAT_VERSION,
                "created_at": now_dt.isoformat(),
                "encrypted": bool(encrypt and encrypt_password),
                **meta,
            }
            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

            tar_buf = io.BytesIO()
            with tarfile.open(fileobj=tar_buf, mode="w:gz", compresslevel=6) as tf:
                tf.add(db_file, arcname="st2at.db")
                mi = tarfile.TarInfo(name="manifest.json")
                mi.size = len(manifest_bytes)
                mi.mtime = int(now_dt.timestamp())
                tf.addfile(mi, io.BytesIO(manifest_bytes))

            archive_bytes = tar_buf.getvalue()
            if encrypt and encrypt_password:
                payload = encrypt_bytes(archive_bytes, encrypt_password)
                filename = f"{BACKUP_PREFIX}{ts}-enc.st2bak"
            else:
                payload = archive_bytes
                filename = f"{BACKUP_PREFIX}{ts}-plain.tar.gz"
            return filename, payload, manifest

    def _extract_and_inspect_sync(
        self, blob: bytes, *, decrypt_password: str = ""
    ) -> tuple[bytes, dict[str, Any]]:
        encrypted = is_encrypted_blob(blob)
        raw_tar_gz = decrypt_bytes(blob, decrypt_password) if encrypted else blob

        try:
            with tarfile.open(fileobj=io.BytesIO(raw_tar_gz), mode="r:gz") as tf:
                names = tf.getnames()
                if "st2at.db" not in names:
                    raise ValueError("备份包缺少 st2at.db 文件")
                db_bytes = tf.extractfile("st2at.db").read()  # type: ignore[union-attr]
                manifest: dict[str, Any] = {}
                if "manifest.json" in names:
                    manifest = json.loads(
                        tf.extractfile("manifest.json").read().decode("utf-8")  # type: ignore[union-attr]
                    )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"解析备份归档失败: {exc}") from exc

        # Validate SQLite integrity in a temp file before returning
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf_db:
            tf_db.write(db_bytes)
            tmp_path = Path(tf_db.name)
        try:
            conn = sqlite3.connect(str(tmp_path))
            try:
                chk = conn.execute("PRAGMA integrity_check;").fetchone()
                if not chk or str(chk[0]).lower() != "ok":
                    raise ValueError(f"备份数据库完整性校验失败: {chk}")
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "accounts" not in tables:
                    raise ValueError("备份数据库缺少 accounts 表，不是有效的 st2at 备份")
                total_accounts = int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0])
                active_accounts = int(
                    conn.execute("SELECT COUNT(*) FROM accounts WHERE access_token != ''").fetchone()[0]
                )
            finally:
                conn.close()
        finally:
            tmp_path.unlink(missing_ok=True)

        db_sha = hashlib.sha256(db_bytes).hexdigest()
        if manifest.get("db_sha256") and manifest["db_sha256"] != db_sha:
            raise ValueError("备份 SHA-256 校验和不匹配，文件可能已损坏")

        manifest.setdefault("total_accounts", total_accounts)
        manifest.setdefault("active_accounts", active_accounts)
        manifest["db_size"] = len(db_bytes)
        manifest["db_sha256"] = db_sha
        manifest["encrypted"] = encrypted
        manifest["integrity"] = "ok"
        return db_bytes, manifest

    # ── Local Protection Snapshots ────────────────────────────────────────

    def create_local_snapshot_sync(self, label: str = "manual") -> dict[str, Any]:
        safe_label = re.sub(r"[^a-zA-Z0-9_-]", "", label)[:24] or "manual"
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        snap_dir = self._snapshots_dir()
        filename = f"snap-{ts}-{safe_label}.db"
        dest = snap_dir / filename
        meta = self._create_verified_snapshot_sync(dest)

        # Keep latest 10 local snapshots
        snaps = sorted(snap_dir.glob("snap-*.db"), reverse=True)
        for old in snaps[10:]:
            old.unlink(missing_ok=True)

        return {
            "filename": filename,
            "size": dest.stat().st_size,
            "created_at": utc_now_iso(),
            **meta,
        }

    def list_local_snapshots_sync(self) -> list[dict[str, Any]]:
        snap_dir = self._snapshots_dir()
        items: list[dict[str, Any]] = []
        for path in sorted(snap_dir.glob("snap-*.db"), reverse=True):
            stat = path.stat()
            items.append(
                {
                    "filename": path.name,
                    "size": stat.st_size,
                    "created_at": datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).isoformat(),
                }
            )
        return items

    def _replace_live_db_sync(self, db_bytes: bytes) -> dict[str, Any]:
        """Safely replace current SQLite database using backup API (keeps pre-restore snapshot)."""
        pre_snap = self.create_local_snapshot_sync(label="pre-restore")

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            tf.write(db_bytes)
            src_path = Path(tf.name)

        try:
            with self.store._lock:
                src_conn = sqlite3.connect(str(src_path))
                dst_conn = self.store._connect()
                try:
                    src_conn.backup(dst_conn)
                    dst_conn.commit()
                finally:
                    src_conn.close()
                    self.store._close(dst_conn)
            # Re-ensure schema/defaults in case backup was from an older version
            self.store._init_schema()
            accounts = self.store.list_accounts()
            return {
                "ok": True,
                "restored_accounts": len(accounts),
                "pre_restore_snapshot": pre_snap["filename"],
            }
        finally:
            src_path.unlink(missing_ok=True)

    # ── Public Async Operations ───────────────────────────────────────────

    async def test_connection(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            client = self._build_client(override)
        except Exception as exc:
            return {
                "ok": False,
                "latency_ms": 0,
                "steps": [{"name": "config", "label": "参数校验", "ok": False, "detail": str(exc)}],
                "error": str(exc),
            }
        return await asyncio.to_thread(client.test_connection)

    async def run_backup(
        self,
        *,
        source: str = "manual",
        force: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            c = self.get_config()
            if not c["url"]:
                return {"ok": False, "error": "请先配置 WebDAV 地址"}
            if c["encrypt_enabled"] and not c["encrypt_password"]:
                return {"ok": False, "error": "已开启加密备份，请先设置加密口令"}

            self._running_backup = True
            try:
                filename, payload, manifest = await asyncio.to_thread(
                    self._build_backup_package_sync,
                    encrypt=c["encrypt_enabled"],
                    encrypt_password=c["encrypt_password"],
                )

                if (
                    not force
                    and c["skip_if_unchanged"]
                    and self._last_sha256
                    and manifest["content_sha256"] == self._last_sha256
                ):
                    self._last_status = "skipped"
                    self._last_message = "数据无变更，跳过本次上传"
                    return {
                        "ok": True,
                        "skipped": True,
                        "message": self._last_message,
                        "manifest": manifest,
                    }

                client = self._build_client()
                await asyncio.to_thread(client.upload, filename, payload)

                # Apply retention policy (count + days)
                pruned = await asyncio.to_thread(
                    self._prune_remote_sync,
                    client,
                    keep_count=c["retention_count"],
                    keep_days=c["retention_days"],
                )

                self._last_backup_at = utc_now_iso()
                self._last_status = "ok"
                self._last_filename = filename
                self._last_size = len(payload)
                self._last_sha256 = manifest["content_sha256"]
                prune_note = f"，自动清理 {pruned} 份过期备份" if pruned else ""
                enc_note = "AES-256-GCM 加密" if manifest["encrypted"] else "GZIP 压缩"
                self._last_message = (
                    f"已备份 {filename} ({len(payload)} B · {enc_note} · "
                    f"{manifest['total_accounts']} 个账号{prune_note})"
                )

                self.store.add_log(
                    action="webdav_backup",
                    status="ok",
                    message=f"[{source}] {self._last_message}",
                )
                return {
                    "ok": True,
                    "skipped": False,
                    "filename": filename,
                    "size": len(payload),
                    "pruned": pruned,
                    "manifest": manifest,
                    "message": self._last_message,
                }
            except Exception as exc:
                self._last_status = "error"
                self._last_message = str(exc)
                self.store.add_log(
                    action="webdav_backup",
                    status="error",
                    message=f"[{source}] WebDAV 备份失败: {exc}",
                )
                return {"ok": False, "error": str(exc)}
            finally:
                self._running_backup = False

    def _prune_remote_sync(
        self, client: WebDAVClient, *, keep_count: int, keep_days: int
    ) -> int:
        backups = client.list_backups()
        if len(backups) <= 1:
            return 0
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=keep_days) if keep_days > 0 else None
        to_delete: list[str] = []

        for idx, item in enumerate(backups):
            if idx == 0:
                # Always keep at least the latest backup
                continue
            exceed_count = keep_count > 0 and idx >= keep_count
            exceed_days = False
            if cutoff and item.get("created_at"):
                try:
                    dt = datetime.fromisoformat(item["created_at"])
                    if dt < cutoff:
                        exceed_days = True
                except ValueError:
                    pass
            if exceed_count or exceed_days:
                to_delete.append(item["filename"])

        pruned = 0
        for fname in to_delete:
            try:
                client.delete(fname)
                pruned += 1
            except Exception:
                pass
        return pruned

    async def list_remote_backups(self) -> dict[str, Any]:
        c = self.get_config()
        if not c["url"]:
            return {"configured": False, "items": [], "total_size": 0, "error": ""}
        try:
            client = self._build_client()
            items = await asyncio.to_thread(client.list_backups)
            return {
                "configured": True,
                "items": items,
                "total": len(items),
                "total_size": sum(i["size"] for i in items),
                "error": "",
            }
        except Exception as exc:
            return {
                "configured": True,
                "items": [],
                "total": 0,
                "total_size": 0,
                "error": str(exc),
            }

    async def download_remote_backup(self, filename: str) -> bytes:
        if not BACKUP_FILE_RE.match(filename):
            raise ValueError("非法的备份文件名")
        client = self._build_client()
        return await asyncio.to_thread(client.download, filename)

    async def delete_remote_backup(self, filename: str) -> dict[str, Any]:
        if not BACKUP_FILE_RE.match(filename):
            raise ValueError("非法的备份文件名")
        client = self._build_client()
        await asyncio.to_thread(client.delete, filename)
        self.store.add_log(
            action="webdav_backup",
            status="info",
            message=f"已删除远端备份: {filename}",
        )
        return {"ok": True, "filename": filename}

    async def inspect_remote_backup(
        self, filename: str, *, password: str = ""
    ) -> dict[str, Any]:
        blob = await self.download_remote_backup(filename)
        pwd = password.strip() or self.get_config()["encrypt_password"]
        _, manifest = await asyncio.to_thread(
            self._extract_and_inspect_sync, blob, decrypt_password=pwd
        )
        return {"ok": True, "filename": filename, "size": len(blob), "manifest": manifest}

    async def restore_remote_backup(
        self, filename: str, *, password: str = ""
    ) -> dict[str, Any]:
        async with self._lock:
            blob = await self.download_remote_backup(filename)
            pwd = password.strip() or self.get_config()["encrypt_password"]
            db_bytes, manifest = await asyncio.to_thread(
                self._extract_and_inspect_sync, blob, decrypt_password=pwd
            )
            res = await asyncio.to_thread(self._replace_live_db_sync, db_bytes)
            self.store.add_log(
                action="webdav_restore",
                status="ok",
                message=(
                    f"已从 WebDAV 恢复 {filename}（恢复 {res['restored_accounts']} 个账号，"
                    f"恢复前快照: {res['pre_restore_snapshot']}）"
                ),
            )
            return {**res, "filename": filename, "manifest": manifest}

    async def create_local_snapshot(self, label: str = "manual") -> dict[str, Any]:
        snap = await asyncio.to_thread(self.create_local_snapshot_sync, label)
        self.store.add_log(
            action="webdav_backup",
            status="ok",
            message=f"已创建本地快照 {snap['filename']}（{snap['total_accounts']} 个账号）",
        )
        return {"ok": True, "snapshot": snap}

    async def list_local_snapshots(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_local_snapshots_sync)

    async def restore_local_snapshot(self, filename: str) -> dict[str, Any]:
        if not re.fullmatch(r"snap-[0-9-]+-[a-zA-Z0-9_-]+\.db", filename):
            raise ValueError("非法的本地快照文件名")
        path = self._snapshots_dir() / filename
        if not path.exists():
            raise FileNotFoundError("本地快照不存在")
        async with self._lock:
            db_bytes = path.read_bytes()
            res = await asyncio.to_thread(self._replace_live_db_sync, db_bytes)
            self.store.add_log(
                action="webdav_restore",
                status="ok",
                message=f"已回滚本地快照 {filename}（共 {res['restored_accounts']} 个账号）",
            )
            return {**res, "filename": filename}

    async def delete_local_snapshot(self, filename: str) -> dict[str, Any]:
        if not re.fullmatch(r"snap-[0-9-]+-[a-zA-Z0-9_-]+\.db", filename):
            raise ValueError("非法的本地快照文件名")
        path = self._snapshots_dir() / filename
        if path.exists():
            path.unlink()
        return {"ok": True, "filename": filename}

    # ── Background Scheduler & Debounced On-Change Trigger ────────────────

    def notify_data_changed(self) -> None:
        """Schedule a debounced backup (60s) when account data mutates."""
        c = self.get_config()
        if not (c["enabled"] and c["on_change_enabled"] and c["url"]):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
        self._debounce_task = loop.create_task(self._debounced_backup())

    async def _debounced_backup(self) -> None:
        try:
            await asyncio.sleep(60.0)
            await self.run_backup(source="on_change", force=False)
        except asyncio.CancelledError:
            return

    def start_scheduler(self) -> None:
        if self._scheduler_task is not None and not self._scheduler_task.done():
            return
        self._stop_event.clear()
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def stop_scheduler(self) -> None:
        self._stop_event.set()
        for task in (self._scheduler_task, self._debounce_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._scheduler_task = None
        self._debounce_task = None

    async def _scheduler_loop(self) -> None:
        # Short boot delay
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            c = self.get_config()
            interval_sec = max(300, c["interval_min"] * 60)
            if c["enabled"] and c["url"]:
                self._next_backup_at = (
                    datetime.now(timezone.utc) + timedelta(seconds=interval_sec)
                ).isoformat()
                try:
                    await self.run_backup(source="scheduled", force=False)
                except Exception as exc:
                    self._last_status = "error"
                    self._last_message = str(exc)
            else:
                self._next_backup_at = ""

            # Sleep in 60s chunks so config changes take effect promptly
            waited = 0
            while waited < interval_sec and not self._stop_event.is_set():
                step = min(60, interval_sec - waited)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=float(step))
                    return
                except asyncio.TimeoutError:
                    waited += step
                    # Re-check interval in case user shortened it
                    latest = self.get_config()
                    new_interval = max(300, latest["interval_min"] * 60)
                    if new_interval < interval_sec:
                        interval_sec = new_interval
