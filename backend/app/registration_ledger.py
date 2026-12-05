"""登记请求台账与字段规则路由状态（持久化在业务库同一个 sqlite 文件中）。

* ``registration_requests``：每个提交请求一条，保存请求编号、入口通道、使用的
  字段规则版本、落账条目、回执编号与原始响应，支持“响应丢失后查询已保存还是
  待续办”以及同请求重放不重复建号。
* ``field_rule_routing``：按 ``(module, channel)`` 记录当前生效的规则版本，
  回退只改被点名的设备模块。
* ``field_rule_events``：上线/回退审计轨迹。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from app import field_rules as fr


def db_path() -> Path:
    return Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))


class RegistrationLedger:
    def __init__(self) -> None:
        self.path = db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            self._ensure_schema(conn)

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS registration_requests (
                request_key TEXT PRIMARY KEY,
                receipt_no TEXT UNIQUE,
                module TEXT NOT NULL,
                channel TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                missing_json TEXT,
                entry_id INTEGER,
                registration_no TEXT,
                biz_ref TEXT,
                rule_version TEXT NOT NULL,
                http_status INTEGER,
                response_json TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS field_rule_routing (
                module TEXT NOT NULL,
                channel TEXT NOT NULL,
                version TEXT NOT NULL,
                operator TEXT,
                reason TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (module, channel)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS field_rule_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                module TEXT NOT NULL,
                channel TEXT,
                action TEXT NOT NULL,
                from_version TEXT,
                to_version TEXT,
                operator TEXT,
                reason TEXT,
                created_at REAL NOT NULL
            )
            """
        )

    def connect(self) -> sqlite3.Connection:
        # 每次连接都按当前环境变量解析路径，便于测试在导入后切换隔离库。
        path = db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        self._ensure_schema(conn)
        return conn

    # ------------------------------------------------------------------ routing
    def routing_map(self) -> dict[tuple[str, str], str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT module, channel, version FROM field_rule_routing"
            ).fetchall()
        return {(row["module"], row["channel"]): row["version"] for row in rows}

    def active_version(self, module: str, channel: str) -> str:
        routing = self.routing_map()
        if (module, channel) in routing:
            return routing[(module, channel)]
        if (module, fr.CHANNEL_ALL) in routing:
            return routing[(module, fr.CHANNEL_ALL)]
        return fr.V1

    def active_routing(self, module: str) -> dict[str, str]:
        return {
            fr.CHANNEL_TYPED: self.active_version(module, fr.CHANNEL_TYPED),
            fr.CHANNEL_RESOURCE: self.active_version(module, fr.CHANNEL_RESOURCE),
        }

    def set_routing(
        self,
        module: str,
        version: str,
        channels: list[str] | tuple[str, ...] | None = None,
        *,
        action: str = "activate",
        operator: str | None = None,
        reason: str | None = None,
    ) -> dict[str, str]:
        targets = list(channels) if channels else [fr.CHANNEL_ALL]
        now = time.time()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for channel in targets:
                previous = conn.execute(
                    "SELECT version FROM field_rule_routing WHERE module=? AND channel=?",
                    (module, channel),
                ).fetchone()
                from_version = previous["version"] if previous else fr.V1
                conn.execute(
                    """
                    INSERT INTO field_rule_routing(module, channel, version, operator, reason, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(module, channel) DO UPDATE SET
                        version=excluded.version,
                        operator=excluded.operator,
                        reason=excluded.reason,
                        updated_at=excluded.updated_at
                    """,
                    (module, channel, version, operator, reason, now),
                )
                conn.execute(
                    """
                    INSERT INTO field_rule_events(module, channel, action, from_version, to_version,
                                                 operator, reason, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (module, channel, action, from_version, version, operator, reason, now),
                )
        return self.active_routing(module)

    def rollback(
        self,
        module: str,
        channels: list[str] | tuple[str, ...] | None = None,
        *,
        operator: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """把指定模块的字段处理路由退回 v1；不触碰其他模块与任何业务行。"""
        targets = list(channels) if channels else [fr.CHANNEL_TYPED, fr.CHANNEL_RESOURCE, fr.CHANNEL_ALL]
        now = time.time()
        changed: list[dict[str, Any]] = []
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for channel in targets:
                row = conn.execute(
                    "SELECT version FROM field_rule_routing WHERE module=? AND channel=?",
                    (module, channel),
                ).fetchone()
                from_version = row["version"] if row else fr.V1
                if row is not None:
                    conn.execute(
                        "UPDATE field_rule_routing SET version=?, operator=?, reason=?, updated_at=? "
                        "WHERE module=? AND channel=?",
                        (fr.V1, operator, reason or "值班员要求回退设备字段处理", now, module, channel),
                    )
                conn.execute(
                    """
                    INSERT INTO field_rule_events(module, channel, action, from_version, to_version,
                                                   operator, reason, created_at)
                    VALUES (?, ?, 'rollback', ?, ?, ?, ?, ?)
                    """,
                    (module, channel, from_version, fr.V1, operator,
                     reason or "值班员要求回退设备字段处理", now),
                )
                if from_version != fr.V1:
                    changed.append({"channel": channel, "from_version": from_version, "to_version": fr.V1})
        return {"module": module, "active": self.active_routing(module), "changed": changed}

    def events(self, module: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if module:
                rows = conn.execute(
                    "SELECT * FROM field_rule_events WHERE module=? ORDER BY id DESC LIMIT ?",
                    (module, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM field_rule_events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- request ledger
    @staticmethod
    def new_receipt_no() -> str:
        return "RCPT-" + uuid.uuid4().hex[:12].upper()

    def save_request(
        self,
        *,
        request_key: str,
        module: str,
        channel: str,
        payload: dict[str, Any],
        payload_hash: str,
        status: str,
        rule_version: str,
        missing: list[str] | None = None,
        entry_id: int | None = None,
        registration_no: str | None = None,
        biz_ref: str | None = None,
        http_status: int | None = None,
        response: dict[str, Any] | None = None,
        receipt_no: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        existing = self.get_request(request_key)
        receipt = receipt_no or (existing["receipt_no"] if existing and existing.get("receipt_no") else self.new_receipt_no())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO registration_requests(
                    request_key, receipt_no, module, channel, payload_hash, payload_json, status,
                    missing_json, entry_id, registration_no, biz_ref, rule_version, http_status,
                    response_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_key) DO UPDATE SET
                    receipt_no=excluded.receipt_no,
                    module=excluded.module,
                    channel=excluded.channel,
                    payload_hash=excluded.payload_hash,
                    payload_json=excluded.payload_json,
                    status=excluded.status,
                    missing_json=excluded.missing_json,
                    entry_id=excluded.entry_id,
                    registration_no=excluded.registration_no,
                    biz_ref=excluded.biz_ref,
                    rule_version=excluded.rule_version,
                    http_status=excluded.http_status,
                    response_json=excluded.response_json,
                    updated_at=excluded.updated_at
                """,
                (
                    request_key,
                    receipt,
                    module,
                    channel,
                    payload_hash,
                    json.dumps(payload, ensure_ascii=False),
                    status,
                    json.dumps(missing or [], ensure_ascii=False),
                    entry_id,
                    registration_no,
                    biz_ref,
                    rule_version,
                    http_status,
                    json.dumps(response, ensure_ascii=False) if response is not None else None,
                    now,
                    now,
                ),
            )
        return self.get_request(request_key)  # type: ignore[return-value]

    def mark_completed(self, request_key: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE registration_requests SET completed_at=?, updated_at=? WHERE request_key=?",
                (time.time(), time.time(), request_key),
            )

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["missing"] = json.loads(data.get("missing_json") or "[]")
        data["payload"] = json.loads(data.get("payload_json") or "{}")
        data["response"] = json.loads(data["response_json"]) if data.get("response_json") else None
        return data

    def get_request(self, request_key: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM registration_requests WHERE request_key=?", (request_key,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM registration_requests WHERE receipt_no=?", (receipt_no,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_by_biz_ref(self, biz_ref: str) -> dict[str, Any] | None:
        """按业务首字段值（如传感器编号 S31）定位最近一条请求台账。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM registration_requests WHERE biz_ref=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (biz_ref,),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def find_binding(self, ref: str) -> dict[str, Any] | None:
        """按请求编号、回执编号或业务字段值定位台账绑定。"""
        return (
            self.get_request(ref)
            or self.get_receipt(ref)
            or self.get_by_biz_ref(ref)
        )

    def version_for_entry(self, module: str, entry_id: int) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT rule_version FROM registration_requests WHERE module=? AND entry_id=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (module, entry_id),
            ).fetchone()
        return row["rule_version"] if row else None

    def list_requests(self, module: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if module:
                rows = conn.execute(
                    "SELECT * FROM registration_requests WHERE module=? ORDER BY updated_at DESC LIMIT ?",
                    (module, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM registration_requests ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._row_to_dict(row) for row in rows]


ledger = RegistrationLedger()
