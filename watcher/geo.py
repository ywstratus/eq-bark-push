#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""地理计算：距离、本地烈度粗估、P/S 波到达时间。

所有"估算"都只用于筛选和提示，不要当权威结论用。
波速取地壳平均值的常用经验值：
    P 波 6.0 km/s、S 波 3.5 km/s
真实波速随地层变化，误差 10~20% 属正常。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

EARTH_RADIUS_KM = 6371.0088
P_WAVE_SPEED_KMS = 6.0
S_WAVE_SPEED_KMS = 3.5
FAR_FIELD_KM = 300.0        # 衰减经验式的可靠上限，超过后追加修正


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """两点大圆距离（公里）——这是**震中距**（地表直线距离）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def hypo_distance_km(epi_distance_km: float, depth_km: float | None) -> float:
    """震源距（到震源的三维斜距）= sqrt(震中距² + 深度²)。"""
    if not depth_km:
        return epi_distance_km
    return math.hypot(epi_distance_km, float(depth_km))


def estimate_intensity(magnitude: float, distance_km: float) -> float:
    """本地烈度粗估（中国东部常用衰减关系之一）。

        I = 0.92 + 1.63*M - 3.49*log10(R + 10)

    这个经验式只在**中近距离**（大致 300km 内）可靠。远场必须额外衰减，
    否则 M9 级地震会在 2000km 外被算出 5 度（明显违背常识）。因此 R > 300km 时
    追加线性衰减项，超出该关系适用范围的部分当作不可信处理。

    仅用于筛选和提示，误差可能有 1 度以上。
    """
    r = max(distance_km, 1.0)
    intensity = 0.92 + 1.63 * magnitude - 3.49 * math.log10(r + 10.0)
    if r > FAR_FIELD_KM:
        intensity -= 0.0025 * (r - FAR_FIELD_KM)
    return max(0.0, round(intensity, 2))


def wave_remaining_seconds(distance_km: float, origin_time: datetime,
                           speed_kms: float, now: datetime | None = None) -> float:
    """某类地震波还有多少秒到达。负数 = 已经到达。"""
    now = now or datetime.now(tz=origin_time.tzinfo)
    elapsed = (now - origin_time).total_seconds()
    return distance_km / speed_kms - elapsed


def wave_arrival_time(distance_km: float, origin_time: datetime, speed_kms: float) -> datetime:
    """某类地震波的预计到达时刻。"""
    return origin_time + timedelta(seconds=distance_km / speed_kms)


def s_wave_eta_seconds(distance_km: float, origin_time: datetime,
                       now: datetime | None = None) -> float:
    """S 波（主要震动）预计到达剩余秒数。"""
    return wave_remaining_seconds(distance_km, origin_time, S_WAVE_SPEED_KMS, now)
