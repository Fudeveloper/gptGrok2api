"""FastAPI service: stateless ST -> AT endpoints + SQLite account/proxy/auto-refresh admin API."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import __version__
from .client import ST2ATClient
from .config import Settings
from .errors import ST2ATError
from .manager import AccountManager, parse_import_line
from .proxy_manager import ProxyManager
from .store import AccountStore
from .webdav_backup import BackupManager

DESCRIPTION = (
    "ChatGPT ST -> AT exchanger with SQLite account storage, automatic AT refresh, "
    "and Mihomo proxy auto-assignment."
)

_TOKEN_TTL_SECONDS = 7 * 86400


# ── Auth Helpers ──────────────────────────────────────────────────────────────


def _sign_admin_token(password: str, expires_at: int) -> str:
    msg = f"st2at-admin:{expires_at}".encode("utf-8")
    sig = hmac.new(password.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"{expires_at}.{sig}"


def _verify_admin_token(password: str, token: str) -> bool:
    if not password:
        return True
    if not token or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        expires_at = int(exp_str)
    except ValueError:
        return False
    if expires_at < int(time.time()):
        return False
    expected = _sign_admin_token(password, expires_at).split(".", 1)[1]
    return hmac.compare_digest(sig, expected)


# ── Request / Response Models ─────────────────────────────────────────────────


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_token: str = Field(
        min_length=1,
        max_length=32_768,
        description="Raw ST, Cookie header, or full browser cookie string.",
    )
    workspace_id: str | None = Field(
        default=None,
        max_length=200,
        description="Optional workspace/account id for workspace token exchange.",
    )
    proxy: str | None = Field(
        default=None,
        max_length=500,
        description="Optional proxy override for this request.",
    )

    @field_validator("session_token")
    @classmethod
    def _strip_token(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("session_token is empty")
        return value

    @field_validator("workspace_id")
    @classmethod
    def _strip_workspace(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


class RefreshResponse(BaseModel):
    access_token: str
    session_token: str | None = None
    id_token: str | None = None
    token_type: str = "Bearer"
    email: str | None = None
    user_id: str | None = None
    account_id: str | None = None
    plan_type: str | None = None
    expires_at: datetime | None = None


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=200)
    totp_secret: str = Field(min_length=1, max_length=200)
    proxy: str | None = Field(default=None, max_length=500)
    region: str = Field(default="JP", max_length=10)
    workspace_id: str | None = Field(default=None, max_length=200)


class LoginResponse(BaseModel):
    ok: bool
    email: str | None = None
    access_token: str | None = None
    session_token: str | None = None
    account_id: str | None = None
    expires_at: datetime | None = None
    error: str | None = None


class ErrorResponse(BaseModel):
    error: dict[str, str]


class AdminAuthRequest(BaseModel):
    password: str = Field(default="", max_length=200)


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


# ── App Factory ───────────────────────────────────────────────────────────────


def create_app(
    client: ST2ATClient | None = None,
    *,
    db_path: str | None = None,
    enable_scheduler: bool | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = Settings.from_env()
        app.state.settings = settings

        if client is not None:
            app.state.client = client
            resolved_db = db_path or ":memory:"
            run_scheduler = bool(enable_scheduler) if enable_scheduler is not None else False
        else:
            app.state.client = ST2ATClient(**settings.client_kwargs())
            resolved_db = db_path or settings.db_path
            run_scheduler = (
                settings.enable_scheduler
                if enable_scheduler is None
                else bool(enable_scheduler)
            )

        store = AccountStore(resolved_db)
        proxy_mgr = ProxyManager(
            controller_url=settings.mihomo_api,
            proxy_url=settings.proxy or "http://mihomo:7890",
            group=settings.mihomo_group,
            secret=settings.mihomo_secret,
        )
        backup_mgr = BackupManager(
            store=store,
            default_proxy_url=settings.proxy,
        )
        manager = AccountManager(
            store=store,
            client=app.state.client,
            proxy_manager=proxy_mgr,
            on_data_changed=backup_mgr.notify_data_changed,
        )
        app.state.store = store
        app.state.proxy_manager = proxy_mgr
        app.state.backup_manager = backup_mgr
        app.state.manager = manager

        if run_scheduler:
            manager.start_scheduler()
            backup_mgr.start_scheduler()
        try:
            yield
        finally:
            await manager.stop_scheduler()
            await backup_mgr.stop_scheduler()

    app = FastAPI(
        title="st2at",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ST2ATError)
    async def _st2at_error(_request: Request, exc: ST2ATError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    def _require_admin(
        request: Request,
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
    ) -> None:
        password = request.app.state.settings.admin_password
        if not password:
            return
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        elif x_admin_token:
            token = x_admin_token.strip()
        if not _verify_admin_token(password, token):
            raise HTTPException(status_code=401, detail="未认证或会话已过期")

    # ── Core Stateless Endpoints ──────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index() -> HTMLResponse:
        from .web import INDEX_HTML

        return HTMLResponse(INDEX_HTML)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post(
        "/v1/refresh",
        response_model=RefreshResponse,
        responses={
            400: {"model": ErrorResponse},
            401: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
            502: {"model": ErrorResponse},
        },
    )
    async def refresh(payload: RefreshRequest, request: Request) -> RefreshResponse:
        kwargs: dict[str, Any] = {"workspace_id": payload.workspace_id}
        if payload.proxy:
            kwargs["proxy"] = payload.proxy
        result = await request.app.state.client.refresh(
            payload.session_token,
            **kwargs,
        )
        return RefreshResponse(**result.to_dict())

    @app.post(
        "/v1/login",
        response_model=LoginResponse,
        responses={400: {"model": ErrorResponse}},
    )
    async def login(payload: LoginRequest, request: Request) -> LoginResponse:
        from st2at.login import login_with_password_totp

        client_obj = request.app.state.client
        proxy_url = (
            payload.proxy
            or getattr(client_obj, "proxy", None)
            or os.getenv("ST2AT_PROXY", "")
        )

        result = await asyncio.to_thread(
            login_with_password_totp,
            payload.email,
            password=payload.password,
            totp_secret=payload.totp_secret,
            proxy=proxy_url or None,
            region=payload.region or "JP",
            workspace_id=payload.workspace_id or "",
        )
        return LoginResponse(**result.to_dict())

    # ── Auth Endpoints ────────────────────────────────────────────────────

    @app.get("/v1/auth/status")
    async def auth_status(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        password = request.app.state.settings.admin_password
        if not password:
            return {"auth_required": False, "authenticated": True}
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        return {
            "auth_required": True,
            "authenticated": _verify_admin_token(password, token),
        }

    @app.post("/v1/auth/login")
    async def auth_login(payload: AdminAuthRequest, request: Request) -> dict[str, Any]:
        password = request.app.state.settings.admin_password
        if not password:
            return {"ok": True, "auth_required": False, "token": ""}
        if not hmac.compare_digest(payload.password, password):
            raise HTTPException(status_code=401, detail="访问密码错误")
        expires_at = int(time.time()) + _TOKEN_TTL_SECONDS
        token = _sign_admin_token(password, expires_at)
        return {"ok": True, "auth_required": True, "token": token, "expires_at": expires_at}

    # ── Admin Overview ────────────────────────────────────────────────────

    @app.get("/v1/admin/overview", dependencies=[Depends(_require_admin)])
    async def admin_overview(request: Request) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        mgr: AccountManager = request.app.state.manager
        proxy_mgr: ProxyManager = request.app.state.proxy_manager

        cfg = store.get_settings()
        refresh_before = int(cfg.get("refresh_before_expiry_min") or 360)
        accounts = store.list_accounts(refresh_before_min=refresh_before)
        counts = {"total": len(accounts), "active": 0, "expiring": 0, "expired": 0, "pending": 0, "error": 0, "refreshing": 0}
        for acc in accounts:
            st = acc["computed_status"]
            if st in counts:
                counts[st] += 1
            else:
                counts["pending"] += 1

        node_counts = store.node_assignment_counts()
        proxy_info = await proxy_mgr.list_nodes(node_counts)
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
            "backup": request.app.state.backup_manager.status(),
            "pool_import_enabled": bool(os.getenv("ST2AT_POOL_PASSWORD", "").strip()),
        }

    # ── Admin Accounts CRUD & Operations ──────────────────────────────────

    @app.get("/v1/admin/accounts", dependencies=[Depends(_require_admin)])
    async def admin_list_accounts(
        request: Request,
        search: str = Query(default=""),
        status: str = Query(default="all"),
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        cfg = store.get_settings()
        refresh_before = int(cfg.get("refresh_before_expiry_min") or 360)
        items = store.list_accounts(
            search=search,
            status=status,
            refresh_before_min=refresh_before,
        )
        return {"total": len(items), "items": items}

    @app.post("/v1/admin/accounts", dependencies=[Depends(_require_admin)])
    async def admin_create_account(
        payload: AccountCreateBody, request: Request
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        mgr: AccountManager = request.app.state.manager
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

        request.app.state.backup_manager.notify_data_changed()
        return {"ok": True, "created": created, "account": acc, "job": job}

    @app.post("/v1/admin/accounts/import", dependencies=[Depends(_require_admin)])
    async def admin_import_accounts(
        payload: AccountImportBody, request: Request
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        mgr: AccountManager = request.app.state.manager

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

        job = None
        if payload.auto_login and imported_ids:
            job = mgr.create_batch_job("login", imported_ids)

        if created or updated:
            request.app.state.backup_manager.notify_data_changed()

        return {
            "ok": True,
            "created": created,
            "updated": updated,
            "invalid": invalid,
            "ids": imported_ids,
            "job": job,
        }

    @app.post("/v1/admin/accounts/import-pool", dependencies=[Depends(_require_admin)])
    async def admin_import_from_pool(request: Request) -> dict[str, Any]:
        mgr: AccountManager = request.app.state.manager
        try:
            return await mgr.import_from_legacy_pool()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"导入旧号池失败: {exc}") from exc

    @app.patch("/v1/admin/accounts/{account_id:int}", dependencies=[Depends(_require_admin)])
    async def admin_update_account(
        account_id: int, payload: AccountUpdateBody, request: Request
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        updated = store.update_account(account_id, payload.model_dump(exclude_none=True))
        if not updated:
            raise HTTPException(status_code=404, detail="账号不存在")
        request.app.state.backup_manager.notify_data_changed()
        return {"ok": True, "account": updated}

    @app.delete("/v1/admin/accounts/{account_id:int}", dependencies=[Depends(_require_admin)])
    async def admin_delete_account(account_id: int, request: Request) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        if not store.delete_account(account_id):
            raise HTTPException(status_code=404, detail="账号不存在")
        request.app.state.backup_manager.notify_data_changed()
        return {"ok": True}

    @app.post("/v1/admin/accounts/batch-delete", dependencies=[Depends(_require_admin)])
    async def admin_batch_delete(payload: BatchIdsBody, request: Request) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        deleted = store.delete_accounts(payload.ids)
        if deleted:
            request.app.state.backup_manager.notify_data_changed()
        return {"ok": True, "deleted": deleted}

    @app.post("/v1/admin/accounts/{account_id:int}/login", dependencies=[Depends(_require_admin)])
    async def admin_login_account(account_id: int, request: Request) -> dict[str, Any]:
        mgr: AccountManager = request.app.state.manager
        return await mgr.login_account(account_id, source="login")

    @app.post("/v1/admin/accounts/{account_id:int}/refresh", dependencies=[Depends(_require_admin)])
    async def admin_refresh_account(
        account_id: int,
        request: Request,
        allow_relogin: bool | None = Query(default=None),
    ) -> dict[str, Any]:
        mgr: AccountManager = request.app.state.manager
        return await mgr.refresh_account(
            account_id, source="refresh", allow_relogin=allow_relogin
        )

    @app.post("/v1/admin/accounts/{account_id:int}/sync", dependencies=[Depends(_require_admin)])
    async def admin_sync_account(account_id: int, request: Request) -> dict[str, Any]:
        mgr: AccountManager = request.app.state.manager
        return await mgr.sync_account(account_id)

    @app.post("/v1/admin/accounts/refresh-all", dependencies=[Depends(_require_admin)])
    async def admin_refresh_all(
        request: Request, payload: BatchIdsBody | None = None
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        mgr: AccountManager = request.app.state.manager
        if payload and payload.ids:
            ids = payload.ids
        else:
            ids = [a["id"] for a in store.list_accounts()]
        if not ids:
            return {"ok": True, "job": None, "message": "暂无可刷新的账号"}
        job = mgr.create_batch_job("refresh", ids)
        return {"ok": True, "job": job}

    @app.post("/v1/admin/accounts/login-pending", dependencies=[Depends(_require_admin)])
    async def admin_login_pending(
        request: Request, payload: BatchIdsBody | None = None
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        mgr: AccountManager = request.app.state.manager
        if payload and payload.ids:
            ids = payload.ids
        else:
            accounts = store.list_accounts()
            ids = [
                a["id"]
                for a in accounts
                if a["has_credentials"]
                and (not a["access_token"] or a["computed_status"] in {"pending", "error", "expired"})
            ]
        if not ids:
            return {"ok": True, "job": None, "message": "没有待登录的账号"}
        job = mgr.create_batch_job("login", ids)
        return {"ok": True, "job": job}

    @app.get("/v1/admin/jobs/{job_id}", dependencies=[Depends(_require_admin)])
    async def admin_get_job(job_id: str, request: Request) -> dict[str, Any]:
        mgr: AccountManager = request.app.state.manager
        job = mgr.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return job

    @app.get("/v1/admin/accounts/export", dependencies=[Depends(_require_admin)])
    async def admin_export_accounts(
        request: Request,
        ids: str = Query(default=""),
    ) -> list[dict[str, Any]]:
        store: AccountStore = request.app.state.store
        accounts = store.list_accounts()
        if ids.strip():
            wanted = {
                int(x) for x in ids.split(",") if x.strip().isdigit()
            }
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

    # ── Proxy Management Endpoints ────────────────────────────────────────

    @app.get("/v1/admin/proxies", dependencies=[Depends(_require_admin)])
    async def admin_list_proxies(request: Request) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        proxy_mgr: ProxyManager = request.app.state.proxy_manager
        return await proxy_mgr.list_nodes(store.node_assignment_counts())

    @app.post("/v1/admin/proxies/test", dependencies=[Depends(_require_admin)])
    async def admin_test_proxies(request: Request) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        proxy_mgr: ProxyManager = request.app.state.proxy_manager
        try:
            delays = await proxy_mgr.test_group_delays()
            info = await proxy_mgr.list_nodes(store.node_assignment_counts())
            return {"ok": True, "tested": len(delays), "proxies": info}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"代理测速失败: {exc}") from exc

    @app.post("/v1/admin/proxies/rebalance", dependencies=[Depends(_require_admin)])
    async def admin_rebalance_proxies(request: Request) -> dict[str, Any]:
        mgr: AccountManager = request.app.state.manager
        return await mgr.rebalance_proxies()

    @app.post("/v1/admin/proxies/activate", dependencies=[Depends(_require_admin)])
    async def admin_activate_proxy(
        payload: ProxyActivateBody, request: Request
    ) -> dict[str, Any]:
        proxy_mgr: ProxyManager = request.app.state.proxy_manager
        try:
            await proxy_mgr.activate_node(payload.node)
            return {"ok": True, "selected": payload.node}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"切换节点失败: {exc}") from exc

    @app.post("/v1/admin/proxies/clear-cooldowns", dependencies=[Depends(_require_admin)])
    async def admin_clear_cooldowns(request: Request) -> dict[str, Any]:
        proxy_mgr: ProxyManager = request.app.state.proxy_manager
        proxy_mgr.clear_cooldowns()
        return {"ok": True}

    # ── Settings & Logs ───────────────────────────────────────────────────

    @app.get("/v1/admin/settings", dependencies=[Depends(_require_admin)])
    async def admin_get_settings(request: Request) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        mgr: AccountManager = request.app.state.manager
        cfg = store.get_settings()
        return {
            "auto_refresh_enabled": cfg.get("auto_refresh_enabled") == "true",
            "refresh_check_interval_sec": int(cfg.get("refresh_check_interval_sec") or 300),
            "refresh_before_expiry_min": int(cfg.get("refresh_before_expiry_min") or 360),
            "fallback_relogin": cfg.get("fallback_relogin") == "true",
            "auto_sync_grok": cfg.get("auto_sync_grok") == "true",
            "grok_api_url": cfg.get("grok_api_url") or "",
            "grok_api_token_configured": bool(cfg.get("grok_api_token")),
            "proxy_strategy": cfg.get("proxy_strategy") or "least_used",
            "max_proxy_retries": int(cfg.get("max_proxy_retries") or 3),
            "scheduler": mgr.scheduler_status(),
        }

    @app.put("/v1/admin/settings", dependencies=[Depends(_require_admin)])
    async def admin_update_settings(
        payload: SettingsUpdateBody, request: Request
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        updates = payload.model_dump(exclude_none=True)
        # Never overwrite stored token with empty mask unless explicitly provided non-empty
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
            message=f"更新系统配置: {', '.join(updates.keys())}",
        )
        return await admin_get_settings(request)

    @app.get("/v1/admin/logs", dependencies=[Depends(_require_admin)])
    async def admin_list_logs(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        action: str = Query(default="all"),
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        items = store.list_logs(limit=limit, action=action)
        return {"total": len(items), "items": items}

    # ── WebDAV Auto-Backup & Local Snapshots ──────────────────────────────

    @app.get("/v1/admin/backup/config", dependencies=[Depends(_require_admin)])
    async def admin_get_backup_config(request: Request) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        return bm.public_config()

    @app.put("/v1/admin/backup/config", dependencies=[Depends(_require_admin)])
    async def admin_update_backup_config(
        payload: WebDAVConfigBody, request: Request
    ) -> dict[str, Any]:
        store: AccountStore = request.app.state.store
        bm: BackupManager = request.app.state.backup_manager
        raw = payload.model_dump(exclude_none=True)
        mapped: dict[str, Any] = {}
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
        for k, v in raw.items():
            # Preserve existing secret when left blank in form
            if k in {"password", "encrypt_password"} and isinstance(v, str) and not v.strip():
                continue
            mapped[key_map[k]] = v
        if mapped:
            store.update_settings(mapped)
            store.add_log(
                action="webdav_backup",
                status="info",
                message="已更新 WebDAV 自动备份配置",
            )
        return bm.public_config()

    @app.post("/v1/admin/backup/test", dependencies=[Depends(_require_admin)])
    async def admin_test_backup(
        request: Request, payload: WebDAVTestBody | None = None
    ) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        override = payload.model_dump(exclude_none=True) if payload else None
        return await bm.test_connection(override)

    @app.post("/v1/admin/backup/run", dependencies=[Depends(_require_admin)])
    async def admin_run_backup(request: Request) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        return await bm.run_backup(source="manual", force=True)

    @app.get("/v1/admin/backup/remote", dependencies=[Depends(_require_admin)])
    async def admin_list_remote_backups(request: Request) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        return await bm.list_remote_backups()

    @app.post("/v1/admin/backup/remote/inspect", dependencies=[Depends(_require_admin)])
    async def admin_inspect_remote_backup(
        payload: BackupTargetBody, request: Request
    ) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        try:
            return await bm.inspect_remote_backup(
                payload.filename, password=payload.password
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"预检远端备份失败: {exc}") from exc

    @app.post("/v1/admin/backup/remote/restore", dependencies=[Depends(_require_admin)])
    async def admin_restore_remote_backup(
        payload: BackupTargetBody, request: Request
    ) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        try:
            return await bm.restore_remote_backup(
                payload.filename, password=payload.password
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"恢复远端备份失败: {exc}") from exc

    @app.get("/v1/admin/backup/remote/download", dependencies=[Depends(_require_admin)])
    async def admin_download_remote_backup(
        request: Request,
        filename: str = Query(min_length=1, max_length=255),
    ) -> Response:
        bm: BackupManager = request.app.state.backup_manager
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

    @app.delete("/v1/admin/backup/remote/{filename}", dependencies=[Depends(_require_admin)])
    async def admin_delete_remote_backup(
        filename: str, request: Request
    ) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        try:
            return await bm.delete_remote_backup(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"删除远端备份失败: {exc}") from exc

    @app.get("/v1/admin/backup/snapshots", dependencies=[Depends(_require_admin)])
    async def admin_list_snapshots(request: Request) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        items = await bm.list_local_snapshots()
        return {"total": len(items), "items": items}

    @app.post("/v1/admin/backup/snapshots", dependencies=[Depends(_require_admin)])
    async def admin_create_snapshot(
        request: Request, payload: LocalSnapshotCreateBody | None = None
    ) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        label = payload.label if payload else "manual"
        return await bm.create_local_snapshot(label=label)

    @app.post("/v1/admin/backup/snapshots/restore", dependencies=[Depends(_require_admin)])
    async def admin_restore_snapshot(
        payload: BackupTargetBody, request: Request
    ) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        try:
            return await bm.restore_local_snapshot(payload.filename)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/admin/backup/snapshots/{filename}", dependencies=[Depends(_require_admin)])
    async def admin_delete_snapshot(filename: str, request: Request) -> dict[str, Any]:
        bm: BackupManager = request.app.state.backup_manager
        try:
            return await bm.delete_local_snapshot(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


app = create_app()
