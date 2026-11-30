#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地自检：真实抓取 + 判定冒烟 + 推送文案预览（不推送）。

    python selftest.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "watcher"))

from geo import estimate_intensity, haversine_km           # noqa: E402
from main import EarthquakeWatcher, compose_message, load_config   # noqa: E402
from sources import CST, Event                            # noqa: E402

CFG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watcher", "config.yaml")

# 预览用的监控点（大连）——只影响本脚本输出，不影响你的实际配置
PREVIEW_LAT, PREVIEW_LON = 38.9122, 121.6022


def show(title: str, body: str) -> None:
    print(f"      标题: {title}")
    for ln in body.splitlines():
        print(f"      │ {ln}")


def main() -> int:
    cfg = load_config(CFG)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        watcher = EarthquakeWatcher(cfg, os.path.join(tmp, "state.db"), dry_run=True)
        watcher.store.kv_set("bootstrapped", "selftest")

        print("=== 1) 各数据源真实抓取 ===")
        for source in watcher.sources:
            try:
                events = source["adapter"](source, source["label"])
                print(f"  ✅ [{source['key']:<20}] {source['label']:<28} 取得 {len(events)} 条")
                for e in events[:2]:
                    print(f"        {e.origin_time:%Y-%m-%d %H:%M:%S} M{e.mag:<4} {e.place}"
                          f"  (#{e.report_num} {e.kind} / {e.source_short})")
            except Exception as exc:
                print(f"  ❌ [{source['key']:<20}] {exc}")

        now = datetime.now(tz=CST)
        cases = [
            ("近处预警 M5.0（大连金州）", Event("ICL", "eew", "T1", 1, now - timedelta(seconds=8),
                                          "辽宁大连市金州区", 38.98, 121.80, 5.0, 10, 6.0,
                                          source_short="成都减灾所 ICL")),
            ("中距预警 M6.0（山东烟台）", Event("Wolfx", "eew", "T2", 3, now - timedelta(seconds=60),
                                          "山东烟台市", 37.45, 121.45, 6.0, 15, 5.5,
                                          source_short="国家台网 CENC")),
            ("远处 M9.9（千岛群岛）", Event("JMA", "eew", "T3", 17, now - timedelta(seconds=30),
                                        "千島列島", 48.20, 153.40, 9.9, 140, 7,
                                        source_short="JMA")),
            ("速报 M4.4（辽宁营口）", Event("CENC", "report", "T4", 1, now - timedelta(minutes=25),
                                        "辽宁营口市", 40.67, 122.23, 4.4, 10, None,
                                        source_short="国家台网·正式测定")),
        ]

        print("\n=== 2) 判定 + 分级（单位置：家 38.9122/121.6022）===")
        watcher.locations = [{"name": "家", "lat": PREVIEW_LAT, "lon": PREVIEW_LON}]
        for name, event in cases:
            push, reason, dist, intensity, _ = watcher.decide(event)
            line = f"  {name:<26} -> {'推送' if push else '跳过'}({reason}) 距{dist:.0f}km 烈度{intensity:.1f}"
            if push:
                level, extra = watcher.pick_level(event, dist, intensity)
                line += f" level={level} {extra}"
            print(line)

        print("\n=== 3) 单元置文案预览 ===")
        for name, event in cases:
            dist = haversine_km(PREVIEW_LAT, PREVIEW_LON, event.lat, event.lon)
            title, body = compose_message(event, dist, estimate_intensity(event.mag, dist))
            print(f"\n  【{name}】")
            show(title, body)

        print("\n=== 4) 多位置：同一次地震分别对两个位置判定 ===")
        watcher.locations = [
            {"name": "家", "lat": PREVIEW_LAT, "lon": PREVIEW_LON, "radius_km": 300, "min_intensity": 2.5},
            {"name": "公司", "lat": 39.0500, "lon": 121.6500, "radius_km": 120, "min_intensity": 3.0},
        ]
        event = cases[0][1]
        for hit in watcher.evaluate(event):
            print(f"  {hit.name:<4} 距{hit.distance:>4.0f}km 烈度{hit.intensity:.1f} -> "
                  f"{'命中' if hit.hit else '不命中'}({hit.reason})")

        pushed = [h for h in watcher.evaluate(event) if h.hit]
        if pushed:
            primary = max(pushed, key=lambda h: (h.intensity, -h.distance))
            others = [h for h in pushed if h is not primary]
            title, body = compose_message(event, primary.distance, primary.intensity,
                                          loc_name=primary.name, others=others)
            print(f"\n  【推送给用户的那一条】")
            show(title, body)
        else:
            print("  （两个位置都不命中，不会推送）")

        print("\n=== 5) 幂等去重 ===")
        e = Event("ICL", "eew", "DUP", 1, now - timedelta(seconds=5), "测试", 38.9, 121.6, 5.0)
        watcher.handle_event(e)
        watcher.handle_event(e)
        print(f"  同一事件处理两次后 seen={watcher.store.seen(e.dedupe_key)}（应为 True）")

    watcher.store.close()
    print("\n自检完成 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
