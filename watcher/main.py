#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""地震预警 -> iPhone(Bark) 推送服务主程序。

用法：
    python main.py                        # 正常运行（含网页配置界面）
    python main.py --dry-run              # 只打印判定结果，不推送
    python main.py --test                 # 发一条模拟预警(默认 critical)，验证端到端
    python main.py --test --level active  # 发一条普通测试推送

设计要点见 docs/方案设计.md。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import requests
import yaml

from bark import BarkClient
from geo import (P_WAVE_SPEED_KMS, S_WAVE_SPEED_KMS, estimate_intensity, haversine_km,
                 hypo_distance_km, s_wave_eta_seconds, wave_arrival_time,
                 wave_remaining_seconds)
from sources import CST, Event, build_sources
from store import Store

logger = logging.getLogger("eq")

DEFAULTS: dict[str, Any] = {
    "locations": [],
    "location": {"name": "家", "lat": 0.0, "lon": 0.0, "auto_from_ip": False},
    "filter": {
        "min_magnitude": 3.5,
        "eew_min_magnitude": 0.0,
        "max_distance_km": 300,
        "min_local_intensity": 2.5,
        "max_age_minutes": {"eew": 10, "report": 1440},
        "dedupe_cross_source": True,
    },
    "priority": {"critical_distance_km": 100, "critical_intensity": 4.0},
    "heartbeat": {
        "enabled": True,
        "interval_hours": 168,
        "healthcheck_url": "",
        "healthcheck_minutes": 60,
        "all_down": {"enabled": True, "after_minutes": 15, "repeat_hours": 6},
        "single_source_alert": False,
    },
    "web": {"enabled": True, "host": "0.0.0.0", "port": 8090, "token": ""},
    "logging": {"level": "INFO", "stats_interval_minutes": 5},
}


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


@dataclass
class Hit:
    """某个监控位置对这次地震的判定结果。"""

    location: dict[str, Any]
    distance: float
    intensity: float
    hit: bool
    reason: str

    @property
    def name(self) -> str:
        return str(self.location.get("name") or "位置")


def advice_for(event: Event, intensity: float) -> str:
    """按预估烈度给应对提示。预警说"准备"，速报说"已发生"。"""
    if event.kind == "eew":
        if intensity >= 6.0:
            return "请立即避险！伏地、遮挡、手抓牢，远离玻璃与悬挂物。"
        if intensity >= 5.0:
            return "请准备好应对强烈震感。保持冷静，寻找安全场所，远离玻璃和悬挂物。"
        if intensity >= 3.5:
            return "可能有明显震感。请保持冷静，远离窗户和悬挂物。"
        if intensity >= 2.5:
            return "预计有轻微震感，通常不会造成破坏，注意安全即可。"
        return "预计震感不明显。"
    if intensity >= 5.0:
        return "地震已发生，请注意余震，检查燃气、电源与人身安全。"
    if intensity >= 3.5:
        return "地震已发生，留意余震。"
    return "影响轻微，无需特殊处置。"


def compose_message(event: Event, distance: float, intensity: float,
                    loc_name: str | None = None,
                    others: list[Hit] | None = None) -> tuple[str, str]:
    """生成通知标题与正文。

    排版依据：iOS 锁屏折起来只显示「标题 + 正文首行」，所以
    第 1~3 行必须是"在哪、什么时候到、怎么办"；后面的技术细节被截断也不影响决策。
    标题只留类型 + 震级，震中位置只在正文首行出现一次，报次只在"来源"行出现一次。

    loc_name 只在配置了多个监控位置时传入，用来区分"距哪个点"。

    正文样例（单位置）：
        千島列島 距2738km
        预计到达时间 13:58:34
        预计震感不明显。
        来源: JMA 第17报
        震源: 48.20, 153.40 深度140km
        距离: 震中2738km 震源2742km
        预计: P波+426秒 S波+752秒 烈度0.0
        震级: M9.9 最大烈度7
        发震: 2026-10-16 13:45:32

    多位置时首行变成「千島列島 距家 2738km」，并追加一行「其他位置: ...」。
    """
    kind_cn = "地震预警" if event.kind == "eew" else "地震速报"
    emoji = "🚨" if event.kind == "eew" else "📍"
    title = f"{emoji} {kind_cn} M{event.mag:.1f}"

    depth = event.depth
    hypo = hypo_distance_km(distance, depth)
    source = event.source_short or event.source

    first_line = f"{event.place} 距{loc_name + ' ' if loc_name else ''}{distance:.0f}km"
    lines = [first_line]

    if event.kind == "eew":
        arrival = wave_arrival_time(distance, event.origin_time, S_WAVE_SPEED_KMS)
        lines.append(f"预计到达时间 {arrival:%H:%M:%S}")

    lines.append(advice_for(event, intensity))

    src_line = f"来源: {source}"
    if event.kind == "eew":
        src_line += f" 第{event.report_num}报"
    lines.append(src_line)

    hypo_line = f"震源: {event.lat:.2f}, {event.lon:.2f}"
    if depth is not None:
        hypo_line += f" 深度{depth:.0f}km"
    lines.append(hypo_line)

    lines.append(f"距离: 震中{distance:.0f}km 震源{hypo:.0f}km")

    if event.kind == "eew":
        def _countdown(name: str, remain: float) -> str:
            return f"{name}+{remain:.0f}秒" if remain > 0 else f"{name}已到达"

        p_remain = wave_remaining_seconds(distance, event.origin_time, P_WAVE_SPEED_KMS)
        s_remain = wave_remaining_seconds(distance, event.origin_time, S_WAVE_SPEED_KMS)
        lines.append(f"预计: {_countdown('P波', p_remain)} {_countdown('S波', s_remain)} 烈度{intensity:.1f}")
    else:
        lines.append(f"预计: 本地烈度{intensity:.1f}")

    mag_line = f"震级: M{event.mag:.1f}"
    if event.epi_intensity is not None:
        mag_line += f" 最大烈度{event.epi_intensity:g}"
    lines.append(mag_line)

    lines.append(f"发震: {event.origin_time:%Y-%m-%d %H:%M:%S}")

    if others:
        seg = "、".join(f"{h.name} 距{h.distance:.0f}km 烈度{h.intensity:.1f}" for h in others)
        lines.append(f"其他位置: {seg}")

    return title, "\n".join(lines)


class EarthquakeWatcher:
    def __init__(self, config: dict[str, Any], state_path: str, dry_run: bool = False,
                 config_path: str | None = None):
        self.cfg = deep_merge(DEFAULTS, config)
        self.dry_run = dry_run
        self.config_path = config_path
        self.started_at = time.time()
        self.store = Store(state_path)
        self._apply_config(self.cfg)

        self.sources = build_sources(self.cfg)
        if not self.sources:
            raise SystemExit("配置里没有任何启用的数据源，请检查 sources 段")

        self.running = True
        self.last_any_ok_ts = time.time()      # 所有源最近一次成功的时刻（启动给一段宽限）
        self.all_down_alerted_ts = 0.0
        self._last_hc_ping = 0.0
        self._validate()

    # ---------------------------------------------------------------- 配置

    def _apply_config(self, cfg: dict[str, Any]) -> None:
        """把配置里"可热更新"的部分装进实例（数据源线程不在此列）。"""
        self.cfg = cfg
        self.filter = cfg["filter"]
        self.priority = cfg["priority"]
        self.bark = BarkClient(cfg.get("bark", {}).get("servers", []),
                               cfg.get("bark", {}).get("options", {}))
        self.locations = self._normalize_locations(cfg)
        if not self.locations:
            self.locations = self._autolocate_fallback()

    @staticmethod
    def _normalize_locations(cfg: dict[str, Any]) -> list[dict[str, Any]]:
        """把 locations 规整成 [{name, lat, lon, radius_km?, min_intensity?}]。"""
        out: list[dict[str, Any]] = []
        for item in (cfg.get("locations") or []):
            if not isinstance(item, dict):
                continue
            try:
                lat, lon = float(item.get("lat")), float(item.get("lon"))
            except (TypeError, ValueError):
                continue
            if abs(lat) < 1e-6 and abs(lon) < 1e-6:
                continue
            name = str(item.get("name") or "").strip() or f"位置{len(out) + 1}"
            loc: dict[str, Any] = {"name": name, "lat": lat, "lon": lon}
            for key in ("radius_km", "min_intensity"):
                if item.get(key) not in (None, ""):
                    try:
                        loc[key] = float(item[key])
                    except (TypeError, ValueError):
                        pass
            out.append(loc)
        return out

    GEO_PROVIDERS = (
        ("wolfx", "https://api.wolfx.jp/geoip.php",
         lambda d: (d.get("latitude"), d.get("longitude"), d.get("city_zh") or d.get("city"))),
        ("ip-api", "http://ip-api.com/json/?lang=zh-CN",
         lambda d: (d.get("lat"), d.get("lon"), d.get("city"))),
    )

    def query_geoip(self) -> dict[str, Any] | None:
        """按出口 IP 查城市级坐标。精度约 10~50km，够用来筛选地震。"""
        for name, url, pick in self.GEO_PROVIDERS:
            try:
                data = requests.get(url, timeout=8, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}).json()
                lat, lon, city = pick(data)
                if lat is None or lon is None:
                    continue
                return {"lat": float(lat), "lon": float(lon), "city": city or "", "source": name}
            except Exception as exc:
                logger.debug("IP 定位源 %s 失败: %s", name, exc)
        return None

    def _autolocate_fallback(self) -> list[dict[str, Any]]:
        """locations 为空时才走这里：用 location 单点，必要时按出口 IP 定位。"""
        base = self.cfg.get("location") or {}
        name = str(base.get("name") or "家")
        lat, lon = float(base.get("lat") or 0.0), float(base.get("lon") or 0.0)
        if abs(lat) > 1e-6 or abs(lon) > 1e-6:
            return [{"name": name, "lat": lat, "lon": lon}]
        if not base.get("auto_from_ip"):
            return []

        cached = self.store.kv_get("geoip")
        data = None
        if cached:
            try:
                data = json.loads(cached)
            except ValueError:
                data = None
        if not data:
            data = self.query_geoip()
            if not data:
                logger.error("IP 定位失败（两个源都不可用），请手动填坐标")
                return []
            self.store.kv_set("geoip", json.dumps(data, ensure_ascii=False))
        logger.warning(
            "已按出口 IP 定位：%s (%.4f, %.4f)，来源 %s（城市级精度约 10~50km；"
            "建议在网页界面里改成精确坐标）",
            data.get("city") or "未知城市", data["lat"], data["lon"], data.get("source"),
        )
        return [{"name": name, "lat": data["lat"], "lon": data["lon"]}]

    def _validate(self) -> None:
        """没有任何有效坐标就启动，会把所有地震都判成"超出范围"——不如直接报错。"""
        if not self.locations:
            raise SystemExit(
                "配置错误：没有任何可用的监控位置。\n"
                "请在 config.yaml 的 locations 里填至少一个位置的经纬度，"
                "或打开网页配置界面添加（地址是 compose 里映射的宿主端口）。"
            )
        placeholder_keys = [
            key for server in self.bark.servers if server.get("enabled", True)
            for key in (server.get("device_keys") or [])
            if "TODO" in str(key) or "你的" in str(key)
        ]
        if placeholder_keys:
            logger.warning("Bark key 还是占位符，推送一定会失败，请先改 bark.servers[].device_keys")
        if not any(server.get("enabled", True) for server in self.bark.servers):
            logger.warning("所有 Bark 服务器都是 disabled，不会推送任何消息")

    def reload(self, new_config: dict[str, Any]) -> None:
        """网页保存后热重载：位置/阈值/Bark 立刻生效，轮询线程不受影响。"""
        self._apply_config(deep_merge(DEFAULTS, new_config))
        logger.info(
            "配置已热重载：%d 个监控位置（%s）",
            len(self.locations), "、".join(f"{l['name']}" for l in self.locations),
        )
        self._log_effective_config()

    # ---------------------------------------------------------------- 判定

    @staticmethod
    def _age_minutes(event: Event) -> float:
        return (datetime.now(tz=event.origin_time.tzinfo) - event.origin_time).total_seconds() / 60.0

    def evaluate(self, event: Event) -> list[Hit]:
        """对每个监控位置分别判定。"""
        age = self._age_minutes(event)
        max_age = float(self.filter["max_age_minutes"].get(event.kind, 1440))
        hits: list[Hit] = []

        for loc in self.locations:
            dist = haversine_km(loc["lat"], loc["lon"], event.lat, event.lon)
            inten = estimate_intensity(event.mag, dist)
            max_dist = float(loc.get("radius_km") or self.filter["max_distance_km"])
            min_int = float(loc.get("min_intensity") or self.filter["min_local_intensity"])

            if age > max_age:
                hits.append(Hit(loc, dist, inten, False, f"事件过旧({age:.0f}min)"))
            elif dist > max_dist:
                hits.append(Hit(loc, dist, inten, False, f"超出范围({dist:.0f}km)"))
            elif event.kind == "eew":
                ok = event.mag >= float(self.filter["eew_min_magnitude"])
                hits.append(Hit(loc, dist, inten, ok,
                                "预警" if ok else f"震级过低(M{event.mag:.1f})"))
            elif event.mag < float(self.filter["min_magnitude"]):
                hits.append(Hit(loc, dist, inten, False, f"震级过低(M{event.mag:.1f})"))
            elif inten < min_int:
                hits.append(Hit(loc, dist, inten, False, f"估算烈度不足({inten:.1f}度)"))
            else:
                hits.append(Hit(loc, dist, inten, True, "速报"))
        return hits

    def decide(self, event: Event) -> tuple[bool, str, float, float, float]:
        """兼容单点调用的简单封装：用第一个位置的结果。"""
        hits = self.evaluate(event)
        if not hits:
            return False, "无监控位置", 0.0, 0.0, 0.0
        h = hits[0]
        return h.hit, h.reason, h.distance, h.intensity, \
            s_wave_eta_seconds(h.distance, event.origin_time)

    def pick_level(self, event: Event, distance: float, intensity: float) -> tuple[str, dict[str, Any]]:
        """返回 (Bark level, 附加参数)。近距离预警走 critical，突破勿扰/静音。"""
        if event.kind == "eew":
            if distance <= float(self.priority["critical_distance_km"]) or \
                    intensity >= float(self.priority["critical_intensity"]):
                return "critical", {"call": 1, "volume": 10}
            return "timeSensitive", {}
        return "timeSensitive", {}

    # ---------------------------------------------------------------- 处理

    def handle_event(self, event: Event) -> None:
        if not self.store.kv_get("bootstrapped"):
            # 首次启动：只建基线不推送，避免把历史记录一次性糊到用户脸上
            self.store.mark(event.dedupe_key, event.source, event.kind, {"baseline": True})
            return

        if self.store.seen(event.dedupe_key):
            return
        self.store.mark(event.dedupe_key, event.source, event.kind, {"place": event.place, "mag": event.mag})

        if self.filter.get("dedupe_cross_source", True) and self.store.seen(event.fingerprint):
            logger.info("跨源去重命中，跳过: %s", event.dedupe_key)
            return
        if self.filter.get("dedupe_cross_source", True):
            self.store.mark(event.fingerprint, event.source, "fingerprint", {"of": event.dedupe_key})

        hits = self.evaluate(event)
        pushed = [h for h in hits if h.hit]
        if not pushed:
            reason = hits[0].reason if hits else "无监控位置"
            logger.info("跳过 %s (%s) 原因=%s", event.dedupe_key, event.place, reason)
            return

        # 取最严重的位置（烈度最高，其次距离最近）作为通知主体
        primary = max(pushed, key=lambda h: (h.intensity, -h.distance))
        others = [h for h in pushed if h is not primary]
        multi = len(self.locations) > 1

        level, extra = self.pick_level(event, primary.distance, primary.intensity)
        title, body = compose_message(
            event, primary.distance, primary.intensity,
            loc_name=primary.name if multi else None,
            others=others if multi else None,
        )
        if self.dry_run:
            logger.info("[dry-run] 将推送 [%s] %s\n%s", level, title, body)
            return
        logger.warning(
            "推送 [%s] %s | M%.1f | %s距%.0fkm | 烈度%.1f | %s",
            level, event.place, event.mag, primary.name, primary.distance,
            primary.intensity, event.source,
        )
        self.bark.push(title, body, level=level, **extra)

    def poll_source(self, source: dict[str, Any]) -> None:
        try:
            events = source["adapter"](source, source["label"])
            source["fail_streak"] = 0
            source["alerted"] = False
            source["ok_count"] += 1
            source["last_ok_ts"] = time.time()
            self.last_any_ok_ts = time.time()
            logger.debug("[%s] 取得 %d 条记录", source["key"], len(events))
            # 先按发震时间排序，保证首报先于修正报处理
            for event in sorted(events, key=lambda e: (e.origin_time, e.report_num)):
                self.handle_event(event)
        except Exception as exc:
            source["fail_count"] += 1
            source["fail_streak"] += 1
            logger.warning("[%s] 抓取失败(%d 次): %s", source["key"], source["fail_streak"], exc)
            hb = self.cfg.get("heartbeat") or {}
            max_alert = int(source.get("fail_alert_after") or 12)
            if hb.get("single_source_alert") and source["fail_streak"] >= max_alert and not source["alerted"]:
                source["alerted"] = True
                if not self.dry_run:
                    self.bark.push(
                        f"⚠️ 数据源异常：{source['label']}",
                        f"已连续 {source['fail_streak']} 次抓取失败，"
                        f"请检查 NAS 网络或该源是否已下线。\n其他数据源仍在工作。",
                        level="active",
                        group="服务状态",
                    )

    def _sleep(self, seconds: float) -> None:
        """可被 stop() 打断的 sleep。"""
        deadline = time.time() + seconds
        while self.running and time.time() < deadline:
            time.sleep(0.5)

    def _source_loop(self, source: dict[str, Any], stats_interval: float) -> None:
        """每个数据源一条独立线程 —— 慢源不许拖累快源（这是预警可用性的关键）。"""
        last_stats = time.time()
        while self.running:
            self.poll_source(source)
            if time.time() - last_stats >= stats_interval:
                last_stats = time.time()
                total = source["ok_count"] + source["fail_count"]
                rate = (source["ok_count"] / total * 100) if total else 0.0
                last_ok = (time.strftime("%H:%M:%S", time.localtime(source["last_ok_ts"]))
                           if source["last_ok_ts"] else "从未")
                logger.info(
                    "[%s] 近 %d 分钟：成功 %d / 失败 %d（%.0f%%），最近成功 %s",
                    source["key"], int(stats_interval / 60), source["ok_count"],
                    source["fail_count"], rate, last_ok,
                )
                source["ok_count"] = 0
                source["fail_count"] = 0
            self._sleep(source["interval"])

    # ---------------------------------------------------------------- 心跳 / 自监控

    def maybe_heartbeat(self) -> None:
        hb = self.cfg.get("heartbeat", {})
        if not hb.get("enabled"):
            return
        interval = float(hb.get("interval_hours", 168)) * 3600
        last = float(self.store.kv_get("last_heartbeat", "0") or 0)
        if time.time() - last < interval:
            return
        self.store.kv_set("last_heartbeat", str(time.time()))
        if self.dry_run:
            return
        names = "、".join(f"{l['name']}({l['lat']:.3f}, {l['lon']:.3f})" for l in self.locations)
        hours = interval / 3600
        period = "每周" if 160 <= hours <= 176 else ("每天" if 20 <= hours <= 28 else f"每 {hours:.0f} 小时")
        self.bark.push(
            "✅ 地震监控服务正常",
            f"{period}一次心跳。\n监控位置：{names}\n数据源 {len(self.sources)} 个",
            level="active",
            group="服务状态",
        )

    def check_all_down(self) -> None:
        """只有"所有数据源都抓不到"才告警——单源抽风属于常态，不值得打扰。"""
        ad = (self.cfg.get("heartbeat") or {}).get("all_down") or {}
        if not ad.get("enabled", True):
            return
        after = float(ad.get("after_minutes", 15)) * 60
        repeat = float(ad.get("repeat_hours", 6)) * 3600
        silence = time.time() - self.last_any_ok_ts

        if silence < after:
            if self.all_down_alerted_ts:
                self.all_down_alerted_ts = 0.0
                logger.info("数据源已恢复（中断约 %.0f 分钟）", silence / 60)
                if not self.dry_run:
                    self.bark.push(
                        "✅ 地震数据源已恢复",
                        f"中断约 {silence / 60:.0f} 分钟后恢复正常抓取。",
                        level="active",
                        group="服务状态",
                    )
            return

        if self.all_down_alerted_ts and time.time() - self.all_down_alerted_ts < repeat:
            return

        self.all_down_alerted_ts = time.time()
        detail = "、".join(
            f"{s['key']}(连续失败 {s['fail_streak']} 次)" for s in self.sources if s["fail_streak"] > 0
        ) or "无"
        logger.error("所有数据源已 %.0f 分钟无成功抓取，发送告警", silence / 60)
        if self.dry_run:
            return
        self.bark.push(
            "⚠️ 地震监控已失效",
            f"所有数据源已连续 {silence / 60:.0f} 分钟没有一次成功抓取。\n"
            f"故障源：{detail}\n"
            f"请检查 NAS 的网络，或数据源是否已下线。",
            level="timeSensitive",
            group="服务状态",
        )

    def ping_healthcheck(self) -> None:
        """给 Healthchecks.io 之类的看门狗打点。注意主循环是每秒一次，必须节流。"""
        hb = self.cfg.get("heartbeat", {}) or {}
        url = hb.get("healthcheck_url")
        if not url:
            return
        interval = float(hb.get("healthcheck_minutes", 60)) * 60
        if time.time() - self._last_hc_ping < interval:
            return
        self._last_hc_ping = time.time()
        try:
            requests.get(url, timeout=5)
        except requests.RequestException as exc:
            logger.debug("healthcheck ping 失败: %s", exc)

    # ---------------------------------------------------------------- 主循环

    def bootstrap_baseline(self) -> None:
        if self.store.kv_get("bootstrapped"):
            return
        logger.info("首次启动：建立基线（只记录、不推送）")
        results: dict[str, list[Event]] = {}
        lock = threading.Lock()

        def _fetch(src: dict[str, Any]) -> None:
            try:
                events = src["adapter"](src, src["label"])
            except Exception as exc:
                logger.warning("建基线时 [%s] 失败: %s", src["key"], exc)
                events = []
            with lock:
                results[src["key"]] = events

        # 并行拉取，避免一个慢源把整个启动拖到一分钟
        threads = [threading.Thread(target=_fetch, args=(s,), daemon=True) for s in self.sources]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        for events in results.values():
            for event in events:
                self.store.mark(event.dedupe_key, event.source, event.kind, {"baseline": True})
                self.store.mark(event.fingerprint, event.source, "fingerprint", {"baseline": True})
        self.store.kv_set("bootstrapped", datetime.now().isoformat(timespec="seconds"))
        logger.info("基线建立完成")

    def _log_effective_config(self) -> None:
        """把生效的配置打出来，这样以后看日志就能确认服务跑的是哪套参数（不打印 Bark key）。"""
        f, p, hb = self.filter, self.priority, self.cfg.get("heartbeat", {})
        channels = []
        for server in self.bark.servers:
            if not server.get("enabled", True):
                continue
            keys = server.get("device_keys") or []
            placeholder = any("TODO" in str(k) or "你的" in str(k) for k in keys)
            channels.append(f"{server.get('name')}({len(keys)} 个 key{'，疑似占位符' if placeholder else ''})")
        logger.info("监控位置 %d 个：%s", len(self.locations),
                    "、".join(f"{l['name']}({l['lat']:.3f},{l['lon']:.3f})" for l in self.locations))
        logger.info(
            "生效阈值：速报 M≥%.1f / 范围 %.0fkm / 烈度≥%.1f；critical 条件：≤%.0fkm 或 烈度≥%.1f",
            f["min_magnitude"], f["max_distance_km"], f["min_local_intensity"],
            p["critical_distance_km"], p["critical_intensity"],
        )
        logger.info("心跳：%s（%s 小时一次）；全源故障告警：%s",
                    "开" if hb.get("enabled") else "关", hb.get("interval_hours"),
                    "开" if (hb.get("all_down") or {}).get("enabled") else "关")
        logger.info("Bark 通道 %d 个：%s", len(channels), "、".join(channels) or "无（不会推送！）")

    def start_web(self) -> None:
        web = self.cfg.get("web") or {}
        if not web.get("enabled", True):
            logger.info("网页配置界面已关闭（web.enabled = false）")
            return
        try:
            from webui import serve_in_thread
            serve_in_thread(self, host=str(web.get("host", "0.0.0.0")),
                            port=int(web.get("port", 8090)), token=str(web.get("token") or ""))
        except Exception as exc:
            logger.error("网页配置界面启动失败（不影响地震监控）: %s", exc)

    def run(self) -> None:
        self._log_effective_config()
        self.bootstrap_baseline()

        stats_interval = float((self.cfg.get("logging") or {}).get("stats_interval_minutes", 5)) * 60
        threads = [
            threading.Thread(target=self._source_loop, args=(s, stats_interval), name=s["key"], daemon=True)
            for s in self.sources
        ]
        for t in threads:
            t.start()
        logger.info("已启动 %d 条独立轮询线程（慢源不会拖累其他源）", len(threads))

        self.start_web()

        last_prune = time.time()
        while self.running:
            self.maybe_heartbeat()
            self.check_all_down()
            self.ping_healthcheck()
            if time.time() - last_prune > 86400:
                last_prune = time.time()
                removed = self.store.prune(keep_days=30)
                if removed:
                    logger.info("清理去重记录 %d 条", removed)
            time.sleep(1)

        logger.info("正在停止，等待轮询线程退出…")
        for t in threads:
            t.join(timeout=5)
        logger.info("已停止")
        self.store.close()

    def stop(self, *_args: Any) -> None:
        self.running = False

    # ---------------------------------------------------------------- 供网页读取

    def runtime_state(self) -> dict[str, Any]:
        now = time.time()
        return {
            "uptime_seconds": int(now - self.started_at),
            "last_any_ok": int(self.last_any_ok_ts),
            "all_down": (now - self.last_any_ok_ts) > 60 * 15,
            "last_heartbeat": self.store.kv_get("last_heartbeat"),
            "locations": self.locations,
            "sources": [
                {
                    "key": s["key"],
                    "label": s["label"],
                    "ok": s["ok_count"],
                    "fail": s["fail_count"],
                    "last_ok": int(s["last_ok_ts"]),
                    "fail_streak": s["fail_streak"],
                }
                for s in self.sources
            ],
        }


def load_config(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fp:
        return yaml.safe_load(fp) or {}


def main() -> None:
    parser = argparse.ArgumentParser(description="地震预警 -> Bark 推送服务")
    # 本地跑用相对路径，容器里通过环境变量 CONFIG/STATE 覆盖（见 docker-compose.yml）
    parser.add_argument("--config", default=os.environ.get("CONFIG", "config.yaml"))
    parser.add_argument("--state", default=os.environ.get("STATE", "data/state.db"))
    parser.add_argument("--dry-run", action="store_true", help="只打印判定结果，不真正推送")
    parser.add_argument("--test", action="store_true", help="发送一条模拟预警以验证端到端链路")
    parser.add_argument("--level", default="critical", help="--test 使用的通知级别")
    args = parser.parse_args()

    if not os.path.exists(args.config):
        raise SystemExit(f"配置文件不存在: {args.config}（可从 config.example.yaml 复制）")

    config = load_config(args.config)
    logging.basicConfig(
        level=getattr(logging, str((config.get("logging") or {}).get("level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-8s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    if args.test:
        bark = BarkClient(config.get("bark", {}).get("servers", []), config.get("bark", {}).get("options", {}))
        extra = {"call": 1, "volume": 10} if args.level == "critical" else {}
        # 用一条合成事件走真实文案代码，保证测试消息和线上消息格式永远一致
        locs = EarthquakeWatcher._normalize_locations(config) or [{"name": "家", "lat": 38.9122, "lon": 121.6022}]
        base = locs[0]
        demo = Event("TEST", "eew", "TEST", 1, datetime.now(tz=CST) - timedelta(seconds=8),
                     "辽宁大连市金州区", base["lat"] + 0.07, base["lon"] + 0.20, 5.0, 10, 6.0,
                     source_short="成都减灾所 ICL（测试）")
        dist = haversine_km(base["lat"], base["lon"], demo.lat, demo.lon)
        title, body = compose_message(demo, dist, estimate_intensity(demo.mag, dist),
                                      loc_name=base["name"] if len(locs) > 1 else None)
        results = bark.push(title, body, level=args.level, **extra)
        ok = any(r.ok for r in results)
        for r in results:
            print(f"  {'✅' if r.ok else '❌'} [{r.server}] {r.device_key[:10]}… {r.detail}")
        print("测试推送" + ("成功" if ok else "全部失败，请检查 key / 网络"))
        sys.exit(0 if ok else 1)

    watcher = EarthquakeWatcher(config, args.state, dry_run=args.dry_run, config_path=args.config)
    signal.signal(signal.SIGTERM, watcher.stop)
    signal.signal(signal.SIGINT, watcher.stop)
    watcher.run()


if __name__ == "__main__":
    main()
