#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sqlite 状态存储：幂等去重 + 运行状态 KV。

表结构：
    seen(key TEXT PRIMARY KEY, source TEXT, kind TEXT, first_seen TEXT, info TEXT)
    kv(k TEXT PRIMARY KEY, v TEXT)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen (
                key        TEXT PRIMARY KEY,
                source     TEXT,
                kind       TEXT,
                first_seen TEXT,
                info       TEXT
            );
            CREATE TABLE IF NOT EXISTS kv (
                k TEXT PRIMARY KEY,
                v TEXT
            );
            """
        )
        self._conn.commit()

    # ---------- 幂等 ----------

    def seen(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("SELECT 1 FROM seen WHERE key = ? LIMIT 1", (key,))
            return cur.fetchone() is not None

    def mark(self, key: str, source: str, kind: str, info: dict | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO seen(key, source, kind, first_seen, info) VALUES (?,?,?,?,?)",
                (key, source, kind, datetime.now().isoformat(timespec="seconds"),
                 json.dumps(info or {}, ensure_ascii=False)),
            )
            self._conn.commit()

    def prune(self, keep_days: int = 30) -> int:
        """清理过期去重记录，避免无限增长。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM seen WHERE first_seen < datetime('now', ?)",
                (f"-{keep_days} days",),
            )
            self._conn.commit()
            return cur.rowcount

    # ---------- KV ----------

    def kv_get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            cur = self._conn.execute("SELECT v FROM kv WHERE k = ?", (key,))
            row = cur.fetchone()
            return row[0] if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, value),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
