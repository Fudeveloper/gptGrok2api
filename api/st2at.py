"""Integrated ST2AT (SQLite account vault, auto AT refresh, Mihomo proxy routing, WebDAV encrypted backup)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from api.support import require_admin
import threading

from services.account_service import account_service
from services.config import config as host_config
from st2at.client import ST2ATClient
from st2at.config import Settings
from st2at.errors import ST2ATError
from st2at.manager import AccountManager, parse_import_line
from st2at.proxy_manager import ProxyManager
from st2at.store import AccountStore
from st2at.webdav_backup import BackupManager
from utils.log import logger


def _default_db_path() -> str:
    env_path = os.getenv("ST2AT_DB_PATH", "").strip()
    if env_path:
        return env_path
    data_dir = Path(os.getenv("CHATGPT2API_DATA_DIR", "data")).resolve()
    return str(data_dir / "st2at.db")


_host_pool_sync_lock = threading.Lock()


def _list_host_dedicated_proxies() -> list[dict[str, str]]:
    """Expose enabled multi-IP proxy nodes from gptGrok2api proxy_groups for lock-free concurrent ST2AT tasks."""
    try:
        groups = (host_config.data or {}).get("proxy_groups") or []
    except Exception:
        return []
    result: list[dict[str, str]] = []
    for grp in groups:
        if not isinstance(grp, dict) or grp.get("enabled") is False:
            continue
        for node in grp.get("nodes") or []:
            if not isinstance(node, dict) or node.get("enabled") is False:
                continue
            url = str(node.get("url") or "").strip()
            if not url:
                continue
            name = str(node.get("name") or node.get("id") or url).strip()
            result.append({"name": name, "url": url})
    return result


def _sync_token_into_host_pool(payload: dict[str, Any] | str) -> tuple[bool, str]:
    """Import full session_json into gptGrok2api pool, replace stale token for same email/user_id, and refresh quota."""
    with _host_pool_sync_lock:
        return _sync_token_into_host_pool_locked(payload)


def _sync_token_into_host_pool_locked(payload: dict[str, Any] | str) -> tuple[bool, str]:
    try:
        if isinstance(payload, str):
            item = {"access_token": payload, "accessToken": payload, "source_type": "session_json", "type": "free"}
        else:
            item = dict(payload)
            item["source_type"] = "session_json"

        access_token = str(item.get("access_token") or item.get("accessToken") or "").strip()
        if not access_token:
            return False, "缺少 access_token"

        email = str(item.get("email") or (item.get("user") or {}).get("email") or "").strip().lower()
        user_id = str(item.get("user_id") or (item.get("user") or {}).get("id") or "").strip()

        # Deduplicate stale tokens belonging to the same email or user_id
        stale_tokens: list[str] = []
        for existing in account_service.list_accounts():
            ex_tok = str(existing.get("access_token") or "").strip()
            if not ex_tok or ex_tok == access_token:
                continue
            ex_email = str(existing.get("email") or (existing.get("user") or {}).get("email") or "").strip().lower()
            ex_uid = str(existing.get("user_id") or (existing.get("user") or {}).get("id") or "").strip()
            if (email and ex_email == email) or (user_id and ex_uid == user_id):
                stale_tokens.append(ex_tok)
        replaced = 0
        if stale_tokens:
            del_res = account_service.delete_accounts(stale_tokens, return_items=False)
            replaced = int(del_res.get("removed") or 0)

        add_res = account_service.add_account_items([item], return_items=False)
        ref_res = account_service.refresh_accounts([access_token], remove_invalid=False)
        added = int(add_res.get("added") or 0)
        refreshed = int(ref_res.get("refreshed") or 0)
        errors = [e for e in (ref_res.get("errors") or []) if e]
        suffix = f"，额度刷新提示: {errors[0]}" if errors else ""
        return (
            True,
            f"已按 session_json 入池 (added={added}, refreshed={refreshed}, replaced={replaced}){suffix}",
        )
    except Exception as exc:
        return False, str(exc)


class ST2ATRuntime:
    """Lifecycle-managed singleton holding SQLite store, proxy allocator, refresher, and WebDAV backup."""

    def __init__(self) -> None:
        self._initialized = False
        self.settings: Settings | None = None
        self.store: AccountStore | None = None
        self.client: ST2ATClient | None = None
        self.proxy_manager: ProxyManager | None = None
        self.backup_manager: BackupManager | None = None
        self.manager: AccountManager | None = None

    def ensure_initialized(self, *, db_path: str | None = None) -> None:
        if self._initialized and db_path is None:
            return
        settings = Settings.from_env()
        resolved_db = db_path or _default_db_path()
        self.settings = settings
        self.store = AccountStore(resolved_db)
        self.client = ST2ATClient(**settings.client_kwargs())
        self.proxy_manager = ProxyManager(
            controller_url=settings.mihomo_api,
            proxy_url=settings.proxy or "http://mihomo:7890",
            group=settings.mihomo_group,
            secret=settings.mihomo_secret,
            dedicated_proxy_provider=_list_host_dedicated_proxies,
        )
        self.backup_manager = BackupManager(
            store=self.store,
            default_proxy_url=settings.proxy,
        )
        self.manager = AccountManager(
            store=self.store,
            client=self.client,
            proxy_manager=self.proxy_manager,
            on_data_changed=self.backup_manager.notify_data_changed,
            local_sync_handler=_sync_token_into_host_pool,
        )
        self._initialized = True

    def start(self) -> None:
        self.ensure_initialized()
        assert self.settings is not None
        assert self.manager is not None
        assert self.backup_manager is not None
        if self.settings.enable_scheduler:
            self.manager.start_scheduler()
            self.backup_manager.start_scheduler()
            logger.info({
                "event": "st2at_runtime_started",
                "db_path": self.store.db_path if self.store else "",
                "mihomo_api": self.settings.mihomo_api,
            })

    async def stop(self) -> None:
        if self.manager is not None:
            await self.manager.stop_scheduler()
        if self.backup_manager is not None:
            await self.backup_manager.stop_scheduler()


st2at_runtime = ST2ATRuntime()


# ── Pydantic Models ───────────────────────────────────────────────────────────


class AccountCreateBody(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(default="", max_length=200)
    totp_secret: str = Field(default="", max_length=200)
    workspace_id: str = Field(default="", max_length=200)
    session_token: str = Field(default="", max_length=32_768)
    assigned_node: str = Field(default="", max_length=200)
    custom_proxy: str = Field(default="", max_length=500)
    proxy_region: str = Field(default="JP", max_length=10)
    auto_refresh: bool = True
    auto_login: bool = False


class AccountImportBody(BaseModel):
    text: str = Field(default="", max_length=500_000)
    lines: list[str] = Field(default_factory=list)
    proxy_region: str = Field(default="JP", max_length=10)
    auto_refresh: bool = True
    auto_login: bool = False


class AccountUpdateBody(BaseModel):
    password: str | None = None
    totp_secret: str | None = None
    workspace_id: str | None = None
    session_token: str | None = None
    assigned_node: str | None = None
    custom_proxy: str | None = None
    proxy_region: str | None = None
    auto_refresh: bool | None = None


class BatchIdsBody(BaseModel):
    ids: list[int] = Field(default_factory=list)


class ProxyActivateBody(BaseModel):
    node: str = Field(min_length=1, max_length=200)


class SettingsUpdateBody(BaseModel):
    auto_refresh_enabled: bool | None = None
    refresh_check_interval_sec: int | None = Field(default=None, ge=30, le=86400)
    refresh_before_expiry_min: int | None = Field(default=None, ge=5, le=43200)
    batch_concurrency: int | None = Field(default=None, ge=1, le=16)
    fallback_relogin: bool | None = None
    auto_sync_grok: bool | None = None
    grok_api_url: str | None = None
    grok_api_token: str | None = None
    proxy_strategy: str | None = None
    max_proxy_retries: int | None = Field(default=None, ge=1, le=10)


class WebDAVConfigBody(BaseModel):
    enabled: bool | None = None
    url: str | None = None
    username: str | None = None
    password: str | None = None
    remote_dir: str | None = None
    verify_tls: bool | None = None
    use_proxy: bool | None = None
    encrypt_enabled: bool | None = None
    encrypt_password: str | None = None
    interval_min: int | None = Field(default=None, ge=5, le=43200)
    on_change_enabled: bool | None = None
    skip_if_unchanged: bool | None = None
    retention_count: int | None = Field(default=None, ge=1, le=500)
    retention_days: int | None = Field(default=None, ge=0, le=3650)


class WebDAVTestBody(BaseModel):
    url: str | None = None
    username: str | None = None
    password: str | None = None
    remote_dir: str | None = None
    verify_tls: bool | None = None
    use_proxy: bool | None = None


class BackupTargetBody(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    password: str = Field(default="", max_length=200)


class LocalSnapshotCreateBody(BaseModel):
    label: str = Field(default="manual", max_length=24)


class DirectRefreshBody(BaseModel):
    session_token: str = Field(min_length=1, max_length=32_768)
    workspace_id: str | None = Field(default=None, max_length=200)
    proxy: str | None = Field(default=None, max_length=500)


class DirectLoginBody(BaseModel):
    email: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=200)
    totp_secret: str = Field(min_length=1, max_length=200)
    proxy: str | None = Field(default=None, max_length=500)
    region: str = Field(default="JP", max_length=10)
    workspace_id: str | None = Field(default=None, max_length=200)


def _admin_dep(authorization: str | None = Header(default=None)) -> None:
    require_admin(authorization)


def create_router(runtime: ST2ATRuntime | None = None) -> APIRouter:
    rt = runtime or st2at_runtime
    router = APIRouter(
        prefix="/api/st2at",
        tags=["st2at"],
        dependencies=[Depends(_admin_dep)],
    )

    def _ready() -> tuple[AccountStore, AccountManager, ProxyManager, BackupManager, ST2ATClient]:
        rt.ensure_initialized()
        assert rt.store and rt.manager and rt.proxy_manager and rt.backup_manager and rt.client
        return rt.store, rt.manager, rt.proxy_manager, rt.backup_manager, rt.client

    # ── Overview ──────────────────────────────────────────────────────────

    @router.get("/overview")
    async def overview() -> dict[str, Any]:
        store, mgr, proxy_mgr, bm, _ = _ready()
        cfg = store.get_settings()
        refresh_before = int(cfg.get("refresh_before_expiry_min") or 7200)
        accounts = store.list_accounts(refresh_before_min=refresh_before)
        counts = {
            "total": len(accounts),
            "active": 0,
            "expiring": 0,
            "expired": 0,
            "pending": 0,
            "error": 0,
            "refreshing": 0,
        }
        for acc in accounts:
            st = acc["computed_status"]
            counts[st if st in counts else "pending"] += 1

        proxy_info = await proxy_mgr.list_nodes(store.node_assignment_counts())
        return {
            "accounts": counts,
            "proxies": {
                "available": proxy_info["available"],
                "group": proxy_info["group"],
                "selected": proxy_info["selected"],
                "total": proxy_info["total"],
                "healthy": proxy_info["healthy"],
                "error": proxy_info["error"],
            },
            "scheduler": mgr.scheduler_status(),
            "backup": bm.status(),
            "pool_import_enabled": bool(os.getenv("ST2AT_POOL_PASSWORD", "").strip()),
        }

    # ── Direct Stateless Endpoints ────────────────────────────────────────

    @router.post("/v1/refresh")
    async def direct_refresh(payload: DirectRefreshBody) -> dict[str, Any]:
        _, _, _, _, client = _ready()
        kwargs: dict[str, Any] = {"workspace_id": payload.workspace_id}
        if payload.proxy:
            kwargs["proxy"] = payload.proxy
        try:
            result = await client.refresh(payload.session_token, **kwargs)
            return result.to_dict()
        except ST2ATError as exc:
            raise HTTPException(status_code=exc.http_status, detail=exc.message) from exc

    @router.post("/v1/login")
    async def direct_login(payload: DirectLoginBody) -> dict[str, Any]:
        from st2at.login import login_with_password_totp

        _, _, _, _, client = _ready()
        proxy_url = payload.proxy or getattr(client, "proxy", None) or os.getenv("ST2AT_PROXY", "")
        result = await asyncio.to_thread(
            login_with_password_totp,
            payload.email,
            password=payload.password,
            totp_secret=payload.totp_secret,
            proxy=proxy_url or None,
            region=payload.region or "JP",
            workspace_id=payload.workspace_id or "",
        )
        return result.to_dict()

    # ── Accounts CRUD & Refresh/Login ─────────────────────────────────────

    @router.get("/accounts")
    async def list_accounts(
        search: str = Query(default=""),
        status: str = Query(default="all"),
        sort_by: str = Query(default="created_at"),
        sort_order: str = Query(default="desc"),
        imported_from: str = Query(default=""),
        imported_to: str = Query(default=""),
    ) -> dict[str, Any]:
        store, _, _, _, _ = _ready()
        cfg = store.get_settings()
        refresh_before = int(cfg.get("refresh_before_expiry_min") or 7200)
        items = store.list_accounts(
            search=search,
            status=status,
            refresh_before_min=refresh_before,
            sort_by=sort_by,
            sort_order=sort_order,
            imported_from=imported_from,
            imported_to=imported_to,
        )
        return {"total": len(items), "items": items}

    @router.post("/accounts")
    async def create_account(payload: AccountCreateBody) -> dict[str, Any]:
        store, mgr, _, bm, _ = _ready()
        try:
            acc, created = store.upsert_account(
                email=payload.email,
                password=payload.password,
                totp_secret=payload.totp_secret,
                workspace_id=payload.workspace_id,
                session_token=payload.session_token,
                assigned_node=payload.assigned_node,
                custom_proxy=payload.custom_proxy,
                proxy_region=payload.proxy_region,
                auto_refresh=payload.auto_refresh,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not acc.get("custom_proxy") and not acc.get("assigned_node"):
            await mgr.ensure_assigned_node(acc)
            acc = store.get_account(acc["id"]) or acc

        job = None
        if payload.auto_login and acc.get("has_credentials"):
            job = mgr.create_batch_job("login", [acc["id"]])

        bm.notify_data_changed()
        return {"ok": True, "created": created, "account": acc, "job": job}

    @router.post("/accounts/import")
    async def import_accounts(payload: AccountImportBody) -> dict[str, Any]:
        store, mgr, _, bm, _ = _ready()
        raw_lines = list(payload.lines)
        if payload.text:
            raw_lines.extend(payload.text.splitlines())

        created = 0
        updated = 0
        invalid = 0
        imported_ids: list[int] = []

        for line in raw_lines:
            if not line.strip() or line.strip().startswith("#"):
                continue
            parsed = parse_import_line(line)
            if not parsed:
                invalid += 1
                continue
            acc, is_new = store.upsert_account(
                email=parsed["email"],
                password=parsed["password"],
                totp_secret=parsed["totp_secret"],
                session_token=parsed["session_token"],
                workspace_id=parsed["workspace_id"],
                proxy_region=payload.proxy_region,
                auto_refresh=payload.auto_refresh,
            )
            await mgr.ensure_assigned_node(acc)
            imported_ids.append(acc["id"])
            if is_new:
                created += 1
            else:
                updated += 1

        store.add_log(
            action="import",
            status="ok",
            message=f"批量导入完成：新增 {created}，更新 {updated}，无效行 {invalid}",
        )
        job = mgr.create_batch_job("login", imported_ids) if (payload.auto_login and imported_ids) else None
        if created or updated:
            bm.notify_data_changed()
        return {
            "ok": True,
            "created": created,
            "updated": updated,
            "invalid": invalid,
            "ids": imported_ids,
            "job": job,
        }

    @router.post("/accounts/import-pool")
    async def import_from_pool() -> dict[str, Any]:
        _, mgr, _, _, _ = _ready()
        try:
            return await mgr.import_from_legacy_pool()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"导入旧号池失败: {exc}") from exc

    @router.patch("/accounts/{account_id:int}")
    async def update_account(account_id: int, payload: AccountUpdateBody) -> dict[str, Any]:
        store, _, _, bm, _ = _ready()
        updated = store.update_account(account_id, payload.model_dump(exclude_none=True))
        if not updated:
            raise HTTPException(status_code=404, detail="账号不存在")
        bm.notify_data_changed()
        return {"ok": True, "account": updated}

    @router.delete("/accounts/{account_id:int}")
    async def delete_account(account_id: int) -> dict[str, Any]:
        store, _, _, bm, _ = _ready()
        if not store.delete_account(account_id):
            raise HTTPException(status_code=404, detail="账号不存在")
        bm.notify_data_changed()
        return {"ok": True}

    @router.post("/accounts/batch-delete")
    async def batch_delete(payload: BatchIdsBody) -> dict[str, Any]:
        store, _, _, bm, _ = _ready()
        deleted = store.delete_accounts(payload.ids)
        if deleted:
            bm.notify_data_changed()
        return {"ok": True, "deleted": deleted}

    @router.post("/accounts/{account_id:int}/login")
    async def login_account(account_id: int) -> dict[str, Any]:
        _, mgr, _, _, _ = _ready()
        return await mgr.login_account(account_id, source="login")

    @router.post("/accounts/{account_id:int}/refresh")
    async def refresh_account(
        account_id: int,
        allow_relogin: bool | None = Query(default=None),
    ) -> dict[str, Any]:
        _, mgr, _, _, _ = _ready()
        return await mgr.refresh_account(
            account_id, source="refresh", allow_relogin=allow_relogin
        )

    @router.post("/accounts/{account_id:int}/sync")
    async def sync_account(account_id: int) -> dict[str, Any]:
        _, mgr, _, _, _ = _ready()
        return await mgr.sync_account(account_id)

    @router.post("/accounts/refresh-all")
    async def refresh_all(payload: BatchIdsBody | None = None) -> dict[str, Any]:
        store, mgr, _, _, _ = _ready()
        ids = payload.ids if (payload and payload.ids) else [a["id"] for a in store.list_accounts()]
        if not ids:
            return {"ok": True, "job": None, "message": "暂无可刷新的账号"}
        return {"ok": True, "job": mgr.create_batch_job("refresh", ids)}

    @router.post("/accounts/login-pending")
    async def login_pending(payload: BatchIdsBody | None = None) -> dict[str, Any]:
        store, mgr, _, _, _ = _ready()
        if payload and payload.ids:
            ids = payload.ids
        else:
            ids = [
                a["id"]
                for a in store.list_accounts()
                if a["has_credentials"]
                and (not a["access_token"] or a["computed_status"] in {"pending", "error", "expired"})
            ]
        if not ids:
            return {"ok": True, "job": None, "message": "没有待登录的账号"}
        return {"ok": True, "job": mgr.create_batch_job("login", ids)}

    @router.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        _, mgr, _, _, _ = _ready()
        job = mgr.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return job

    @router.get("/accounts/export")
    async def export_accounts(ids: str = Query(default="")) -> list[dict[str, Any]]:
        store, _, _, _, _ = _ready()
        accounts = store.list_accounts()
        if ids.strip():
            wanted = {int(x) for x in ids.split(",") if x.strip().isdigit()}
            accounts = [a for a in accounts if a["id"] in wanted]
        return [
            {
                "id": a["id"],
                "email": a["email"],
                "password": a["password"],
                "totp_secret": a["totp_secret"],
                "workspace_id": a["workspace_id"],
                "access_token": a["access_token"],
                "session_token": a["session_token"],
                "account_id": a["account_id"],
                "plan_type": a["plan_type"],
                "expires_at": a["expires_at"],
                "assigned_node": a["assigned_node"],
                "status": a["computed_status"],
            }
            for a in accounts
        ]

    # ── Proxy Pool Management ─────────────────────────────────────────────

    @router.get("/proxies")
    async def list_proxies() -> dict[str, Any]:
        store, _, proxy_mgr, _, _ = _ready()
        return await proxy_mgr.list_nodes(store.node_assignment_counts())

    @router.post("/proxies/test")
    async def test_proxies() -> dict[str, Any]:
        store, _, proxy_mgr, _, _ = _ready()
        try:
            delays = await proxy_mgr.test_group_delays()
            info = await proxy_mgr.list_nodes(store.node_assignment_counts())
            return {"ok": True, "tested": len(delays), "proxies": info}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"代理测速失败: {exc}") from exc

    @router.post("/proxies/rebalance")
    async def rebalance_proxies() -> dict[str, Any]:
        _, mgr, _, _, _ = _ready()
        return await mgr.rebalance_proxies()

    @router.post("/proxies/activate")
    async def activate_proxy(payload: ProxyActivateBody) -> dict[str, Any]:
        _, _, proxy_mgr, _, _ = _ready()
        try:
            await proxy_mgr.activate_node(payload.node)
            return {"ok": True, "selected": payload.node}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"切换节点失败: {exc}") from exc

    @router.post("/proxies/clear-cooldowns")
    async def clear_cooldowns() -> dict[str, Any]:
        _, _, proxy_mgr, _, _ = _ready()
        proxy_mgr.clear_cooldowns()
        return {"ok": True}

    # ── Settings & Logs ───────────────────────────────────────────────────

    @router.get("/settings")
    async def get_settings() -> dict[str, Any]:
        store, mgr, _, _, _ = _ready()
        cfg = store.get_settings()
        return {
            "auto_refresh_enabled": cfg.get("auto_refresh_enabled") == "true",
            "refresh_check_interval_sec": int(cfg.get("refresh_check_interval_sec") or 300),
            "refresh_before_expiry_min": int(cfg.get("refresh_before_expiry_min") or 7200),
            "batch_concurrency": int(cfg.get("batch_concurrency") or 5),
            "fallback_relogin": cfg.get("fallback_relogin") == "true",
            "auto_sync_grok": cfg.get("auto_sync_grok") == "true",
            "grok_api_url": cfg.get("grok_api_url") or "",
            "grok_api_token_configured": bool(cfg.get("grok_api_token")),
            "proxy_strategy": cfg.get("proxy_strategy") or "least_used",
            "max_proxy_retries": int(cfg.get("max_proxy_retries") or 3),
            "scheduler": mgr.scheduler_status(),
        }

    @router.put("/settings")
    async def update_settings(payload: SettingsUpdateBody) -> dict[str, Any]:
        store, _, _, _, _ = _ready()
        updates = payload.model_dump(exclude_none=True)
        if "grok_api_token" in updates and updates["grok_api_token"] == "":
            updates.pop("grok_api_token")
        if "proxy_strategy" in updates and updates["proxy_strategy"] not in {
            "least_used",
            "lowest_delay",
            "round_robin",
        }:
            raise HTTPException(status_code=400, detail="不支持的代理策略")
        store.update_settings(updates)
        store.add_log(
            action="settings",
            status="ok",
            message=f"更新自动刷新配置: {', '.join(updates.keys())}",
        )
        return await get_settings()

    @router.get("/logs")
    async def list_logs(
        limit: int = Query(default=100, ge=1, le=500),
        action: str = Query(default="all"),
    ) -> dict[str, Any]:
        store, _, _, _, _ = _ready()
        items = store.list_logs(limit=limit, action=action)
        return {"total": len(items), "items": items}

    # ── WebDAV Backup & Local Snapshots ───────────────────────────────────

    @router.get("/backup/config")
    async def get_backup_config() -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        return bm.public_config()

    @router.put("/backup/config")
    async def update_backup_config(payload: WebDAVConfigBody) -> dict[str, Any]:
        store, _, _, bm, _ = _ready()
        raw = payload.model_dump(exclude_none=True)
        key_map = {
            "enabled": "webdav_enabled",
            "url": "webdav_url",
            "username": "webdav_username",
            "password": "webdav_password",
            "remote_dir": "webdav_remote_dir",
            "verify_tls": "webdav_verify_tls",
            "use_proxy": "webdav_use_proxy",
            "encrypt_enabled": "webdav_encrypt_enabled",
            "encrypt_password": "webdav_encrypt_password",
            "interval_min": "webdav_interval_min",
            "on_change_enabled": "webdav_on_change_enabled",
            "skip_if_unchanged": "webdav_skip_if_unchanged",
            "retention_count": "webdav_retention_count",
            "retention_days": "webdav_retention_days",
        }
        mapped: dict[str, Any] = {}
        for k, v in raw.items():
            if k in {"password", "encrypt_password"} and isinstance(v, str) and not v.strip():
                continue
            mapped[key_map[k]] = v
        if mapped:
            store.update_settings(mapped)
            store.add_log(action="webdav_backup", status="info", message="已更新 WebDAV 备份配置")
        return bm.public_config()

    @router.post("/backup/test")
    async def test_backup(payload: WebDAVTestBody | None = None) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        override = payload.model_dump(exclude_none=True) if payload else None
        return await bm.test_connection(override)

    @router.post("/backup/run")
    async def run_backup() -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        return await bm.run_backup(source="manual", force=True)

    @router.get("/backup/remote")
    async def list_remote_backups() -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        return await bm.list_remote_backups()

    @router.post("/backup/remote/inspect")
    async def inspect_remote_backup(payload: BackupTargetBody) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        try:
            return await bm.inspect_remote_backup(payload.filename, password=payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"预检远端备份失败: {exc}") from exc

    @router.post("/backup/remote/restore")
    async def restore_remote_backup(payload: BackupTargetBody) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        try:
            return await bm.restore_remote_backup(payload.filename, password=payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"恢复远端备份失败: {exc}") from exc

    @router.get("/backup/remote/download")
    async def download_remote_backup(
        filename: str = Query(min_length=1, max_length=255),
    ) -> Response:
        _, _, _, bm, _ = _ready()
        try:
            blob = await bm.download_remote_backup(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"下载远端备份失败: {exc}") from exc
        return Response(
            content=blob,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.delete("/backup/remote/{filename}")
    async def delete_remote_backup(filename: str) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        try:
            return await bm.delete_remote_backup(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"删除远端备份失败: {exc}") from exc

    @router.get("/backup/snapshots")
    async def list_snapshots() -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        items = await bm.list_local_snapshots()
        return {"total": len(items), "items": items}

    @router.post("/backup/snapshots")
    async def create_snapshot(payload: LocalSnapshotCreateBody | None = None) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        label = payload.label if payload else "manual"
        return await bm.create_local_snapshot(label=label)

    @router.post("/backup/snapshots/restore")
    async def restore_snapshot(payload: BackupTargetBody) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        try:
            return await bm.restore_local_snapshot(payload.filename)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/backup/snapshots/{filename}")
    async def delete_snapshot(filename: str) -> dict[str, Any]:
        _, _, _, bm, _ = _ready()
        try:
            return await bm.delete_local_snapshot(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
