"""Account lifecycle manager, auto-refresh scheduler, and downstream sync."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from .client import ST2ATClient
from .errors import (
    ExpiredAccessTokenError,
    RateLimitedError,
    ST2ATError,
    SessionRefreshError,
    SessionRejectedError,
)
from .login import login_with_password_totp
from .proxy_manager import ProxyManager
from .store import AccountStore, utc_now_iso
from .token import extract_claims


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int, *, low: int = 1, high: int = 100000) -> int:
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def parse_import_line(line: str) -> dict[str, str] | None:
    """Parse lines like:
    - email----password----totp_secret
    - email----password----totp_secret----session_token
    - email----password----totp_secret----session_token----workspace_id
    """
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None
    parts = [p.strip() for p in raw.split("----")]
    if len(parts) < 3:
        return None
    email = parts[0].lower()
    if "@" not in email:
        return None
    return {
        "email": email,
        "password": parts[1],
        "totp_secret": parts[2],
        "session_token": parts[3] if len(parts) >= 4 else "",
        "workspace_id": parts[4] if len(parts) >= 5 else "",
    }


class AccountManager:
    """Coordinates SQLite storage, automatic proxy assignment, refresh, login, and sync."""

    def __init__(
        self,
        *,
        store: AccountStore,
        client: ST2ATClient,
        proxy_manager: ProxyManager,
        on_data_changed: Any | None = None,
        local_sync_handler: Any | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self.proxy_manager = proxy_manager
        self._on_data_changed = on_data_changed
        self._local_sync_handler = local_sync_handler

        self._scheduler_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_scan_at: str = ""
        self._next_scan_at: str = ""
        self._scheduler_running: bool = False
        self._account_locks: dict[int, asyncio.Lock] = {}
        self._jobs: dict[str, dict[str, Any]] = {}

    def _lock_for(self, account_id: int) -> asyncio.Lock:
        lock = self._account_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._account_locks[account_id] = lock
        return lock

    def _notify_changed(self) -> None:
        if self._on_data_changed is not None:
            try:
                self._on_data_changed()
            except Exception:
                pass

    # ── Background Auto-Refresh Scheduler ─────────────────────────────────

    def start_scheduler(self) -> None:
        if self._scheduler_task is not None and not self._scheduler_task.done():
            return
        self._stop_event.clear()
        self._scheduler_running = True
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def stop_scheduler(self) -> None:
        self._stop_event.set()
        self._scheduler_running = False
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
            self._scheduler_task = None

    def scheduler_status(self) -> dict[str, Any]:
        cfg = self.store.get_settings()
        return {
            "enabled": _as_bool(cfg.get("auto_refresh_enabled"), True),
            "running": self._scheduler_running,
            "interval_sec": _as_int(cfg.get("refresh_check_interval_sec"), 300, low=30, high=86400),
            "refresh_before_min": _as_int(cfg.get("refresh_before_expiry_min"), 7200, low=5, high=43200),
            "concurrency": _as_int(cfg.get("batch_concurrency"), 5, low=1, high=16),
            "dedicated_proxies": self.proxy_manager.dedicated_count(),
            "last_scan_at": self._last_scan_at,
            "next_scan_at": self._next_scan_at,
        }

    async def _scheduler_loop(self) -> None:
        # Brief initial delay so startup finishes cleanly
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            cfg = self.store.get_settings()
            interval = _as_int(cfg.get("refresh_check_interval_sec"), 300, low=30, high=86400)
            enabled = _as_bool(cfg.get("auto_refresh_enabled"), True)
            refresh_before = _as_int(cfg.get("refresh_before_expiry_min"), 7200, low=5, high=43200)
            concurrency = _as_int(cfg.get("batch_concurrency"), 5, low=1, high=16)

            self._last_scan_at = utc_now_iso()
            self._next_scan_at = (
                datetime.now(timezone.utc) + timedelta(seconds=interval)
            ).isoformat()

            if enabled:
                try:
                    due = self.store.accounts_due_for_refresh(refresh_before)
                    if due:
                        self.store.add_log(
                            action="auto_refresh",
                            status="info",
                            message=f"定时巡检发现 {len(due)} 个账号需要刷新/登录（并发 {concurrency}）",
                        )
                        sem = asyncio.Semaphore(concurrency)

                        async def _process_due(acc: dict[str, Any]) -> None:
                            if self._stop_event.is_set():
                                return
                            async with sem:
                                if self._stop_event.is_set():
                                    return
                                try:
                                    if acc["has_session_token"]:
                                        await self.refresh_account(acc["id"], source="auto_refresh")
                                    elif acc["has_credentials"]:
                                        await self.login_account(acc["id"], source="auto_refresh")
                                except Exception as exc:
                                    self.store.add_log(
                                        action="auto_refresh",
                                        status="error",
                                        account_id=acc["id"],
                                        email=acc["email"],
                                        message=f"自动刷新异常: {exc}",
                                    )

                        await asyncio.gather(*(_process_due(acc) for acc in due))
                except Exception as exc:
                    self.store.add_log(
                        action="auto_refresh",
                        status="error",
                        message=f"定时巡检异常: {exc}",
                    )

            # Sleep until next interval (wake up early on stop)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(interval))
            except asyncio.TimeoutError:
                continue

    # ── Proxy Assignment Helpers ──────────────────────────────────────────

    async def ensure_assigned_node(
        self,
        account: dict[str, Any],
        *,
        exclude: set[str] | None = None,
        force_new: bool = False,
    ) -> str | None:
        if account.get("custom_proxy"):
            return None
        cfg = self.store.get_settings()
        strategy = cfg.get("proxy_strategy") or "least_used"
        counts = self.store.node_assignment_counts()
        preferred = None if force_new else (account.get("assigned_node") or None)
        node = await self.proxy_manager.pick_node(
            assignment_counts=counts,
            exclude=exclude,
            strategy=strategy,
            preferred=preferred,
        )
        if node and node != account.get("assigned_node"):
            self.store.update_account(account["id"], {"assigned_node": node})
            self.store.add_log(
                action="proxy_assign",
                status="info",
                account_id=account["id"],
                email=account["email"],
                proxy_used=node,
                message=f"自动分配代理节点: {node}",
            )
        return node

    async def rebalance_proxies(self) -> dict[str, Any]:
        cfg = self.store.get_settings()
        strategy = cfg.get("proxy_strategy") or "least_used"
        accounts = self.store.list_accounts()
        # Reset counts so rebalance spreads evenly from scratch
        virtual_counts: dict[str, int] = {}
        assigned = 0
        skipped_custom = 0

        for acc in accounts:
            if acc.get("custom_proxy"):
                skipped_custom += 1
                continue
            node = await self.proxy_manager.pick_node(
                assignment_counts=virtual_counts,
                strategy=strategy,
                preferred=None,
            )
            if node:
                self.store.update_account(acc["id"], {"assigned_node": node})
                virtual_counts[node] = virtual_counts.get(node, 0) + 1
                assigned += 1

        self.store.add_log(
            action="proxy_assign",
            status="ok",
            message=f"均衡重分配完成：更新 {assigned} 个账号，跳过 {skipped_custom} 个自定义代理账号",
        )
        return {
            "ok": True,
            "assigned": assigned,
            "skipped_custom": skipped_custom,
            "distribution": virtual_counts,
        }

    # ── Downstream Sync (gptGrok2api / chatgpt2api) ───────────────────────

    @staticmethod
    def build_session_json_payload(acc: dict[str, Any]) -> dict[str, Any]:
        """Build a full gptGrok2api-compatible session_json payload for an account."""
        payload: dict[str, Any] = {}
        raw_sj = str(acc.get("session_json") or "").strip()
        if raw_sj:
            try:
                parsed = json.loads(raw_sj)
                if isinstance(parsed, dict):
                    payload = dict(parsed)
            except Exception:
                payload = {}

        access_token = str(acc.get("access_token") or "").strip()
        session_token = str(acc.get("session_token") or "").strip()
        claims = extract_claims(access_token) if access_token else None
        email = str(acc.get("email") or (claims.email if claims else "") or "").strip().lower()
        user_id = str(
            (payload.get("user") or {}).get("id")
            if isinstance(payload.get("user"), dict)
            else ""
        ) or str((claims.user_id if claims else "") or "")
        account_id = str(acc.get("account_id") or (claims.account_id if claims else "") or "")
        plan_type = str(acc.get("plan_type") or (claims.plan_type if claims else "") or "free")
        expires = str(payload.get("expires") or acc.get("expires_at") or "")

        if not isinstance(payload.get("user"), dict):
            payload["user"] = {}
        if email and not payload["user"].get("email"):
            payload["user"]["email"] = email
        if user_id and not payload["user"].get("id"):
            payload["user"]["id"] = user_id

        if not isinstance(payload.get("account"), dict):
            payload["account"] = {}
        if account_id and not payload["account"].get("id"):
            payload["account"]["id"] = account_id
        if plan_type and not payload["account"].get("planType"):
            payload["account"]["planType"] = plan_type

        if access_token:
            payload["accessToken"] = access_token
            payload["access_token"] = access_token
        if session_token:
            payload["sessionToken"] = session_token
            payload["session_token"] = session_token
        if expires:
            payload["expires"] = expires
        if email:
            payload["email"] = email
        if user_id:
            payload["user_id"] = user_id

        payload["type"] = str(payload.get("type") or plan_type or "free")
        payload["source_type"] = "session_json"
        return payload

    def _sync_account_sync(self, acc: dict[str, Any]) -> tuple[bool, str]:
        cfg = self.store.get_settings()
        payload = self.build_session_json_payload(acc)
        notes: list[str] = []
        any_ok = False

        if self._local_sync_handler is not None:
            ok_local, msg_local = self._local_sync_handler(payload)
            if ok_local:
                any_ok = True
                notes.append(msg_local)
            else:
                notes.append(f"本地号池同步失败: {msg_local}")

        url = (cfg.get("grok_api_url") or os.getenv("ST2AT_GROK_API_URL", "")).strip()
        token = (cfg.get("grok_api_token") or os.getenv("ST2AT_GROK_API_TOKEN", "")).strip()
        if url:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            resp = requests.post(
                url,
                headers=headers,
                json={
                    "accounts": [payload],
                    "tokens": [],
                    "refresh": True,
                    "return_items": False,
                },
                timeout=30.0,
            )
            if not resp.ok:
                notes.append(f"外部同步失败 HTTP {resp.status_code}")
            else:
                data = resp.json() if resp.content else {}
                if data.get("added") or data.get("skipped") or data.get("ok") or resp.status_code == 200:
                    any_ok = True
                    notes.append(
                        f"外部同步成功 (added={data.get('added', 0)}, refreshed={data.get('refreshed', 0)})"
                    )
                else:
                    notes.append(str(data.get("error") or data)[:120])

        if not notes:
            return False, "未配置同步目标"
        return any_ok, " | ".join(notes)

    async def sync_account(self, account_id: int) -> dict[str, Any]:
        acc = self.store.get_account(account_id)
        if not acc:
            return {"ok": False, "error": "账号不存在"}
        # If no full session_json yet but we have ST, do a quick ST->AT refresh first to grab authentic session_json
        if not acc.get("session_json") and acc.get("session_token"):
            ref = await self.refresh_account(account_id, source="refresh", allow_relogin=False)
            if ref.get("ok"):
                return {"ok": True, "message": "已通过 ST 获取完整 session_json 并同步入池", "account": ref.get("account")}
            acc = self.store.get_account(account_id) or acc
        if not acc.get("access_token"):
            return {"ok": False, "error": "该账号暂无 Access Token"}
        try:
            ok, msg = await asyncio.to_thread(self._sync_account_sync, acc)
            if ok:
                self.store.update_account(account_id, {"synced_to_downstream": True})
            self.store.add_log(
                action="sync",
                status="ok" if ok else "error",
                account_id=account_id,
                email=acc["email"],
                message=msg,
            )
            return {"ok": ok, "message": msg, "account": self.store.get_account(account_id)}
        except Exception as exc:
            err = f"下游同步异常: {exc}"
            self.store.add_log(
                action="sync",
                status="error",
                account_id=account_id,
                email=acc["email"],
                message=err,
            )
            return {"ok": False, "error": err}

    # ── Core Login & Refresh with Auto Proxy Assignment & Failover ────────

    async def login_account(
        self,
        account_id: int,
        *,
        source: str = "login",
    ) -> dict[str, Any]:
        async with self._lock_for(account_id):
            acc = self.store.get_account(account_id)
            if not acc:
                return {"ok": False, "error": "账号不存在"}
            if not acc.get("password") or not acc.get("totp_secret"):
                err = "缺少密码或 TOTP 密钥，无法登录"
                self.store.update_account(account_id, {"status": "error", "last_error": err})
                return {"ok": False, "error": err}

            cfg = self.store.get_settings()
            max_retries = _as_int(cfg.get("max_proxy_retries"), 3, low=1, high=10)
            auto_sync = _as_bool(cfg.get("auto_sync_grok"), True)
            self.store.update_account(account_id, {"status": "refreshing", "last_error": ""})

            tried_nodes: set[str] = set()
            last_error = "登录失败"
            used_proxy_label = ""
            attempts = 1 if acc.get("custom_proxy") else max_retries

            for attempt in range(attempts):
                custom_proxy = acc.get("custom_proxy") or ""
                node_name: str | None = None
                proxy_url: str | None = None

                dedicated_label: str | None = None
                if custom_proxy:
                    proxy_url = custom_proxy
                    used_proxy_label = f"custom:{custom_proxy[:40]}"
                else:
                    dedicated = self.proxy_manager.acquire_dedicated_proxy(exclude=tried_nodes)
                    if dedicated:
                        dedicated_label, proxy_url = dedicated
                        tried_nodes.add(dedicated_label)
                        used_proxy_label = f"pool:{dedicated_label}"
                    else:
                        node_name = await self.ensure_assigned_node(
                            acc,
                            exclude=tried_nodes,
                            force_new=(attempt > 0),
                        )
                        if node_name:
                            tried_nodes.add(node_name)
                            used_proxy_label = node_name
                            proxy_url = self.proxy_manager.proxy_url
                        else:
                            proxy_url = self.client.proxy or self.proxy_manager.proxy_url or None
                            used_proxy_label = proxy_url or "direct"

                try:
                    try:
                        if node_name:
                            async with self.proxy_manager.switch_lock:
                                await asyncio.to_thread(
                                    self.proxy_manager.activate_node_sync, node_name
                                )
                                result = await asyncio.to_thread(
                                    login_with_password_totp,
                                    acc["email"],
                                    password=acc["password"],
                                    totp_secret=acc["totp_secret"],
                                    proxy=proxy_url,
                                    region=acc.get("proxy_region") or "JP",
                                    workspace_id=acc.get("workspace_id") or "",
                                )
                        else:
                            result = await asyncio.to_thread(
                                login_with_password_totp,
                                acc["email"],
                                password=acc["password"],
                                totp_secret=acc["totp_secret"],
                                proxy=proxy_url,
                                region=acc.get("proxy_region") or "JP",
                                workspace_id=acc.get("workspace_id") or "",
                            )
                    finally:
                        if dedicated_label:
                            self.proxy_manager.release_dedicated_proxy(dedicated_label)

                    active_node_key = dedicated_label or node_name

                    if result.ok and result.access_token:
                        if active_node_key:
                            self.proxy_manager.mark_success(active_node_key)
                        claims = extract_claims(result.access_token)
                        now = utc_now_iso()
                        exp_iso = (
                            result.expires_at.isoformat()
                            if result.expires_at
                            else (claims.expires_at.isoformat() if claims.expires_at else "")
                        )
                        update_data: dict[str, Any] = {
                            "access_token": result.access_token,
                            "account_id": result.account_id or claims.account_id or "",
                            "plan_type": claims.plan_type or "",
                            "expires_at": exp_iso,
                            "status": "active",
                            "last_error": "",
                            "last_login_at": now,
                            "last_refresh_at": now,
                        }
                        if result.session_token:
                            update_data["session_token"] = result.session_token
                        if result.session_json:
                            sj = dict(result.session_json)
                            sj.setdefault("accessToken", result.access_token)
                            if result.session_token:
                                sj.setdefault("sessionToken", result.session_token)
                            update_data["session_json"] = json.dumps(sj, ensure_ascii=False)
                        if node_name:
                            update_data["assigned_node"] = node_name
                        self.store.update_account(account_id, update_data)
                        self._notify_changed()

                        sync_note = ""
                        if auto_sync:
                            sync_res = await self.sync_account(account_id)
                            sync_note = (
                                " | 已同步下游" if sync_res.get("ok") else f" | 下游未同步: {sync_res.get('error') or sync_res.get('message')}"
                            )

                        self.store.add_log(
                            action=source,
                            status="ok",
                            account_id=account_id,
                            email=acc["email"],
                            proxy_used=used_proxy_label,
                            message=f"登录成功，AT 长度 {len(result.access_token)}，过期 {exp_iso or '未知'}{sync_note}",
                        )
                        return {
                            "ok": True,
                            "proxy_used": used_proxy_label,
                            "account": self.store.get_account(account_id),
                        }

                    last_error = result.error or "登录返回空 Token"
                    # Credentials errors should not burn proxy nodes
                    lower_err = last_error.lower()
                    if any(k in lower_err for k in ("invalid", "password", "totp", "wrong", "incorrect")):
                        break
                    if active_node_key:
                        self.proxy_manager.mark_failed(active_node_key)
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    if dedicated_label or node_name:
                        self.proxy_manager.mark_failed(dedicated_label or node_name)

            self.store.update_account(
                account_id,
                {"status": "error", "last_error": last_error[:500]},
            )
            self.store.add_log(
                action=source,
                status="error",
                account_id=account_id,
                email=acc["email"],
                proxy_used=used_proxy_label,
                message=f"登录失败: {last_error}",
            )
            return {
                "ok": False,
                "error": last_error,
                "account": self.store.get_account(account_id),
            }

    async def refresh_account(
        self,
        account_id: int,
        *,
        source: str = "refresh",
        allow_relogin: bool | None = None,
    ) -> dict[str, Any]:
        acc = self.store.get_account(account_id)
        if not acc:
            return {"ok": False, "error": "账号不存在"}

        cfg = self.store.get_settings()
        should_relogin = (
            _as_bool(cfg.get("fallback_relogin"), True)
            if allow_relogin is None
            else allow_relogin
        )

        # If no ST yet, go straight to login if credentials exist
        if not acc.get("session_token"):
            if should_relogin and acc.get("has_credentials"):
                return await self.login_account(account_id, source=source)
            err = "暂无 session_token，且无完整账密"
            self.store.update_account(account_id, {"status": "error", "last_error": err})
            return {"ok": False, "error": err}

        need_relogin = False
        last_error = ""

        async with self._lock_for(account_id):
            acc = self.store.get_account(account_id)
            if not acc:
                return {"ok": False, "error": "账号不存在"}
            max_retries = _as_int(cfg.get("max_proxy_retries"), 3, low=1, high=10)
            auto_sync = _as_bool(cfg.get("auto_sync_grok"), True)
            self.store.update_account(account_id, {"status": "refreshing", "last_error": ""})

            tried_nodes: set[str] = set()
            used_proxy_label = ""
            attempts = 1 if acc.get("custom_proxy") else max_retries

            for attempt in range(attempts):
                custom_proxy = acc.get("custom_proxy") or ""
                node_name: str | None = None
                proxy_url: str | None = None

                dedicated_label: str | None = None
                if custom_proxy:
                    proxy_url = custom_proxy
                    used_proxy_label = f"custom:{custom_proxy[:40]}"
                else:
                    dedicated = self.proxy_manager.acquire_dedicated_proxy(exclude=tried_nodes)
                    if dedicated:
                        dedicated_label, proxy_url = dedicated
                        tried_nodes.add(dedicated_label)
                        used_proxy_label = f"pool:{dedicated_label}"
                    else:
                        node_name = await self.ensure_assigned_node(
                            acc,
                            exclude=tried_nodes,
                            force_new=(attempt > 0),
                        )
                        if node_name:
                            tried_nodes.add(node_name)
                            used_proxy_label = node_name
                            proxy_url = self.proxy_manager.proxy_url
                        else:
                            proxy_url = self.client.proxy or self.proxy_manager.proxy_url or None
                            used_proxy_label = proxy_url or "direct"

                try:
                    try:
                        if node_name:
                            async with self.proxy_manager.switch_lock:
                                await asyncio.to_thread(
                                    self.proxy_manager.activate_node_sync, node_name
                                )
                                result = await self.client.refresh(
                                    acc["session_token"],
                                    workspace_id=acc.get("workspace_id") or None,
                                    proxy=proxy_url,
                                    proxy_region=acc.get("proxy_region") or None,
                                )
                        else:
                            result = await self.client.refresh(
                                acc["session_token"],
                                workspace_id=acc.get("workspace_id") or None,
                                proxy=proxy_url,
                                proxy_region=acc.get("proxy_region") or None,
                            )
                    finally:
                        if dedicated_label:
                            self.proxy_manager.release_dedicated_proxy(dedicated_label)

                    active_node_key = dedicated_label or node_name
                    if active_node_key:
                        self.proxy_manager.mark_success(active_node_key)

                    now = utc_now_iso()
                    exp_iso = (
                        result.claims.expires_at.isoformat()
                        if result.claims.expires_at
                        else ""
                    )
                    update_data: dict[str, Any] = {
                        "access_token": result.access_token,
                        "id_token": result.id_token or acc.get("id_token") or "",
                        "account_id": result.claims.account_id or acc.get("account_id") or "",
                        "plan_type": result.claims.plan_type or acc.get("plan_type") or "",
                        "expires_at": exp_iso,
                        "status": "active",
                        "last_error": "",
                        "last_refresh_at": now,
                    }
                    if result.session_token:
                        update_data["session_token"] = result.session_token
                    if result.session_json:
                        sj = dict(result.session_json)
                        sj.setdefault("accessToken", result.access_token)
                        sj.setdefault("sessionToken", result.session_token or acc.get("session_token") or "")
                        update_data["session_json"] = json.dumps(sj, ensure_ascii=False)
                    if node_name:
                        update_data["assigned_node"] = node_name
                    self.store.update_account(account_id, update_data)
                    self._notify_changed()

                    sync_note = ""
                    if auto_sync:
                        sync_res = await self.sync_account(account_id)
                        sync_note = (
                            " | 已同步下游" if sync_res.get("ok") else f" | 下游未同步: {sync_res.get('error') or sync_res.get('message')}"
                        )

                    self.store.add_log(
                        action=source,
                        status="ok",
                        account_id=account_id,
                        email=acc["email"],
                        proxy_used=used_proxy_label,
                        message=f"ST 刷新 AT 成功，过期 {exp_iso or '未知'}{sync_note}",
                    )
                    return {
                        "ok": True,
                        "mode": "refresh",
                        "proxy_used": used_proxy_label,
                        "account": self.store.get_account(account_id),
                    }
                except (SessionRefreshError, ExpiredAccessTokenError) as exc:
                    last_error = exc.message
                    need_relogin = True
                    break
                except SessionRejectedError as exc:
                    # 403 could be Cloudflare on bad IP OR invalid ST; try rotating proxy once, then relogin
                    last_error = exc.message
                    if "401" in exc.message:
                        need_relogin = True
                        break
                    if dedicated_label or node_name:
                        self.proxy_manager.mark_failed(dedicated_label or node_name)
                    if attempt == attempts - 1:
                        need_relogin = True
                except (RateLimitedError, ST2ATError) as exc:
                    last_error = exc.message
                    if dedicated_label or node_name:
                        self.proxy_manager.mark_failed(dedicated_label or node_name)
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    if dedicated_label or node_name:
                        self.proxy_manager.mark_failed(dedicated_label or node_name)

            if not (need_relogin and should_relogin and acc.get("has_credentials")):
                self.store.update_account(
                    account_id,
                    {"status": "error", "last_error": last_error[:500]},
                )
                self.store.add_log(
                    action=source,
                    status="error",
                    account_id=account_id,
                    email=acc["email"],
                    proxy_used=used_proxy_label,
                    message=f"刷新失败: {last_error}",
                )
                return {
                    "ok": False,
                    "error": last_error,
                    "account": self.store.get_account(account_id),
                }

        # Released per-account lock; now fallback to password + TOTP relogin
        self.store.add_log(
            action="relogin",
            status="info",
            account_id=account_id,
            email=acc["email"],
            message=f"ST 失效 ({last_error})，自动降级为密码+TOTP 重登",
        )
        res = await self.login_account(account_id, source="relogin")
        res["mode"] = "relogin"
        return res

    # ── Batch Background Jobs ─────────────────────────────────────────────

    def create_batch_job(self, kind: str, account_ids: list[int]) -> dict[str, Any]:
        cfg = self.store.get_settings()
        concurrency = _as_int(cfg.get("batch_concurrency"), 5, low=1, high=16)
        job_id = secrets.token_hex(6)
        job = {
            "id": job_id,
            "kind": kind,
            "status": "running",
            "concurrency": concurrency,
            "total": len(account_ids),
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "active_emails": [],
            "current_email": "",
            "results": [],
            "started_at": utc_now_iso(),
            "finished_at": "",
        }
        self._jobs[job_id] = job
        # Keep only latest 20 jobs in memory
        if len(self._jobs) > 20:
            oldest = next(iter(self._jobs))
            self._jobs.pop(oldest, None)

        asyncio.create_task(self._run_batch_job(job_id, kind, account_ids, concurrency))
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self._jobs.get(job_id)

    async def _run_batch_job(
        self, job_id: str, kind: str, account_ids: list[int], concurrency: int = 5
    ) -> None:
        job = self._jobs[job_id]
        sem = asyncio.Semaphore(max(1, concurrency))
        active: list[str] = []

        def _sync_current_label() -> None:
            job["active_emails"] = list(active)
            if not active:
                job["current_email"] = ""
            elif len(active) == 1:
                job["current_email"] = active[0]
            else:
                job["current_email"] = f"{active[0]} 等 {len(active)} 个并行中"

        async def _worker(aid: int) -> None:
            acc = self.store.get_account(aid)
            if not acc:
                job["done"] += 1
                return
            email = acc["email"]
            async with sem:
                active.append(email)
                _sync_current_label()
                try:
                    if kind == "login":
                        res = await self.login_account(aid, source="batch_login")
                    else:
                        res = await self.refresh_account(aid, source="batch_refresh")
                    ok = bool(res.get("ok"))
                    if ok:
                        job["succeeded"] += 1
                    else:
                        job["failed"] += 1
                    job["results"].append(
                        {
                            "id": aid,
                            "email": email,
                            "ok": ok,
                            "mode": res.get("mode", kind),
                            "proxy_used": res.get("proxy_used", ""),
                            "error": res.get("error", ""),
                        }
                    )
                except Exception as exc:
                    job["failed"] += 1
                    job["results"].append(
                        {
                            "id": aid,
                            "email": email,
                            "ok": False,
                            "error": str(exc),
                        }
                    )
                finally:
                    if email in active:
                        active.remove(email)
                    job["done"] += 1
                    _sync_current_label()

        await asyncio.gather(*(_worker(aid) for aid in account_ids))
        job["active_emails"] = []
        job["current_email"] = ""
        job["status"] = "completed"
        job["finished_at"] = utc_now_iso()

    # ── Import from legacy ChatGPT-Account-Pool ───────────────────────────

    def _fetch_pool_accounts_sync(self) -> list[dict[str, Any]]:
        pool_url = os.getenv(
            "ST2AT_POOL_API_URL", "http://chatgpt-account-pool-app:8000"
        ).rstrip("/")
        pool_password = os.getenv("ST2AT_POOL_PASSWORD", "").strip()
        if not pool_password:
            raise ValueError("未配置 ST2AT_POOL_PASSWORD")
        login_resp = requests.post(
            f"{pool_url}/api/auth/login",
            json={"password": pool_password},
            timeout=10.0,
        )
        login_resp.raise_for_status()
        token = login_resp.json().get("token")
        if not token:
            raise ValueError("旧号池登录失败，未获取 token")
        headers = {"Authorization": f"Bearer {token}"}
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            list_resp = requests.get(
                f"{pool_url}/api/accounts?platform=chatgpt&page={page}&page_size=100",
                headers=headers,
                timeout=15.0,
            )
            list_resp.raise_for_status()
            payload = list_resp.json()
            batch = payload.get("items") or []
            items.extend(batch)
            total = int(payload.get("total") or len(items))
            if not batch or len(items) >= total:
                break
            page += 1
        enriched: list[dict[str, Any]] = []
        for item in items:
            acc_id = item.get("id")
            detail = {}
            if acc_id is not None:
                try:
                    d_resp = requests.get(
                        f"{pool_url}/api/accounts/{acc_id}",
                        headers=headers,
                        timeout=10.0,
                    )
                    if d_resp.ok:
                        detail = d_resp.json()
                except Exception:
                    pass
            enriched.append({**item, **detail})
        return enriched

    async def import_from_legacy_pool(self) -> dict[str, Any]:
        items = await asyncio.to_thread(self._fetch_pool_accounts_sync)
        created = 0
        updated = 0
        for item in items:
            email = str(item.get("email") or "").strip().lower()
            if not email or "@" not in email:
                continue
            primary_token = str(item.get("primary_token") or "").strip()
            claims = extract_claims(primary_token) if primary_token else None
            exp_iso = (
                claims.expires_at.isoformat()
                if claims and claims.expires_at
                else str(item.get("at_expires_at") or "")
            )
            acc, is_new = self.store.upsert_account(
                email=email,
                password=str(item.get("password") or ""),
                totp_secret=str(item.get("totp_secret") or ""),
                access_token=primary_token,
                account_id=(claims.account_id if claims else "") or "",
                plan_type=(claims.plan_type if claims else "") or str(item.get("plan_name") or ""),
                expires_at=exp_iso,
            )
            await self.ensure_assigned_node(acc)
            if is_new:
                created += 1
            else:
                updated += 1

        self.store.add_log(
            action="import",
            status="ok",
            message=f"从旧号池导入完成：新增 {created} 个，更新 {updated} 个",
        )
        if created or updated:
            self._notify_changed()
        return {"ok": True, "fetched": len(items), "created": created, "updated": updated}
