"""Typed intake endpoints used by dispatch clients; OpenAPI includes each module's fields.

两个登记入口的字段处理与回执都收拢到 :mod:`app.registration_flow` 的共享
流程；本路由只保留类型化契约（Pydantic 严格校验：未知字段 422）与
201 成功状态码这一入口差异。
"""

from fastapi import APIRouter, HTTPException, Request

from app.intake_fields import PAYLOADS
from app.registration_flow import submit_registration
from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/intake", tags=["资料登记"])


def register(module, model):
    service = service_for(module)

    def register_entry(payload: model, request: Request):
        values = payload.model_dump(by_alias=True, exclude_none=True)
        result = submit_registration(module, "typed", values, request=request)
        if result.kind == "missing":
            # 与历史行为一致：类型化入口的业务缺项以 422 + {"missing": [...]} 返回。
            raise HTTPException(422, detail={"missing": result.missing})
        # saved / replay 都返回同一 ActionResult 结构；重放不新建登记编号。
        return result.body

    router.add_api_route(
        "/" + module,
        register_entry,
        methods=["POST"],
        status_code=201,
        response_model=ActionResult,
        name=f"intake_{module}",
        summary=f"登记{service.ENTITY}",
    )


for module_key, payload_model in PAYLOADS.items():
    register(module_key, payload_model)
