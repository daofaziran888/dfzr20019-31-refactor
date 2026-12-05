"""共用字段规则：类型化登记（``/api/intake/{module}``）与资源登记
（``POST /api/{module}``）共用同一份字段定义、必填顺序与版本化处理策略。

规则版本
--------
``v1`` 是线上原有字段契约：八个原中文字段、前三个必填，任何折算/截取都不
存在，行为与历史接口完全一致。

``v2`` 是分批上线的“设备字段处理”规则。分批期间只有 ``sensor``（设备模块）
的规则存在差异：

* 字段名与必填集合与 v1 完全相同——两个入口继续接收设备原有的中文安装资料；
* 登记时只做**派生**（从“安装桥段”文本中提取桩号/桥段依据），绝不回写、
  折算或截取已确认的“传感器编号”和“安装桥段”；
* 传感器注册确认时，必须使用该条登记落账时记录的规则版本核验安装桥段依据；
  依据不足时返回可补核结果，不得改用其他版本把桥段解释成别处。

回退按模块进行：路由状态保存在登记台账库中，``sensor`` 回退只改 sensor 的
版本路由，其他模块始终保持 v1，也不会清除任何已落账/已确认的行。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

V1 = "v1"
V2 = "v2"
VERSIONS = (V1, V2)

CHANNEL_TYPED = "typed"
CHANNEL_RESOURCE = "resource"
CHANNEL_ALL = "*"
CHANNELS = (CHANNEL_TYPED, CHANNEL_RESOURCE)

DEVICE_MODULE = "sensor"

# 控制键：同一请求在两个入口上可能携带的幂等/回执线索（不属于业务中文字段）。
CONTROL_KEYS = (
    "request_id",
    "request_key",
    "idempotency_key",
    "client_request_id",
    "请求编号",
    "请求单号",
    "幂等键",
    "幂等编号",
    "回执编号",
)
CONTROL_HEADERS = (
    "x-idempotency-key",
    "idempotency-key",
    "x-request-id",
    "x-request-key",
    "x-request-no",
)

# 安装桥段中可核验的桩号，如 K12+300 / k12+300。
BRIDGE_STAKE_RE = re.compile(r"[Kk]\s*\d+\s*\+\s*\d{1,3}")
# 形如 “三号桥段”“3号桥段” 的段次表述（仅作派生依据，不回写原文）。
SEGMENT_ORDINAL_RE = re.compile(r"[第]?\s*([0-9]{1,3}|[一二三四五六七八九十百]+)\s*号?\s*桥段")


@dataclass(frozen=True)
class FieldSpec:
    """一个登记字段：``name`` 是模型内部名，``alias`` 是线上原中文字段名。"""

    name: str
    alias: str
    required: bool = False
    min_length: int = 1


@dataclass(frozen=True)
class RulePolicy:
    """版本化处理策略；字段契约不变时差异只体现在处理/确认环节。"""

    bridge_basis_check: bool = False
    derive_bridge_basis: bool = False
    label: str = "原字段规则"
    note: str = ""


@dataclass(frozen=True)
class ModuleRule:
    module: str
    entity: str
    version: str
    fields: tuple[FieldSpec, ...]
    policy: RulePolicy = field(default_factory=RulePolicy)

    @property
    def aliases(self) -> list[str]:
        return [spec.alias for spec in self.fields]

    @property
    def required_aliases(self) -> list[str]:
        return [spec.alias for spec in self.fields if spec.required]

    def spec_for_alias(self, alias: str) -> FieldSpec | None:
        return next((spec for spec in self.fields if spec.alias == alias), None)

    def public(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "label": self.policy.label,
            "note": self.policy.note,
            "fields": [
                {
                    "name": spec.name,
                    "alias": spec.alias,
                    "required": spec.required,
                    "min_length": spec.min_length if spec.required else None,
                }
                for spec in self.fields
            ],
            "required": self.required_aliases,
            "bridge_basis_check": self.policy.bridge_basis_check,
            "derive_bridge_basis": self.policy.derive_bridge_basis,
        }


def _common_fields(start: int = 5) -> list[tuple[str, str, bool]]:
    return [
        (f"field_{start}", "登记编号", False),
        (f"field_{start + 1}", "负责人", False),
        (f"field_{start + 2}", "生效版本", False),
        (f"field_{start + 3}", "备注说明", False),
    ]


# 每个模块前四个字段：前三个必填，第四个为模块专有可选项；后四个为通用字段。
_MODULE_FIELD_TABLE: dict[str, tuple[str, list[tuple[str, str, bool]]]] = {
    "sensor": (
        "传感器",
        [
            ("field_1", "传感器编号", True),
            ("field_2", "安装桥段", True),
            ("field_3", "测量类型", True),
            ("field_4", "采样频率", False),
        ],
    ),
    "bridge_seg": (
        "桥段",
        [
            ("field_1", "段号", True),
            ("field_2", "起点桩号", True),
            ("field_3", "终点桩号", True),
            ("field_4", "结构类型", False),
        ],
    ),
    "raw_reading": (
        "原始读数",
        [
            ("field_1", "传感器编号", True),
            ("field_2", "采集时刻", True),
            ("field_3", "数值", True),
            ("field_4", "单位", False),
        ],
    ),
    "agg_batch": (
        "归集批次",
        [
            ("field_1", "覆盖桥段", True),
            ("field_2", "时间窗口", True),
            ("field_3", "采读数", True),
            ("field_4", "批次状态", False),
        ],
    ),
    "anomaly_detect": (
        "异常检测",
        [
            ("field_1", "批次编号", True),
            ("field_2", "异常类型", True),
            ("field_3", "偏离阈值", True),
            ("field_4", "发生时段", False),
        ],
    ),
    "push_target": (
        "推送目标",
        [
            ("field_1", "平台名称", True),
            ("field_2", "接口地址", True),
            ("field_3", "数据格式", True),
            ("field_4", "鉴权方式", False),
        ],
    ),
    "delivery": (
        "投递任务",
        [
            ("field_1", "目标平台", True),
            ("field_2", "批次编号", True),
            ("field_3", "推送状态", True),
            ("field_4", "投递时刻", False),
        ],
    ),
    "retry_queue": (
        "重试队列",
        [
            ("field_1", "原投递编号", True),
            ("field_2", "失败原因", True),
            ("field_3", "已重试次数", True),
            ("field_4", "下次重试", False),
        ],
    ),
    "filter_rule": (
        "过滤规则",
        [
            ("field_1", "规则名称", True),
            ("field_2", "适用桥段", True),
            ("field_3", "筛选条件", True),
            ("field_4", "处理动作", False),
        ],
    ),
    "calibration": (
        "校准记录",
        [
            ("field_1", "传感器编号", True),
            ("field_2", "校准方法", True),
            ("field_3", "校准系数", True),
            ("field_4", "校准日期", False),
        ],
    ),
    "quality_flag": (
        "数据标记",
        [
            ("field_1", "原始读数编号", True),
            ("field_2", "标记类型", True),
            ("field_3", "标记理由", True),
            ("field_4", "标记人", False),
        ],
    ),
    "transform": (
        "数据转换",
        [
            ("field_1", "规则名称", True),
            ("field_2", "输入格式", True),
            ("field_3", "输出格式", True),
            ("field_4", "转换脚本", False),
        ],
    ),
    "scada_link": (
        "SCADA链路",
        [
            ("field_1", "链路名称", True),
            ("field_2", "远端地址", True),
            ("field_3", "通讯协议", True),
            ("field_4", "心跳间隔", False),
        ],
    ),
    "threshold_cfg": (
        "阈值配置",
        [
            ("field_1", "方案名称", True),
            ("field_2", "适用桥段", True),
            ("field_3", "位移上限", True),
            ("field_4", "频率上限", False),
        ],
    ),
    "periodic": (
        "周期采集",
        [
            ("field_1", "计划名称", True),
            ("field_2", "传感器列表", True),
            ("field_3", "采集间隔", True),
            ("field_4", "起止时段", False),
        ],
    ),
    "event_log": (
        "事件日志",
        [
            ("field_1", "事件类型", True),
            ("field_2", "涉及链路", True),
            ("field_3", "事件描述", True),
            ("field_4", "记录时刻", False),
        ],
    ),
    "dispatch_lease": (
        "处理租约",
        [
            ("field_1", "批次编号", True),
            ("field_2", "领取方", True),
            ("field_3", "租约到期", True),
            ("field_4", "完成标识", False),
        ],
    ),
    "stats": (
        "运行统计",
        [
            ("field_1", "统计时段", True),
            ("field_2", "接收读数", True),
            ("field_3", "异常批数", True),
            ("field_4", "投递成功率", False),
        ],
    ),
}


def _build_rule(module: str, entity: str, table: list[tuple[str, str, bool]], version: str,
                policy: RulePolicy) -> ModuleRule:
    specs = tuple(
        FieldSpec(name=name, alias=alias, required=required, min_length=1 if required else 0)
        for name, alias, required in [*table, *_common_fields()]
    )
    return ModuleRule(module=module, entity=entity, version=version, fields=specs, policy=policy)


#: 每个模块可用的规则版本。只有 sensor 的 v2 带设备字段处理差异。
RULE_CATALOG: dict[str, dict[str, ModuleRule]] = {}
for _module, (_entity, _table) in _MODULE_FIELD_TABLE.items():
    RULE_CATALOG[_module] = {
        V1: _build_rule(
            _module,
            _entity,
            _table,
            V1,
            RulePolicy(label="原字段规则", note="线上原有中文字段契约，行为保持不变"),
        )
    }
    if _module == DEVICE_MODULE:
        RULE_CATALOG[_module][V2] = _build_rule(
            _module,
            _entity,
            _table,
            V2,
            RulePolicy(
                label="分批上线设备字段规则",
                note="中文字段不变；登记时派生安装桥段依据，确认时按登记版本核验依据",
                bridge_basis_check=True,
                derive_bridge_basis=True,
            ),
        )
    else:
        # 其他模块即便出现 v2 路由，字段处理也与 v1 相同：回退/切换都不影响它们。
        RULE_CATALOG[_module][V2] = _build_rule(
            _module,
            _entity,
            _table,
            V2,
            RulePolicy(label="字段规则（无设备处理差异）", note="该模块未参与设备字段分批上线"),
        )


def known_modules() -> list[str]:
    return sorted(RULE_CATALOG)


def known_versions(module: str) -> list[str]:
    return list(RULE_CATALOG.get(module, {}))


def rule_for(module: str, version: str | None = None) -> ModuleRule:
    """取模块在指定版本下的字段规则；未知版本回退 v1（绝不抛错打断登记）。"""
    versions = RULE_CATALOG.get(module)
    if versions is None:
        raise KeyError(f"未知业务模块：{module}")
    if version and version in versions:
        return versions[version]
    return versions[V1]


def is_known_version(module: str, version: str) -> bool:
    return version in RULE_CATALOG.get(module, {})


def canonical_fingerprint(values: dict[str, Any]) -> str:
    """同一请求内容的稳定指纹：忽略键顺序与控制键，中文按原样参与。"""
    import hashlib
    import json

    cleaned = {
        str(k): ("" if v is None else v)
        for k, v in values.items()
        if str(k) not in CONTROL_KEYS
    }
    encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def strip_control_keys(values: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in (values or {}).items() if k not in CONTROL_KEYS}


def extract_control_key(
    *,
    headers: Any | None = None,
    query: Any | None = None,
    top_level: dict[str, Any] | None = None,
    values: dict[str, Any] | None = None,
) -> str | None:
    """按 头 -> 顶层信封 -> 查询参数 -> 报文体 的顺序找幂等/回执请求编号。"""

    def _pick(source: dict[str, Any] | None, keys: tuple[str, ...]) -> str | None:
        if not source:
            return None
        for key in keys:
            value = source.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return None

    if headers is not None:
        try:
            header_map = {k.lower(): v for k, v in headers.items()}
        except Exception:  # pragma: no cover - 防御不同 Mapping 实现
            header_map = {}
        found = _pick(header_map, CONTROL_HEADERS)
        if found:
            return found
    found = _pick(top_level, CONTROL_KEYS)
    if found:
        return found
    if query is not None:
        try:
            query_map = {k: v for k, v in query.items()}
        except Exception:  # pragma: no cover
            query_map = {}
        found = _pick(query_map, CONTROL_KEYS + CONTROL_HEADERS)
        if found:
            return found
    found = _pick(values, CONTROL_KEYS)
    if found:
        return found
    return None


def derive_bridge_basis(install_bridge: str | None) -> dict[str, Any]:
    """从“安装桥段”原文派生可核验依据。

    只产出派生信息（桩号/段次），调用方不得用结果覆盖原文字段。
    """
    raw = str(install_bridge or "").strip()
    stakes = [match.group(0).replace(" ", "") for match in BRIDGE_STAKE_RE.finditer(raw)]
    ordinals = [match.group(0).strip() for match in SEGMENT_ORDINAL_RE.finditer(raw)]
    return {
        "安装桥段原文": raw,
        "桩号依据": stakes,
        "段次表述": ordinals,
    }


def evaluate_bridge_basis(
    entry: dict[str, Any],
    bridge_rows: list[dict[str, Any]] | None = None,
    *,
    version: str = V2,
) -> tuple[bool, list[str], dict[str, Any]]:
    """按登记时的规则版本核验安装桥段是否具备字段依据。

    返回 ``(是否齐备, 缺失依据说明, 核验明细)``。v1 只要求字段非空（登记时
    已校验），因此始终齐备；v2 要求原文含可核验桩号，或能对应到已登记桥段
    （``bridge_seg``）的段号/桩号，避免另一套规则把桥段解释成别处。
    """
    rule = rule_for(DEVICE_MODULE, version)
    raw = str(entry.get("安装桥段") or "").strip()
    basis = derive_bridge_basis(raw)
    if not rule.policy.bridge_basis_check:
        return True, [], {"rule_version": version, **basis}

    matched: list[str] = list(basis["桩号依据"])
    if bridge_rows:
        for row in bridge_rows:
            segment_no = str(row.get("段号") or "").strip()
            if segment_no and segment_no in raw:
                matched.append(f"桥段段号:{segment_no}")
            for stake_field in ("起点桩号", "终点桩号"):
                stake = str(row.get(stake_field) or "").strip()
                if stake and stake in raw:
                    matched.append(f"{stake_field}:{stake}")

    if matched:
        return True, [], {"rule_version": version, "matched_basis": matched, **basis}

    missing = ["安装桥段（缺少登记规则要求的可核验字段依据：需包含 Kxx+xxx 桩号，或对应已登记桥段的段号/桩号）"]
    return False, missing, {"rule_version": version, "matched_basis": [], **basis}
