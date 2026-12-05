# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 登记字段规则、回执与按设备模块回退

类型化登记 `POST /api/intake/{模块}`（严格中文字段，未知字段 422，成功 201）与资源登记 `POST /api/{模块}`（`{"values": {...}}`，成功返回登记明细，缺字段返回 `ok:false` 与必填提示）共用 `app/field_rules.py` 的同一份字段规则与 `app/registration_flow.py` 的登记/回执流程。两个入口始终使用原中文字段。

字段规则带版本：`v1` 为原契约；`v2` 为分批上线的设备（`sensor`）字段处理（登记时只派生安装桥段依据，不改写“传感器编号/安装桥段”；注册确认按登记时锁定的版本核验桥段依据，依据不足返回含“可补核”的提示）。路由按 `(模块, 入口)` 持久化，回退只影响被点名的设备模块，其他模块不切换、已确认行不清除。

```sh
# 查看各模块两个入口当前生效的规则版本
curl http://127.0.0.1:8000/api/field-rules
# 分批上线：仅传感器的类型化入口启用 v2（channels 可填 typed/resource，省略表示全部入口）
curl -X POST http://127.0.0.1:8000/api/field-rules/activate \
  -H 'Content-Type: application/json' \
  -d '{"module":"sensor","version":"v2","channels":["typed"]}'
# 值班员要求回退：仅 sensor 退回 v1
curl -X POST http://127.0.0.1:8000/api/field-rules/rollback \
  -H 'Content-Type: application/json' -d '{"module":"sensor"}'
curl http://127.0.0.1:8000/api/field-rules/events?module=sensor
```

每次登记都会在台账中按请求编号记录“已保存/待续办”、所用规则版本、条目 id 与回执编号。请求编号可取 `Idempotency-Key` 请求头、报文中的 `request_id`/`幂等键`，或直接使用原有的“登记编号”。同一请求同内容重放返回原条目与原回执（不新建登记编号），同编号不同内容返回 409。响应丢失后可查询：

```sh
curl http://127.0.0.1:8000/api/registration/requests/S31
curl http://127.0.0.1:8000/api/registration/receipts/RCPT-XXXX
curl http://127.0.0.1:8000/api/intake/receipts/S31
```

确认仍走原动作接口 `POST /api/sensor/{id}/actions`，`{"action":"注册传感器"}`；可附带 `receipt_no`/`request_key` 校验回执绑定，借用其他请求的回执办结会被拒绝。确认前可用 `PATCH /api/sensor/{id}`（`{"values":{"安装桥段":"K12+300 三号桥段"}}`）补核依据；已确认行的编号与桥段锁定。端到端场景见 `backend/tests/test_device_field_scenario.py`。

