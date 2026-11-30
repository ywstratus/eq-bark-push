#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页配置界面（标准库实现，无第三方依赖）。

提供：
    GET  /               配置页面
    GET  /api/state      当前配置 + 运行状态
    POST /api/config     保存监控位置 / 心跳频率（写回 config.yaml 并热重载）
    POST /api/geolocate  按出口 IP 取城市级坐标
    POST /api/testpush   发一条模拟预警验证链路

安全：默认不做鉴权，只适合在局域网里用。若配了 web.token，则要求
请求头 X-Token 或 ?token= 一致。不要把端口直接映射到公网。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("web")


# ---------------------------------------------------------------- 配置读写

def _apply_updates(data: Any, updates: dict[str, Any]) -> None:
    """只覆盖指定的叶子键，尽量少破坏原文件的注释和结构。"""
    for key, value in updates.items():
        if key == "locations":
            data[key] = value
        elif isinstance(value, dict) and isinstance(data.get(key), dict):
            _apply_updates(data[key], value)
        else:
            data[key] = value


def save_config(path: str, updates: dict[str, Any]) -> None:
    """写回 config.yaml。优先用 ruamel.yaml 保留注释，否则退回 PyYAML（并留一份 .bak）。"""
    backup = path + ".bak"
    if not os.path.exists(backup):
        try:
            shutil.copy2(path, backup)
            logger.info("已备份原配置到 %s", backup)
        except OSError as exc:
            logger.warning("备份配置失败: %s", exc)

    try:
        from ruamel.yaml import YAML  # type: ignore
    except ImportError:
        import yaml
        with open(path, encoding="utf-8") as fp:
            data = yaml.safe_load(fp) or {}
        _apply_updates(data, updates)
        with open(path, "w", encoding="utf-8") as fp:
            fp.write("# 本文件由网页配置界面维护（原注释备份在 config.yaml.bak）\n")
            yaml.safe_dump(data, fp, allow_unicode=True, sort_keys=False, default_flow_style=False)
        return

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)   # 输出成  「  - name: 家」 这种风格
    with open(path, encoding="utf-8") as fp:
        data = yaml.load(fp)
    if data is None:
        data = {}
    _apply_updates(data, updates)
    with open(path, "w", encoding="utf-8") as fp:
        yaml.dump(data, fp)


def _num(value: Any) -> float | int:
    """168.0 → 168，写回 YAML 时更干净。"""
    f = float(value)
    return int(f) if float(f).is_integer() else f


def _validate(locations: Any, heartbeat: Any) -> tuple[list[dict], dict]:
    """校验前端提交的内容，返回 (清洗后的 locations, heartbeat 更新)。"""
    if not isinstance(locations, list) or not locations:
        raise ValueError("至少需要保留一个监控位置")
    if len(locations) > 30:
        raise ValueError("监控位置最多 30 个")

    clean: list[dict] = []
    for idx, item in enumerate(locations, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 个位置格式不对")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"第 {idx} 个位置缺少名称")
        if len(name) > 20:
            raise ValueError(f"位置名称最多 20 个字：{name}")
        try:
            lat = float(item.get("lat"))
            lon = float(item.get("lon"))
        except (TypeError, ValueError):
            raise ValueError(f"「{name}」的经纬度必须是数字")
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            raise ValueError(f"「{name}」的经纬度超出范围")
        if abs(lat) < 1e-6 and abs(lon) < 1e-6:
            raise ValueError(f"「{name}」的经纬度不能都是 0")
        entry: dict[str, Any] = {"name": name, "lat": round(lat, 4), "lon": round(lon, 4)}
        radius = item.get("radius_km")
        if radius not in (None, ""):
            try:
                radius = float(radius)
            except (TypeError, ValueError):
                raise ValueError(f"「{name}」的半径必须是数字")
            if not (1 <= radius <= 5000):
                raise ValueError(f"「{name}」的半径应在 1~5000 km")
            entry["radius_km"] = _num(radius)
        min_int = item.get("min_intensity")
        if min_int not in (None, ""):
            try:
                min_int = float(min_int)
            except (TypeError, ValueError):
                raise ValueError(f"「{name}」的最小烈度必须是数字")
            if not (0 <= min_int <= 12):
                raise ValueError(f"「{name}」的最小烈度应在 0~12 度")
            entry["min_intensity"] = _num(min_int)
        clean.append(entry)

    hb_updates: dict[str, Any] = {}
    if isinstance(heartbeat, dict):
        if "enabled" in heartbeat:
            hb_updates["enabled"] = bool(heartbeat["enabled"])
        if "interval_hours" in heartbeat:
            try:
                hours = float(heartbeat["interval_hours"])
            except (TypeError, ValueError):
                raise ValueError("心跳间隔必须是数字")
            if not (1 <= hours <= 2000):
                raise ValueError("心跳间隔应在 1~2000 小时")
            hb_updates["interval_hours"] = _num(hours)
        ad = heartbeat.get("all_down")
        if isinstance(ad, dict):
            ad_updates: dict[str, Any] = {}
            if "enabled" in ad:
                ad_updates["enabled"] = bool(ad["enabled"])
            for key, lo, hi, label in (("after_minutes", 1, 720, "告警延迟"),
                                       ("repeat_hours", 1, 72, "重复间隔")):
                if key in ad:
                    try:
                        val = float(ad[key])
                    except (TypeError, ValueError):
                        raise ValueError(f"{label}必须是数字")
                    if not (lo <= val <= hi):
                        raise ValueError(f"{label}应在 {lo}~{hi}")
                    ad_updates[key] = _num(val)
            if ad_updates:
                hb_updates["all_down"] = ad_updates

    return clean, hb_updates


def _validate_bark(bark: Any) -> dict[str, Any] | None:
    """校验 Bark 推送通道。返回 None 表示这次不改动。"""
    if not isinstance(bark, dict) or "servers" not in bark:
        return None
    servers_raw = bark.get("servers")
    if not isinstance(servers_raw, list) or not servers_raw:
        raise ValueError("至少保留一个 Bark 通道")

    servers: list[dict[str, Any]] = []
    any_enabled = False
    for idx, item in enumerate(servers_raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 个推送通道格式不对")
        name = str(item.get("name") or f"通道{idx}").strip() or f"通道{idx}"
        if len(name) > 20:
            raise ValueError(f"通道名称最多 20 个字：{name}")
        base = str(item.get("base_url") or "").strip().rstrip("/")
        if not base:
            raise ValueError(f"「{name}」缺少服务器地址")
        if not base.startswith(("http://", "https://")):
            raise ValueError(f"「{name}」的地址必须以 http:// 或 https:// 开头")
        if len(base) > 200:
            raise ValueError(f"「{name}」的地址太长")

        keys_raw = item.get("device_keys")
        if isinstance(keys_raw, str):
            keys_raw = re.split(r"[,\s]+", keys_raw.strip())
        keys = [str(k).strip() for k in (keys_raw or []) if str(k).strip()]
        for key in keys:
            if len(key) < 4 or len(key) > 120 or " " in key:
                raise ValueError(f"「{name}」里的 key 看起来不对：{key[:12]}…")

        enabled = bool(item.get("enabled", True))
        if enabled and not keys:
            raise ValueError(f"「{name}」是启用状态，但没有填 key")
        any_enabled = any_enabled or enabled
        servers.append({"name": name, "enabled": enabled, "base_url": base, "device_keys": keys})

    if not any_enabled:
        raise ValueError("至少要启用一个推送通道，否则不会收到任何通知")
    return {"servers": servers}


# ---------------------------------------------------------------- 页面

PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>地震预警 · 监控配置</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#16181d;color:#e6e8ec;font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:18px 22px;border-bottom:1px solid #262a32}
h1{font-size:16px;font-weight:500;margin:0}
h2{font-size:14px;font-weight:500;margin:0 0 4px}
main{max-width:860px;margin:0 auto;padding:18px 16px 90px;display:grid;gap:14px}
.card{background:#1c1f26;border:1px solid #2a2f38;border-radius:12px;padding:16px 18px}
.hint{color:#8b93a1;font-size:12.5px;margin:0 0 12px}
table{width:100%;border-collapse:collapse}
th{font-weight:400;color:#8b93a1;font-size:12px;text-align:left;padding:4px 6px;white-space:nowrap}
td{padding:3px 4px}
input,select{background:#12141a;border:1px solid #333a46;color:#e6e8ec;border-radius:7px;padding:6px 8px;font:inherit;font-size:13px;width:100%}
input[type=checkbox]{width:auto;margin:0 6px 0 0;vertical-align:-2px}
input:focus,select:focus{outline:none;border-color:#4b7dde}
button{background:#232833;border:1px solid #333a46;color:#dfe3ea;border-radius:8px;padding:7px 13px;font:inherit;font-size:13px;cursor:pointer}
button:hover{border-color:#4b7dde}
button.primary{background:#2f6fdb;border-color:#2f6fdb;color:#fff}
button.primary:hover{background:#3b7ce9}
button.remove{background:transparent;border-color:transparent;color:#8b93a1;padding:4px 8px}
button.remove:hover{color:#ff6b6b}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:11px}
.pill{font-size:12.5px;color:#8b93a1;border:1px solid #333a46;border-radius:999px;padding:4px 11px;white-space:nowrap}
.pill.ok{color:#5ddba6;border-color:#2c5347}
.pill.bad{color:#ff8080;border-color:#5c2f2f}
label{display:flex;align-items:center;gap:8px;margin:9px 0;flex-wrap:wrap}
label>span:first-child{min-width:120px;color:#b7bec9;font-size:13px}
label select,label input[type=number]{width:auto;min-width:96px}
.sub{color:#8b93a1;font-size:12.5px;padding-left:128px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.sub input{width:70px;min-width:0}
.bar{position:fixed;left:0;right:0;bottom:0;background:#16181dee;border-top:1px solid #262a32;padding:12px 16px;display:flex;gap:12px;align-items:center;justify-content:center;backdrop-filter:blur(6px)}
#msg{font-size:13px;color:#8b93a1}
#msg.ok{color:#5ddba6}#msg.err{color:#ff8080}
.src{display:flex;justify-content:space-between;gap:10px;padding:5px 0;border-bottom:1px solid #242833;font-size:13px}
.src:last-child{border-bottom:0}
.src .k{color:#b7bec9}.src .v{color:#8b93a1;font-variant-numeric:tabular-nums}
.srv{border:1px solid #2a2f38;border-radius:10px;padding:10px 12px;margin-bottom:10px}
.srvhead{display:flex;align-items:center;gap:10px;margin-bottom:8px}
.srvhead .bn{width:132px;flex:none}
.srvhead label{display:flex;align-items:center;gap:6px;margin:0;font-size:13px;color:#b7bec9}
.srvhead .remove{margin-left:auto}
.srvrow{display:flex;align-items:center;gap:8px;margin-top:6px}
.srvrow>span{min-width:34px;color:#8b93a1;font-size:12.5px}
code{background:#12141a;border:1px solid #2a2f38;border-radius:4px;padding:1px 5px;font-size:12px}
a.link{color:#7aa7f0;text-decoration:none;font-size:13px}
@media(max-width:640px){.sub{padding-left:0}th:nth-child(4),td:nth-child(4),th:nth-child(5),td:nth-child(5){display:none}}
</style></head>
<body>
<header>
  <h1>地震预警 · 监控配置</h1>
  <div id="status" class="pill">连接中…</div>
</header>
<main>
  <section class="card">
    <h2>监控位置</h2>
    <p class="hint">可以加多个。同一次地震会分别对每个位置算距离和烈度，任一位置达到条件就推送；
      配了多个之后，通知里会写明「距家 19km」并在末尾列出其他命中的位置。</p>
    <table><thead><tr>
      <th style="width:22%">名称</th><th style="width:24%">纬度</th><th style="width:24%">经度</th>
      <th style="width:15%">半径km</th><th style="width:15%">最小烈度</th><th></th>
    </tr></thead><tbody id="locBody"></tbody></table>
    <div class="row">
      <button id="addLoc">+ 添加位置</button>
      <button id="geoBtn">用出口 IP 定位并添加</button>
      <a class="link" href="https://lbs.qq.com/getPoint/" target="_blank" rel="noreferrer">地图上取坐标 ↗</a>
    </div>
  </section>

  <section class="card">
    <h2>Bark 推送</h2>
    <p class="hint">默认用官方服务器 <code>https://api.day.app</code>。
      若你自建了 bark-server，把地址改成 <code>http://192.168.x.x:8080</code> 或
      <code>https://bark.你的域名</code>。换服务器后 key 要在那台服务器上重新获取；
      多个 key（比如家里人手机）用逗号分隔。</p>
    <div id="barkList"></div>
    <div class="row"><button id="addBark">+ 添加推送通道</button></div>
  </section>

  <section class="card">
    <h2>通知频率</h2>
    <label><span>服务正常心跳</span>
      <select id="hbMode">
        <option value="168">每周一次</option>
        <option value="24">每天一次</option>
        <option value="0">关闭</option>
        <option value="custom">自定义…</option>
      </select>
      <input id="hbCustom" type="number" min="1" max="2000" step="1" hidden><span id="hbUnit" hidden>小时一次</span>
    </label>
    <label><span>全源故障告警</span>
      <input type="checkbox" id="adEnabled"> 所有数据源都抓不到数据时提醒我
    </label>
    <div class="sub">持续 <input id="adAfter" type="number" min="1" max="720"> 分钟无一次成功 → 告警；
      故障持续时最多每 <input id="adRepeat" type="number" min="1" max="72"> 小时重复一次</div>
  </section>

  <section class="card">
    <h2>运行状态</h2>
    <div id="sources"></div>
  </section>
</main>
<div class="bar">
  <button class="primary" id="save">保存并立即生效</button>
  <button id="testPush">发一条测试推送</button>
  <span id="msg"></span>
</div>
<script>
const TOKEN = new URLSearchParams(location.search).get('token') || '';
const H = TOKEN ? {'X-Token': TOKEN} : {};
let state = null;

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function fmtDur(sec) {
  if (!sec) return '—';
  const d = Math.floor(sec/86400), h = Math.floor(sec%86400/3600), m = Math.floor(sec%3600/60);
  if (d) return d + ' 天 ' + h + ' 小时';
  if (h) return h + ' 小时 ' + m + ' 分';
  return m + ' 分';
}
function fmtAgo(ts) {
  if (!ts) return '从未';
  const s = Math.floor(Date.now()/1000 - ts);
  if (s < 90) return s + ' 秒前';
  if (s < 5400) return Math.floor(s/60) + ' 分钟前';
  return Math.floor(s/3600) + ' 小时前';
}

function addRow(loc) {
  const tr = document.createElement('tr');
  tr.innerHTML =
    '<td><input class="n" value="' + esc(loc && loc.name) + '" placeholder="家"></td>' +
    '<td><input class="lat" value="' + esc(loc ? loc.lat : '') + '" placeholder="38.9122" inputmode="decimal"></td>' +
    '<td><input class="lon" value="' + esc(loc ? loc.lon : '') + '" placeholder="121.6022" inputmode="decimal"></td>' +
    '<td><input class="r" value="' + esc(loc && loc.radius_km != null ? loc.radius_km : '') + '" placeholder="300" inputmode="numeric"></td>' +
    '<td><input class="i" value="' + esc(loc && loc.min_intensity != null ? loc.min_intensity : '') + '" placeholder="2.5" inputmode="decimal"></td>' +
    '<td><button class="remove" title="删除">×</button></td>';
  tr.querySelector('.remove').onclick = () => {
    if (document.querySelectorAll('#locBody tr').length <= 1) { toast('至少要保留一个位置', false); return; }
    tr.remove();
  };
  $('locBody').appendChild(tr);
}

function keysOf(s) { return s && s.device_keys ? s.device_keys.join(', ') : ''; }

function addServer(s) {
  const div = document.createElement('div');
  div.className = 'srv';
  div.innerHTML =
    '<div class="srvhead">' +
      '<input class="bn" value="' + esc(s && s.name || 'official') + '" placeholder="official">' +
      '<label><input type="checkbox" class="be"' + ((!s || s.enabled !== false) ? ' checked' : '') + '> 启用</label>' +
      '<button class="remove" title="删除">×</button>' +
    '</div>' +
    '<div class="srvrow"><span>地址</span><input class="bu" value="' +
      esc(s && s.base_url || 'https://api.day.app') + '" placeholder="https://api.day.app"></div>' +
    '<div class="srvrow"><span>Key</span><input class="bk" value="' + esc(keysOf(s)) +
      '" placeholder="key1, key2"></div>';
  div.querySelector('.remove').onclick = () => {
    if (document.querySelectorAll('#barkList .srv').length <= 1) { toast('至少保留一个推送通道', false); return; }
    div.remove();
  };
  $('barkList').appendChild(div);
}

function collect() {
  const locations = [...document.querySelectorAll('#locBody tr')].map(tr => ({
    name: tr.querySelector('.n').value.trim(),
    lat: tr.querySelector('.lat').value.trim(),
    lon: tr.querySelector('.lon').value.trim(),
    radius_km: tr.querySelector('.r').value.trim(),
    min_intensity: tr.querySelector('.i').value.trim(),
  }));
  const mode = $('hbMode').value;
  const hb = { enabled: mode !== '0' };
  if (mode === 'custom') hb.interval_hours = Number($('hbCustom').value || 168);
  else if (mode !== '0') hb.interval_hours = Number(mode);
  hb.all_down = {
    enabled: $('adEnabled').checked,
    after_minutes: Number($('adAfter').value || 15),
    repeat_hours: Number($('adRepeat').value || 6),
  };
  const bark = { servers: [...document.querySelectorAll('#barkList .srv')].map(d => ({
    name: d.querySelector('.bn').value.trim(),
    enabled: d.querySelector('.be').checked,
    base_url: d.querySelector('.bu').value.trim(),
    device_keys: d.querySelector('.bk').value.trim(),
  })) };
  return { locations, heartbeat: hb, bark };
}

function toast(text, ok) {
  const el = $('msg');
  el.textContent = text;
  el.className = ok ? 'ok' : 'err';
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.textContent = ''; el.className = ''; }, 4000);
}

async function api(path, body) {
  const res = await fetch(path, {
    method: body ? 'POST' : 'GET',
    headers: Object.assign({'Content-Type': 'application/json'}, H),
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

function render(data) {
  const rt = data.runtime;
  const st = $('status');
  const bad = rt.sources.filter(s => s.fail_streak > 0).length;
  st.textContent = (rt.all_down ? '数据源全部中断' : (bad ? bad + '/' + rt.sources.length + ' 个源异常' : '运行正常'))
                 + ' · 已运行 ' + fmtDur(rt.uptime_seconds);
  st.className = 'pill ' + (rt.all_down ? 'bad' : 'ok');

  $('locBody').innerHTML = '';
  (data.config.locations || []).forEach(addRow);

  const servers = (data.config.bark && data.config.bark.servers) || [];
  $('barkList').innerHTML = '';
  servers.forEach(addServer);
  if (!servers.length) addServer(null);

  const hb = data.config.heartbeat || {};
  const hours = Number(hb.interval_hours || 168);
  if (!hb.enabled) { $('hbMode').value = '0'; }
  else if (hours === 168) { $('hbMode').value = '168'; }
  else if (hours === 24) { $('hbMode').value = '24'; }
  else { $('hbMode').value = 'custom'; $('hbCustom').value = hours; }
  $('hbCustom').hidden = $('hbMode').value !== 'custom';
  $('hbUnit').hidden = $('hbCustom').hidden;

  const ad = hb.all_down || {};
  $('adEnabled').checked = ad.enabled !== false;
  $('adAfter').value = ad.after_minutes ?? 15;
  $('adRepeat').value = ad.repeat_hours ?? 6;

  $('sources').innerHTML = rt.sources.map(s => {
    const total = s.ok + s.fail;
    const rate = total ? Math.round(s.ok / total * 100) + '%' : '—';
    const cls = s.fail_streak > 0 ? 'bad' : 'ok';
    return '<div class="src"><span class="k">' + esc(s.label) + '</span>' +
           '<span class="v">成功率 ' + rate + ' · 最近成功 ' + fmtAgo(s.last_ok) + '</span></div>';
  }).join('') || '<div class="src"><span class="k">没有启用的数据源</span></div>';
}

async function load() {
  try { render(await api('/api/state')); }
  catch (e) { $('status').textContent = '读取失败：' + e.message; $('status').className = 'pill bad'; }
}

$('hbMode').onchange = () => {
  const custom = $('hbMode').value === 'custom';
  $('hbCustom').hidden = !custom;
  $('hbUnit').hidden = !custom;
};
$('addLoc').onclick = () => addRow({ name: '', lat: '', lon: '' });
$('addBark').onclick = () => addServer({ name: '', base_url: 'https://api.day.app', device_keys: [] });
$('geoBtn').onclick = async () => {
  try {
    const r = await api('/api/geolocate', {});
    addRow({ name: r.city || '家', lat: r.lat, lon: r.lon });
    toast('已按出口 IP 定位到 ' + (r.city || '未知') + '，记得核对后保存', true);
  } catch (e) { toast('定位失败：' + e.message, false); }
};
$('save').onclick = async () => {
  $('save').disabled = true;
  try {
    await api('/api/config', collect());
    toast('已保存并生效', true);
    await load();
  } catch (e) { toast(e.message, false); }
  finally { $('save').disabled = false; }
};
$('testPush').onclick = async () => {
  try { await api('/api/testpush', {}); toast('测试推送已发出，看手机', true); }
  catch (e) { toast('发送失败：' + e.message, false); }
};

load();
setInterval(load, 30000);
</script>
</body></html>
"""


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "eq-bark-push-web"
    watcher: Any = None
    token: str = ""

    # ---- 工具 ----
    def _authorized(self) -> bool:
        if not self.token:
            return True
        if self.headers.get("X-Token") == self.token:
            return True
        from urllib.parse import urlparse, parse_qs
        query = parse_qs(urlparse(self.path).query)
        return query.get("token", [""])[0] == self.token

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, data: dict) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("请求体不是合法 JSON")

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        logger.debug("%s - %s", self.address_string(), fmt % args)

    # ---- 路由 ----
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if not self._authorized():
            self._json(401, {"error": "需要访问口令"})
            return
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            w = self.watcher
            self._json(200, {
                "config": {
                    "locations": w.locations,
                    "heartbeat": w.cfg.get("heartbeat", {}),
                    "bark": {"servers": w.cfg.get("bark", {}).get("servers", [])},
                },
                "runtime": w.runtime_state(),
            })
        elif path == "/ping":
            self._send(200, b"pong", "text/plain")
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if not self._authorized():
            self._json(401, {"error": "需要访问口令"})
            return
        w = self.watcher
        try:
            body = self._read_json()
            if path == "/api/config":
                locations, hb = _validate(body.get("locations"), body.get("heartbeat"))
                if not w.config_path:
                    raise ValueError("当前进程没有配置文件路径，无法保存")
                updates: dict[str, Any] = {"locations": locations}
                if hb:
                    updates["heartbeat"] = hb
                bark = _validate_bark(body.get("bark"))
                if bark:
                    updates["bark"] = bark
                save_config(w.config_path, updates)
                with open(w.config_path, encoding="utf-8") as fp:
                    import yaml
                    new_cfg = yaml.safe_load(fp) or {}
                w.reload(new_cfg)
                self._json(200, {"ok": True, "locations": w.locations})
            elif path == "/api/geolocate":
                data = w.query_geoip()
                if not data:
                    raise ValueError("两个 IP 定位源都不可用，请手动填坐标")
                self._json(200, data)
            elif path == "/api/testpush":
                from geo import estimate_intensity, haversine_km
                from main import compose_message
                from sources import CST, Event
                loc = w.locations[0]
                demo = Event("TEST", "eew", "TEST", 1, datetime.now(tz=CST) - timedelta(seconds=8),
                             "辽宁大连市金州区", loc["lat"] + 0.07, loc["lon"] + 0.20, 5.0, 10, 6.0,
                             source_short="成都减灾所 ICL（测试）")
                dist = haversine_km(loc["lat"], loc["lon"], demo.lat, demo.lon)
                title, msg = compose_message(demo, dist, estimate_intensity(demo.mag, dist),
                                             loc_name=loc["name"] if len(w.locations) > 1 else None)
                results = w.bark.push(title, msg, level="critical", call=1, volume=10)
                self._json(200, {"ok": any(r.ok for r in results),
                                 "detail": [f"{r.server}: {r.detail}" for r in results]})
            else:
                self._json(404, {"error": "not found"})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            logger.exception("处理 %s 出错", path)
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})


def serve_in_thread(watcher: Any, host: str = "0.0.0.0", port: int = 8090, token: str = "") -> None:
    handler = type("BoundHandler", (Handler,), {"watcher": watcher, "token": token})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="web", daemon=True).start()
    logger.info("网页配置界面已启动：http://%s:%d%s", host, port,
                "（需要 ?token=…）" if token else "")
