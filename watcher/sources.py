#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""地震数据源适配器。

每个适配器负责：发请求 -> 把各家五花八门的 JSON 规范成统一的 Event。
加新数据源只需要在 ADAPTERS 里注册一个函数。

⚠️ 这些接口全部是非官方 / 未公开授权接口：
   - 轮询间隔不要低于 5 秒（Wolfx 官方说明 ≥1 秒/次，别贴着上限刷）
   - 单源随时可能变更或下线，务必开多个源互备
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger("sources")

CST = ZoneInfo("Asia/Shanghai")

# ⚠️ UA 很重要：api.wolfx.jp 挂在 Cloudflare 后面，用自定义 UA（如 "eq-bark-push/1.0"）
# 会被当作爬虫挂起直到超时。实测同一接口：浏览器 UA 4/5 成功，自定义 UA 2/5 成功。
# 用浏览器 UA 不是为了伪装，而是绕开 bot 质询；频率红线仍然必须遵守（≥5 秒/次）。
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


@dataclass
class Event:
    """规范化后的地震事件。"""

    source: str
    kind: str                 # 'eew' = 预警；'report' = 正式测定/速报
    event_id: str
    report_num: int
    origin_time: datetime      # 发震时刻（带时区）
    place: str
    lat: float
    lon: float
    mag: float
    depth: float | None = None
    epi_intensity: float | None = None   # 震中烈度（源给才有）
    announce_time: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    source_short: str = ""               # 推送文案里显示的简短来源名，如 "成都减灾所 ICL"

    @property
    def dedupe_key(self) -> str:
        return f"{self.source}:{self.event_id}:{self.report_num}"

    @property
    def fingerprint(self) -> str:
        """跨源指纹：同一次地震在不同源里 id 不同，用粗粒度指纹合并。"""
        return f"fp:{round(self.lat):d}:{round(self.lon):d}:{int(self.origin_time.timestamp() // 120)}"


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------

def _get(url: str, timeout: float, retries: int = 1, **kwargs: Any) -> requests.Response:
    """带重试的 GET。这些非官方接口偶发超时/SSL 中断是常态，单次失败不要当故障。"""
    headers = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    headers.update(kwargs.pop("headers", {}))
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout, **kwargs)
            resp.raise_for_status()
            return resp
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_dt(text: str) -> datetime:
    """解析 '2026-10-13 16:15:02' / '2026/10/16 12:48:10' 这类本地时间串。"""
    cleaned = str(text).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=CST)
        except ValueError:
            continue
    raise ValueError(f"无法解析时间: {text!r}")


def _ms_to_dt(ms: Any) -> datetime:
    return datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).astimezone(CST)


def _loads(text: str) -> Any:
    """容错 JSON 解析：Wolfx 偶发返回被截断或带尾逗号。"""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        fixed = re.sub(r",\s*([}\]])", r"\1", text)          # 去尾逗号
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            # 截断补救：裁到最后一个完整对象
            cut = fixed.rfind("},")
            if cut > 0:
                return json.loads(fixed[: cut + 1] + "}")
            raise


# --------------------------------------------------------------------------
# 适配器
# --------------------------------------------------------------------------

def fetch_icl(cfg: dict[str, Any], source_name: str) -> list[Event]:
    """成都高新减灾研究所：全国范围、秒级预警，带震中烈度。"""
    url = cfg.get("url", "https://mobile-new.chinaeew.cn/v1/earlywarnings?updates=20&start_at=0")
    data = _loads(_get(url, cfg["timeout"]).text)
    events: list[Event] = []
    for item in data.get("data") or []:
        try:
            events.append(
                Event(
                    source=source_name,
                    kind="eew",
                    event_id=str(item["eventId"]),
                    report_num=int(item.get("updates") or 1),
                    origin_time=_ms_to_dt(item.get("startAt")),
                    announce_time=_ms_to_dt(item["updateAt"]) if item.get("updateAt") else None,
                    place=str(item.get("epicenter") or "未知位置"),
                    lat=_to_float(item.get("latitude")),
                    lon=_to_float(item.get("longitude")),
                    mag=_to_float(item.get("magnitude")),
                    depth=_to_float(item.get("depth"), None) if item.get("depth") is not None else None,
                    epi_intensity=_to_float(item.get("epiIntensity"), None)
                    if item.get("epiIntensity") is not None else None,
                    raw=item,
                    source_short=cfg.get("short") or source_name,
                )
            )
        except Exception as exc:  # 单条脏数据不影响整批
            logger.debug("[%s] 跳过异常记录: %s (%s)", source_name, exc, item)
    return events


def fetch_wolfx_eew(cfg: dict[str, Any], source_name: str) -> list[Event]:
    """Wolfx 聚合的 CENC / 省局预警。单事件接口，也兼容列表返回。"""
    url = cfg["url"]
    payload = _loads(_get(url, cfg["timeout"]).text)
    items = payload if isinstance(payload, list) else [payload]

    events: list[Event] = []
    for item in items:
        if not isinstance(item, dict) or not item:
            continue
        # 空对象 / 全 null 表示"当前无预警"
        lat, lon = _to_float(item.get("Latitude")), _to_float(item.get("Longitude"))
        if not lat and not lon:
            continue
        mag = item.get("Magnitude", item.get("Magunitude"))   # Wolfx 有拼写不一致的字段
        try:
            events.append(
                Event(
                    source=source_name,
                    kind="eew",
                    event_id=str(item.get("EventID") or item.get("ID") or ""),
                    report_num=int(_to_float(item.get("ReportNum"), 1)),
                    origin_time=_parse_dt(item.get("OriginTime") or item.get("ReportTime")),
                    announce_time=_parse_dt(item["ReportTime"]) if item.get("ReportTime") else None,
                    place=str(item.get("HypoCenter") or item.get("Hypocenter") or "未知位置"),
                    lat=lat,
                    lon=lon,
                    mag=_to_float(mag),
                    depth=_to_float(item.get("Depth"), None) if item.get("Depth") is not None else None,
                    epi_intensity=_to_float(item.get("MaxIntensity"), None)
                    if item.get("MaxIntensity") is not None else None,
                    raw=item,
                    source_short=cfg.get("short") or source_name,
                )
            )
        except Exception as exc:
            logger.debug("[%s] 跳过异常记录: %s", source_name, exc)
    return events


def fetch_wolfx_eqlist(cfg: dict[str, Any], source_name: str) -> list[Event]:
    """Wolfx 聚合的 CENC 正式测定目录（速报，分钟级），返回最近 ~50 条。"""
    url = cfg.get("url", "https://api.wolfx.jp/cenc_eqlist.json")
    payload = _loads(_get(url, cfg["timeout"]).text)
    if not isinstance(payload, dict):
        return []

    min_mag = _to_float(cfg.get("min_magnitude"), 0.0)
    events: list[Event] = []
    for key, item in payload.items():
        if not isinstance(item, dict) or not item.get("EventID"):
            continue
        try:
            mag = _to_float(item.get("magnitude"))
            if mag < min_mag:
                continue
            events.append(
                Event(
                    source=source_name,
                    kind="report",
                    event_id=str(item["EventID"]),
                    report_num=1,   # 目录里是最终测定结果，无报次概念
                    origin_time=_parse_dt(item["time"]),
                    announce_time=_parse_dt(item["ReportTime"]) if item.get("ReportTime") else None,
                    place=str(item.get("location") or item.get("placeName") or "未知位置"),
                    lat=_to_float(item.get("latitude")),
                    lon=_to_float(item.get("longitude")),
                    mag=mag,
                    depth=_to_float(item.get("depth"), None) if item.get("depth") is not None else None,
                    epi_intensity=_to_float(item.get("intensity"), None)
                    if item.get("intensity") is not None else None,
                    raw=item,
                    source_short=cfg.get("short") or source_name,
                )
            )
        except Exception as exc:
            logger.debug("[%s] 跳过异常记录(%s): %s", source_name, key, exc)
    return events


def fetch_usgs(cfg: dict[str, Any], source_name: str) -> list[Event]:
    """USGS 全球速报（GeoJSON）。"""
    url = cfg.get("url", "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson")
    payload = _loads(_get(url, cfg["timeout"]).text)
    min_mag = _to_float(cfg.get("min_magnitude"), 4.5)

    events: list[Event] = []
    for feat in payload.get("features") or []:
        props, geom = feat.get("properties") or {}, feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        mag = _to_float(props.get("mag"))
        if mag < min_mag:
            continue
        try:
            events.append(
                Event(
                    source=source_name,
                    kind="report",
                    event_id=str(feat.get("id") or ""),
                    report_num=1,
                    origin_time=datetime.fromtimestamp(
                        float(props["time"]) / 1000.0, tz=timezone.utc).astimezone(CST),
                    announce_time=datetime.fromtimestamp(
                        float(props["updated"]) / 1000.0, tz=timezone.utc).astimezone(CST)
                    if props.get("updated") else None,
                    place=str(props.get("place") or "未知位置"),
                    lat=_to_float(coords[1]),
                    lon=_to_float(coords[0]),
                    mag=mag,
                    depth=_to_float(coords[2], None) if len(coords) > 2 else None,
                    raw=props,
                    source_short=cfg.get("short") or source_name,
                )
            )
        except Exception as exc:
            logger.debug("[%s] 跳过异常记录: %s", source_name, exc)
    return events


# --------------------------------------------------------------------------
# 注册表：sources.<key> 对应这里的适配器
# --------------------------------------------------------------------------

# 推送文案里显示的简短来源名（太长的话通知里显示不全）
SHORT_NAMES: dict[str, str] = {
    "icl": "成都减灾所 ICL",
    "wolfx_cenc_eew": "国家台网 CENC",
    "wolfx_sc_eew": "四川地震局",
    "wolfx_fj_eew": "福建地震局",
    "wolfx_cq_eew": "重庆地震局",
    "wolfx_cenc_eqlist": "国家台网·正式测定",
    "usgs": "USGS",
}


ADAPTERS: dict[str, tuple[str, Callable[[dict[str, Any], str], list[Event]]]] = {
    "icl": (
        "成都高新减灾研究所(全国预警)",
        fetch_icl,
    ),
    "wolfx_cenc_eew": (
        "Wolfx/CENC预警(全国)",
        lambda cfg, name: fetch_wolfx_eew({**cfg, "url": "https://api.wolfx.jp/cenc_eew.json"}, name),
    ),
    "wolfx_sc_eew": (
        "Wolfx/四川局预警",
        lambda cfg, name: fetch_wolfx_eew({**cfg, "url": "https://api.wolfx.jp/sc_eew.json"}, name),
    ),
    "wolfx_fj_eew": (
        "Wolfx/福建局预警",
        lambda cfg, name: fetch_wolfx_eew({**cfg, "url": "https://api.wolfx.jp/fj_eew.json"}, name),
    ),
    "wolfx_cq_eew": (
        "Wolfx/重庆局预警",
        lambda cfg, name: fetch_wolfx_eew({**cfg, "url": "https://api.wolfx.jp/cq_eew.json"}, name),
    ),
    "wolfx_cenc_eqlist": (
        "Wolfx/CENC正式测定目录",
        fetch_wolfx_eqlist,
    ),
    "usgs": (
        "USGS全球速报",
        fetch_usgs,
    ),
}


def build_sources(config: dict[str, Any]) -> list[dict[str, Any]]:
    """把配置转换成运行时需要的源描述列表。"""
    result: list[dict[str, Any]] = []
    for key, cfg in (config.get("sources") or {}).items():
        if not cfg.get("enabled"):
            continue
        if key not in ADAPTERS:
            logger.warning("未知数据源: %s，已忽略", key)
            continue
        label, adapter = ADAPTERS[key]
        result.append(
            {
                "key": key,
                "label": label,
                "short": SHORT_NAMES.get(key, label),
                "adapter": adapter,
                "interval": float(cfg.get("interval", 10)),
                "timeout": float(cfg.get("timeout", 8)),
                "fail_alert_after": int(cfg.get("fail_alert_after", 10)),
                "min_magnitude": cfg.get("min_magnitude"),
                # 运行期统计（每个源一条独立线程，见 main._source_loop）
                "fail_streak": 0,
                "alerted": False,
                "ok_count": 0,
                "fail_count": 0,
                "last_ok_ts": 0.0,
            }
        )
    return result
