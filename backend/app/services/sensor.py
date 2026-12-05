"""传感器注册领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

传感器是分批上线设备字段处理的唯一模块：注册确认时必须使用该条登记落账时
记录的字段规则版本核验“安装桥段”依据；依据不足时返回可补核提示，且不会让
其他版本的规则把桥段解释成别处。
"""
from __future__ import annotations

from typing import Any

from app import field_rules as fr
from app.registration_ledger import ledger
from app.services.base import BaseModuleService
from app.store import store


class SensorService(BaseModuleService):
    MODULE = "sensor"
    ENTITY = "传感器"
    OPERATION_TERM = "注册传感器"
    ACTION_HOLD = None
    LIST_FIELDS = ["传感器编号", "安装桥段", "测量类型", "采样频率", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["传感器编号", "安装桥段", "测量类型"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"注册传感器": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _pinned_rule_version(self, entry: dict[str, Any]) -> str:
        """该条登记确认时应使用的规则版本：条目元数据优先，台账兜底，历史行按 v1。"""
        version = entry.get("field_rule_version")
        if version in fr.VERSIONS:
            return str(version)
        version = ledger.version_for_entry(self.MODULE, int(entry["id"]))
        return version if version in fr.VERSIONS else fr.V1

    def _bridge_basis_block(self, entry: dict[str, Any]) -> str | None:
        """返回可补核提示文案；依据齐备返回 None。"""
        version = self._pinned_rule_version(entry)
        rule = fr.rule_for(self.MODULE, version)
        if not rule.policy.bridge_basis_check:
            return None
        bridge_rows = store.rows("bridge_seg")
        ok, missing, _detail = fr.evaluate_bridge_basis(
            entry, bridge_rows, version=version
        )
        if ok:
            return None
        return (
            f"安装桥段缺少登记时所用「{version}」字段规则要求的字段依据（{ '；'.join(missing) }）。"
            f"登记结果（传感器编号 {entry.get('传感器编号') or entry.get('登记编号') or entry.get('id')}、"
            f"安装桥段原文「{entry.get('安装桥段') or ''}」）已保留，请经办人补核桩号/桥段段号依据后再确认；"
            f"系统按登记时的 {version} 规则核验，不会改用其他字段规则重新解释桥段。"
        )

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 最终注册确认前的桥段依据闸门：与登记时规则版本严格绑定。
        if action == "注册传感器":
            entry = store.find(self.MODULE, entry_id)
            if entry is not None:
                block_message = self._bridge_basis_block(entry)
                if block_message is not None:
                    # 不改变状态、不清行；返回 None 让资源动作接口按原结构给出
                    # ok=false 的必填/补核提示（HTTP 200）。
                    return None, block_message
        return super()._run_action(entry_id, action)
