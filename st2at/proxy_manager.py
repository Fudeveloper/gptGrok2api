"""Automatic proxy node discovery, health tracking, and assignment via Mihomo."""

from __future__ import annotations

import asyncio
import time
import threading
from typing import Any, Callable
from urllib.parse import quote

import requests

_IGNORED_TYPES = {
    "Direct",
    "Reject",
    "RejectDrop",
    "Compatible",
    "Pass",
    "Selector",
    "URLTest",
    "Fallback",
    "LoadBalance",
    "Relay",
}

_NON_PROXY_KEYWORDS = (
    "剩余流量",
    "套餐到期",
    "到期时间",
    "官网",
    "网址",
    "重置",
    "过期",
    "traffic",
    "expire",
)


def _is_usable_node(name: str, info: dict[str, Any]) -> bool:
    if not name or name.lower() in {"auto", "direct", "reject", "global"}:
        return False
    node_type = str(info.get("type") or "")
    if node_type in _IGNORED_TYPES:
        return False
    lowered = name.lower()
    if any(kw in lowered for kw in _NON_PROXY_KEYWORDS):
        return False
    return True


def _latest_delay(info: dict[str, Any]) -> int | None:
    history = info.get("history")
    if isinstance(history, list) and history:
        for entry in reversed(history):
            if isinstance(entry, dict):
                delay = entry.get("delay")
                if isinstance(delay, (int, float)) and delay > 0:
                    return int(delay)
    return None


class ProxyManager:
    """Manages Mihomo proxy nodes, automatic balanced allocation, and failover."""

    def __init__(
        self,
        *,
        controller_url: str = "http://mihomo:9090",
        proxy_url: str = "http://mihomo:7890",
        group: str = "REGISTER-ALL",
        secret: str = "",
        cooldown_seconds: int = 600,
        dedicated_proxy_provider: Callable[[], list[dict[str, str]]] | None = None,
    ) -> None:
        self.controller_url = controller_url.rstrip("/")
        self.proxy_url = proxy_url.strip()
        self.group = group.strip() or "REGISTER-ALL"
        self.secret = secret.strip()
        self.cooldown_seconds = cooldown_seconds
        self._dedicated_proxy_provider = dedicated_proxy_provider
        self._switch_lock = asyncio.Lock()
        self._dedicated_lock = threading.Lock()
        self._dedicated_inflight: dict[str, int] = {}
        self._dedicated_rr = 0
        self._cooldowns: dict[str, float] = {}
        self._rr_cursor = 0
        self._nodes_cache: tuple[float, dict[str, Any]] | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        return headers

    def _req(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> Any:
        url = f"{self.controller_url}{path}"
        resp = requests.request(
            method,
            url,
            headers=self._headers(),
            json=json_body,
            params=params,
            timeout=timeout,
        )
        resp.raise_for_status()
        if not resp.content:
            return {}
        return resp.json()

    def is_cooling_down(self, node_name: str) -> bool:
        until = self._cooldowns.get(node_name)
        if not until:
            return False
        if time.time() >= until:
            self._cooldowns.pop(node_name, None)
            return False
        return True

    def cooldown_remaining(self, node_name: str) -> int:
        until = self._cooldowns.get(node_name)
        if not until:
            return 0
        rem = int(until - time.time())
        if rem <= 0:
            self._cooldowns.pop(node_name, None)
            return 0
        return rem

    def mark_failed(self, node_name: str) -> None:
        if node_name:
            self._cooldowns[node_name] = time.time() + self.cooldown_seconds

    def mark_success(self, node_name: str) -> None:
        if node_name:
            self._cooldowns.pop(node_name, None)

    def clear_cooldowns(self) -> None:
        self._cooldowns.clear()

    def list_dedicated_proxies(self) -> list[dict[str, str]]:
        if self._dedicated_proxy_provider is None:
            return []
        try:
            items = self._dedicated_proxy_provider() or []
        except Exception:
            return []
        out: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            name = str(item.get("name") or url).strip()
            out.append({"name": name, "url": url})
        return out

    def dedicated_count(self) -> int:
        return len(self.list_dedicated_proxies())

    def acquire_dedicated_proxy(
        self,
        *,
        exclude: set[str] | None = None,
    ) -> tuple[str, str] | None:
        """Pick an independent proxy port (least-inflight + round-robin) for lock-free concurrent tasks."""
        items = self.list_dedicated_proxies()
        if not items:
            return None
        excluded = exclude or set()
        with self._dedicated_lock:
            pool = [
                it for it in items
                if it["name"] not in excluded and not self.is_cooling_down(it["name"])
            ]
            if not pool:
                pool = [it for it in items if it["name"] not in excluded]
            if not pool:
                return None
            # Rotate starting order so ties spread evenly across all dedicated ports
            n = len(pool)
            start = self._dedicated_rr % n
            rotated = pool[start:] + pool[:start]
            chosen = min(rotated, key=lambda it: self._dedicated_inflight.get(it["name"], 0))
            self._dedicated_rr += 1
            self._dedicated_inflight[chosen["name"]] = self._dedicated_inflight.get(chosen["name"], 0) + 1
            return chosen["name"], chosen["url"]

    def release_dedicated_proxy(self, name: str | None) -> None:
        if not name:
            return
        with self._dedicated_lock:
            cur = self._dedicated_inflight.get(name, 0)
            if cur <= 1:
                self._dedicated_inflight.pop(name, None)
            else:
                self._dedicated_inflight[name] = cur - 1

        self._nodes_cache = None

    def list_nodes_sync(self, assignment_counts: dict[str, int] | None = None) -> dict[str, Any]:
        counts = assignment_counts or {}
        try:
            now_ts = time.time()
            if self._nodes_cache and now_ts - self._nodes_cache[0] < 5.0:
                all_data = self._nodes_cache[1]
            else:
                all_data = self._req("GET", "/proxies", timeout=4.0).get("proxies") or {}
                self._nodes_cache = (now_ts, all_data)
            group_info = all_data.get(self.group) or {}
            selected = str(group_info.get("now") or "")
            candidates = group_info.get("all") or list(all_data.keys())

            nodes: list[dict[str, Any]] = []
            for name in candidates:
                info = all_data.get(name)
                if not isinstance(info, dict):
                    continue
                if not _is_usable_node(name, info):
                    continue
                delay = _latest_delay(info)
                alive = bool(info.get("alive", delay is not None))
                cd_rem = self.cooldown_remaining(name)
                nodes.append(
                    {
                        "name": name,
                        "type": str(info.get("type") or ""),
                        "alive": alive,
                        "delay": delay,
                        "selected": name == selected,
                        "cooling_down": cd_rem > 0,
                        "cooldown_remaining": cd_rem,
                        "assigned_count": counts.get(name, 0),
                    }
                )

            # Sort: healthy & non-cooling first, then lowest delay
            nodes.sort(
                key=lambda n: (
                    1 if n["cooling_down"] else 0,
                    0 if n["alive"] else 1,
                    n["delay"] if n["delay"] is not None else 99999,
                    n["name"],
                )
            )
            return {
                "available": True,
                "controller_url": self.controller_url,
                "proxy_url": self.proxy_url,
                "group": self.group,
                "selected": selected,
                "total": len(nodes),
                "healthy": sum(1 for n in nodes if n["alive"] and not n["cooling_down"]),
                "nodes": nodes,
                "error": "",
            }
        except Exception as exc:
            return {
                "available": False,
                "controller_url": self.controller_url,
                "proxy_url": self.proxy_url,
                "group": self.group,
                "selected": "",
                "total": 0,
                "healthy": 0,
                "nodes": [],
                "error": str(exc),
            }

    async def list_nodes(self, assignment_counts: dict[str, int] | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(self.list_nodes_sync, assignment_counts)

    def test_group_delays_sync(
        self,
        *,
        test_url: str = "https://www.gstatic.com/generate_204",
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        encoded = quote(self.group, safe="")
        data = self._req(
            "GET",
            f"/group/{encoded}/delay",
            params={"url": test_url, "timeout": timeout_ms},
            timeout=max(15.0, timeout_ms / 1000.0 + 10.0),
        )
        # Clear cooldown for nodes that pass delay test
        if isinstance(data, dict):
            for name, delay in data.items():
                if isinstance(delay, (int, float)) and delay > 0:
                    self._cooldowns.pop(name, None)
        self._nodes_cache = None
        return data if isinstance(data, dict) else {}

    async def test_group_delays(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.test_group_delays_sync)

    def activate_node_sync(self, node_name: str) -> str:
        encoded = quote(self.group, safe="")
        self._req(
            "PUT",
            f"/proxies/{encoded}",
            json_body={"name": node_name},
            timeout=5.0,
        )
        self._nodes_cache = None
        return self.proxy_url

    async def activate_node(self, node_name: str) -> str:
        async with self._switch_lock:
            return await asyncio.to_thread(self.activate_node_sync, node_name)

    def pick_node_sync(
        self,
        *,
        assignment_counts: dict[str, int] | None = None,
        exclude: set[str] | None = None,
        strategy: str = "least_used",
        preferred: str | None = None,
    ) -> str | None:
        info = self.list_nodes_sync(assignment_counts)
        nodes = info.get("nodes") or []
        if not nodes:
            return None

        excluded = exclude or set()
        # Keep preferred node if it exists, is alive, not cooling down, and not excluded
        if preferred and preferred not in excluded:
            for n in nodes:
                if n["name"] == preferred and n["alive"] and not n["cooling_down"]:
                    return preferred

        pool = [
            n
            for n in nodes
            if n["name"] not in excluded and n["alive"] and not n["cooling_down"]
        ]
        if not pool:
            pool = [n for n in nodes if n["name"] not in excluded and not n["cooling_down"]]
        if not pool:
            pool = [n for n in nodes if n["name"] not in excluded]
        if not pool:
            return None

        if strategy == "lowest_delay":
            pool.sort(
                key=lambda n: (
                    n["delay"] if n["delay"] is not None else 99999,
                    n["assigned_count"],
                )
            )
            return pool[0]["name"]

        if strategy == "round_robin":
            idx = self._rr_cursor % len(pool)
            self._rr_cursor += 1
            return pool[idx]["name"]

        # Default: least_used (balance accounts across healthy nodes, tie-break by lowest delay)
        pool.sort(
            key=lambda n: (
                n["assigned_count"],
                n["delay"] if n["delay"] is not None else 99999,
            )
        )
        return pool[0]["name"]

    async def pick_node(
        self,
        *,
        assignment_counts: dict[str, int] | None = None,
        exclude: set[str] | None = None,
        strategy: str = "least_used",
        preferred: str | None = None,
    ) -> str | None:
        return await asyncio.to_thread(
            self.pick_node_sync,
            assignment_counts=assignment_counts,
            exclude=exclude,
            strategy=strategy,
            preferred=preferred,
        )

    @property
    def switch_lock(self) -> asyncio.Lock:
        return self._switch_lock
