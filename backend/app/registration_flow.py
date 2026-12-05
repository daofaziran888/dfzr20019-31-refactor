"""两个登记入口共用的字段处理与回执流程。

类型化入口（``/api/intake/{module}``）与资源入口（``POST /api/{module}``）
都把中文报文字段交给这里：

1. 按 ``(module, channel)`` 解析当前生效的字段规则版本（可按设备模块回退）；
2. 识别同一请求的幂等编号（请求头/控制字段/“登记编号”），同请求同内容重放
   原回执与原条目，绝不另建登记编号；同编号不同内容返回 409；
3. 用共用字段规则做必填核验，缺失时台账记为“待续办”，由各入口按原契约
   渲染（类型化 422 ``{"missing": [...]}``，资源端 200 提示缺少字段）；
4. 合法提交经领域服务落账，条目上记录所用规则版本，台账保存回执与原始响应；
5. 传感器 v2 只派生安装桥段依据，不改写已确认的设备编号/桥段原文。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException

from app import field_rules as fr
from app.registration_ledger import ledger
from app.services import service_for

STATUS_SAVED = "已保存"
STATUS_PENDING = "待续办"


@dataclass
class SubmitResult:
    kind: str  # "saved" | "replay" | "missing"
    module: str
    channel: str
    version: str
    request_key: str
    body: dict[str, Any] | None = None
    missing: list[str] = field(default_factory=list)
    receipt: dict[str, Any] | None = None
    replay: bool = False


def _request_parts(request: Any | None) -> tuple[Any, Any]:
    if request is None:
        return None, None
    return getattr(request, "headers", None), getattr(request, "query_params", None)


def resolve_request_key(
    module: str,
    values: dict[str, Any],
    request: Any | None = None,
    *,
    top_level: dict[str, Any] | None = None,
    explicit_key: str | None = None,
) -> str:
    headers, query = _request_parts(request)
    key = explicit_key or fr.extract_control_key(
        headers=headers, query=query, top_level=top_level, values=values
    )
    if key:
        return key
    registration_no = str(values.get("登记编号") or "").strip()
    if registration_no:
        # 以登记编号作为业务请求编号，保证客户端丢失回执后重提同一安装资料时
        # 命中同一条登记，而不是再生成一个编号。
        return registration_no
    if module == fr.DEVICE_MODULE:
        # 传感器的“传感器编号”就是设备登记身份；客户端只重提设备安装资料
        # （未带登记编号/请求头）时，同一设备的重复提交也必须回到同一条登记。
        # 加模块前缀避免与其他模块同名字段的台账主键冲突。
        device_code = str(values.get("传感器编号") or "").strip()
        if device_code:
            return f"device:{module}:{device_code}"
    return "REQ-" + ledger.new_receipt_no().split("-", 1)[1]


def _biz_ref(module: str, values: dict[str, Any]) -> str | None:
    rule = fr.rule_for(module)
    if rule.required_aliases:
        first = rule.required_aliases[0]
        value = str(values.get(first) or "").strip()
        if value:
            return value
    return None


def submit_registration(
    module: str,
    channel: str,
    raw_values: dict[str, Any],
    request: Any | None = None,
    *,
    top_level: dict[str, Any] | None = None,
    explicit_key: str | None = None,
) -> SubmitResult:
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")

    values = fr.strip_control_keys(dict(raw_values or {}))
    version = ledger.active_version(module, channel)
    rule = fr.rule_for(module, version)
    request_key = resolve_request_key(
        module, values, request, top_level=top_level, explicit_key=explicit_key
    )
    fingerprint = fr.canonical_fingerprint(values)

    # 1) 幂等：同一请求编号已有台账记录。
    prior = ledger.get_request(request_key)
    if prior is not None and prior.get("status") == STATUS_SAVED:
        if prior.get("payload_hash") != fingerprint:
            raise HTTPException(
                status_code=409,
                detail=f"请求编号「{request_key}」已用于另一份登记资料，不能重复登记",
            )
        stored_response = prior.get("response") or {
            "ok": True,
            "message": f"{service.ENTITY}已登记",
            "entry": service.get_entry(prior["entry_id"]) if prior.get("entry_id") else None,
        }
        return SubmitResult(
            kind="replay",
            module=module,
            channel=channel,
            version=prior.get("rule_version") or version,
            request_key=request_key,
            body=stored_response,
            receipt=prior,
            replay=True,
        )

    # 2) 共用字段规则必填核验（与各领域服务 REQUIRED_FIELDS 同源一致）。
    missing = [
        alias
        for alias in rule.required_aliases
        if not str(values.get(alias) or "").strip()
    ]
    biz_ref = _biz_ref(module, values)

    if missing:
        # 待续办：保留请求与缺项，经办人补全后可用同一请求编号继续，
        # 不会借用任何其他请求的回执办结。
        receipt_row = ledger.save_request(
            request_key=request_key,
            module=module,
            channel=channel,
            payload=values,
            payload_hash=fingerprint,
            status=STATUS_PENDING,
            rule_version=version,
            missing=missing,
            biz_ref=biz_ref,
        )
        return SubmitResult(
            kind="missing",
            module=module,
            channel=channel,
            version=version,
            request_key=request_key,
            missing=missing,
            receipt=receipt_row,
        )

    # 3) 合法提交落账（领域服务仍按其字段骨架写入，行为与原入口一致）。
    entry, service_missing = service.create_entry(values)
    if service_missing:  # 理论上不会发生：共用规则与服务必填集一致
        receipt_row = ledger.save_request(
            request_key=request_key,
            module=module,
            channel=channel,
            payload=values,
            payload_hash=fingerprint,
            status=STATUS_PENDING,
            rule_version=version,
            missing=service_missing,
            biz_ref=biz_ref,
        )
        return SubmitResult(
            kind="missing",
            module=module,
            channel=channel,
            version=version,
            request_key=request_key,
            missing=service_missing,
            receipt=receipt_row,
        )

    # 4) 记录该条登记使用的字段规则版本与请求/回执绑定（内部审计 + 确认 pin 版本）。
    meta: dict[str, Any] = {
        "field_rule_version": version,
        "rule_channel": channel,
        "request_key": request_key,
    }
    if module == fr.DEVICE_MODULE and rule.policy.derive_bridge_basis:
        # 派生依据单独存放，绝不覆盖“安装桥段”原文或“传感器编号”。
        meta["field_basis"] = fr.derive_bridge_basis(values.get("安装桥段"))
    stamped = service.patch_registration_meta(entry["id"], meta) or entry
    entry = stamped

    receipt_no = ledger.new_receipt_no()
    body = {"ok": True, "message": f"{service.ENTITY}已登记", "entry": entry}
    receipt_row = ledger.save_request(
        request_key=request_key,
        receipt_no=receipt_no,
        module=module,
        channel=channel,
        payload=values,
        payload_hash=fingerprint,
        status=STATUS_SAVED,
        rule_version=version,
        entry_id=entry["id"],
        registration_no=str(entry.get("登记编号") or request_key),
        biz_ref=biz_ref,
        http_status=201 if channel == fr.CHANNEL_TYPED else 200,
        response=body,
    )
    # 把回执编号也放进条目元数据，客户端即使丢失响应也能从条目/查询接口找回。
    if entry.get("receipt_no") != receipt_row["receipt_no"]:
        entry = service.patch_registration_meta(
            entry["id"], {"receipt_no": receipt_row["receipt_no"]}
        ) or entry
        body = {"ok": True, "message": f"{service.ENTITY}已登记", "entry": entry}
        ledger.save_request(
            request_key=request_key,
            receipt_no=receipt_row["receipt_no"],
            module=module,
            channel=channel,
            payload=values,
            payload_hash=fingerprint,
            status=STATUS_SAVED,
            rule_version=version,
            entry_id=entry["id"],
            registration_no=str(entry.get("登记编号") or request_key),
            biz_ref=biz_ref,
            http_status=201 if channel == fr.CHANNEL_TYPED else 200,
            response=body,
        )

    return SubmitResult(
        kind="saved",
        module=module,
        channel=channel,
        version=version,
        request_key=request_key,
        body=body,
        receipt=receipt_row,
    )


def run_bound_action(
    module: str,
    entry_id: int,
    action: str,
    *,
    receipt_ref: str | None = None,
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """执行动作并校验回执绑定。

    返回 ``(entry, message, binding_error)``：``binding_error`` 非空表示回执与
    目标条目不一致（例如拿 S31 的原回执去办结尚未办理的 S32），此时不执行动作。
    """
    if receipt_ref:
        binding = ledger.find_binding(receipt_ref)
        if binding is None:
            return None, f"回执/请求编号「{receipt_ref}」不存在或已失效", {"code": "RECEIPT_NOT_FOUND"}
        if binding.get("module") != module or binding.get("entry_id") != entry_id:
            return (
                None,
                f"回执「{receipt_ref}」绑定的是 {binding.get('module')} 登记"
                f"#{binding.get('entry_id')}（请求 {binding.get('request_key')}），"
                f"不能用于办结 {module}#{entry_id}；每个请求只能凭自己的原回执办结",
                {"code": "RECEIPT_MISMATCH", "binding": {
                    "module": binding.get("module"),
                    "entry_id": binding.get("entry_id"),
                    "request_key": binding.get("request_key"),
                }},
            )
    service = service_for(module)
    if service is None:
        return None, f"未知业务模块：{module}", {"code": "UNKNOWN_MODULE"}
    entry, message = service.run_action(entry_id, action)
    if entry is not None and entry.get("status") == "已确认":
        key = entry.get("request_key")
        if key:
            ledger.mark_completed(key)
    return entry, message, None
