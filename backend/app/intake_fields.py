"""类型化资料登记的 Pydantic 契约。

字段定义统一来自 :mod:`app.field_rules` 的共用字段规则目录（v1 原中文字段
契约），这里只负责把声明式规则生成带中文别名、``extra='forbid'`` 的模型，
供 ``/api/intake/{module}`` 做请求校验与 OpenAPI 展示。字段规则的版本化
处理、回执与回退见 :mod:`app.registration_flow`。
"""

from pydantic import BaseModel, ConfigDict, Field, create_model

from app.field_rules import RULE_CATALOG, V1


class Intake(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


def _build_input_model(module: str):
    rule = RULE_CATALOG[module][V1]
    fields: dict[str, tuple] = {}
    for spec in rule.fields:
        if spec.required:
            fields[spec.name] = (
                str,
                Field(alias=spec.alias, min_length=spec.min_length or 1),
            )
        else:
            fields[spec.name] = (
                str | None,
                Field(default=None, alias=spec.alias),
            )
    class_name = "".join(part.capitalize() for part in module.split("_")) + "Input"
    model = create_model(class_name, __base__=Intake, **fields)
    model.__doc__ = f"{rule.entity}登记字段契约：{ '、'.join(rule.aliases) }。"
    return model


PAYLOADS = {module: _build_input_model(module) for module in RULE_CATALOG}
