#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bark 推送客户端。

支持：多服务器、每服务器多设备、失败重试、分级(level)、持续响铃(call)、音量(volume)。

推送链路（理解这一点就明白为什么 NAS 不需要公网 IP）：
    Watcher ──出站 HTTPS──> Bark Server ──出站 443──> Apple APNs ──长连接──> iPhone
你唯一需要"手机能连上 Bark Server"的时刻，是 App 注册 device_token 那一次。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import requests

logger = logging.getLogger("bark")

LEVELS = {"passive", "active", "timeSensitive", "critical"}


@dataclass
class PushResult:
    server: str
    device_key: str
    ok: bool
    detail: str = ""


@dataclass
class BarkClient:
    servers: list[dict[str, Any]] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)

    def _payload(self, device_key: str, title: str, body: str, level: str, **extra: Any) -> dict[str, Any]:
        if level not in LEVELS:
            level = "active"
        payload: dict[str, Any] = {
            "device_key": device_key,
            "title": title,
            "body": body,
            "level": level,
            "group": self.options.get("group", "地震预警"),
            "isArchive": self.options.get("is_archive", 1),
        }
        sound = self.options.get("sound")
        if sound:
            payload["sound"] = sound
        icon = self.options.get("icon")
        if icon:
            payload["icon"] = icon
        payload.update({k: v for k, v in extra.items() if v is not None})
        return payload

    def push(self, title: str, body: str, level: str = "active", **extra: Any) -> list[PushResult]:
        """并发度不高，串行推即可；任一台服务器成功仍会继续推其他服务器（冗余）。"""
        timeout = float(self.options.get("timeout", 10))
        retry = int(self.options.get("retry", 2))
        results: list[PushResult] = []

        for server in self.servers:
            if not server.get("enabled", True):
                continue
            name = server.get("name", "unnamed")
            base = str(server.get("base_url", "")).rstrip("/")
            keys = server.get("device_keys") or []
            if not base or not keys:
                logger.warning("Bark 服务器 [%s] 配置不完整，跳过", name)
                continue

            for device_key in keys:
                payload = self._payload(device_key, title, body, level, **extra)
                ok, detail = self._post_with_retry(f"{base}/push", payload, timeout, retry)
                results.append(PushResult(name, device_key, ok, detail))
                if ok:
                    logger.info("推送成功 [%s] %s", name, title)
                else:
                    logger.error("推送失败 [%s] %s -> %s", name, device_key[:8], detail)

        return results

    @staticmethod
    def _post_with_retry(url: str, payload: dict[str, Any], timeout: float, retry: int) -> tuple[bool, str]:
        last = ""
        for attempt in range(retry + 1):
            try:
                resp = requests.post(url, json=payload, timeout=timeout)
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        return True, "ok(no json)"
                    # Bark 成功时 code 为 200
                    if data.get("code") in (200, None):
                        return True, "ok"
                    last = f"code={data.get('code')} msg={data.get('message')}"
                else:
                    last = f"HTTP {resp.status_code}"
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < retry:
                time.sleep(1.5 * (attempt + 1))
        return False, last
