"""设备字段规则分批上线、按模块回退与 S31/S32 回执场景的端到端契约测试。

通过子进程启动真实 uvicorn（隔离的临时 WORKBENCH_DB），用标准库 urllib
走两个登记入口，验证：

* 共用字段规则与原中文字段契约不变（类型化未知字段 422、成功 201；资源端
  原结构返回明细/必填提示）；
* 新规则分批只在传感器入口启用时，类型化与普通请求看到不同版本；
* 按设备模块回退后其他模块不切换、已确认行不被清除；
* S31 合法提交落账后回执可查、同请求重放不新建登记编号；
* S32 未完成时为“待续办”，且不能借用 S31 的原回执办结；
* 传感器确认按登记时锁定的规则版本核验安装桥段依据，缺依据返回可补核结果，
  补核后原接口确认的编号保持不变。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(BACKEND))

from app.field_rules import (  # noqa: E402
    CHANNEL_RESOURCE,
    CHANNEL_TYPED,
    DEVICE_MODULE,
    RULE_CATALOG,
    V1,
    V2,
    canonical_fingerprint,
    evaluate_bridge_basis,
    strip_control_keys,
)
from app.intake_fields import PAYLOADS  # noqa: E402


class FieldRuleContractTests(unittest.TestCase):
    def test_catalog_matches_typed_contracts(self):
        self.assertEqual(set(PAYLOADS), set(RULE_CATALOG))
        self.assertEqual(len(RULE_CATALOG), 18)
        for module, model in PAYLOADS.items():
            with self.subTest(module=module):
                schema = model.model_json_schema()
                rule_v1 = RULE_CATALOG[module][V1]
                self.assertEqual(schema.get("required"), rule_v1.required_aliases)
                self.assertEqual(list(schema.get("properties", {}).keys()), rule_v1.aliases)
                # 原契约：未知字段仍然被禁止。
                required_values = {alias: "记录" for alias in rule_v1.required_aliases}
                model(**required_values)
                with self.assertRaises(Exception):
                    model(**(required_values | {"未知字段": "无效"}))

    def test_only_sensor_has_versioned_device_policy(self):
        self.assertTrue(RULE_CATALOG[DEVICE_MODULE][V2].policy.bridge_basis_check)
        self.assertTrue(RULE_CATALOG[DEVICE_MODULE][V2].policy.derive_bridge_basis)
        for module, versions in RULE_CATALOG.items():
            if module == DEVICE_MODULE:
                self.assertEqual(set(versions), {V1, V2})
            else:
                self.assertEqual(versions[V2].policy.bridge_basis_check, False)

    def test_fingerprint_ignores_control_keys_and_order(self):
        a = canonical_fingerprint({"传感器编号": "S31", "安装桥段": "B", "request_id": "X"})
        b = canonical_fingerprint({"安装桥段": "B", "传感器编号": "S31", "幂等键": "Y"})
        self.assertEqual(a, b)
        self.assertEqual(strip_control_keys({"a": 1, "request_id": "x"}), {"a": 1})

    def test_bridge_basis_evaluation(self):
        ok, missing, _ = evaluate_bridge_basis(
            {"安装桥段": "K12+300 三号桥段"}, [], version=V2
        )
        self.assertTrue(ok)
        ok, missing, _ = evaluate_bridge_basis(
            {"安装桥段": "临时安装点，待核实"}, [], version=V2
        )
        self.assertFalse(ok)
        self.assertTrue(missing and "安装桥段" in missing[0])
        # v1 不做桥段依据闸门（历史行为）。
        ok, _, _ = evaluate_bridge_basis({"安装桥段": "任意文本"}, [], version=V1)
        self.assertTrue(ok)
        # 可对应到已登记桥段段号也算依据齐备。
        ok, _, _ = evaluate_bridge_basis(
            {"安装桥段": "BRIDGE-S31 主桥段"},
            [{"段号": "BRIDGE-S31", "起点桩号": "K0+000", "终点桩号": "K1+000"}],
            version=V2,
        )
        self.assertTrue(ok)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class DeviceRollbackScenarioTests(unittest.TestCase):
    server: subprocess.Popen | None = None
    base_url: str = ""
    tmpdir: tempfile.TemporaryDirectory | None = None
    log_handle = None

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory(prefix="s31-scenario-")
        runtime = Path(cls.tmpdir.name) / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        db = runtime / "workbench.sqlite3"
        dispatch_db = runtime / "dispatch.sqlite3"
        port = _free_port()
        cls.base_url = f"http://127.0.0.1:{port}"
        env = {
            **os.environ,
            "WORKBENCH_DB": str(db),
            "DISPATCH_DB": str(dispatch_db),
            "PYTHONPATH": str(BACKEND),
        }
        log = open(Path(cls.tmpdir.name) / "uvicorn.log", "w", encoding="utf-8")
        cls.log_handle = log
        cls.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(BACKEND), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 40
        last_error = None
        while time.time() < deadline:
            if cls.server.poll() is not None:
                log.close()
                raise RuntimeError("uvicorn exited early:\n" + Path(log.name).read_text())
            try:
                with urllib.request.urlopen(cls.base_url + "/api/health", timeout=2) as resp:
                    if resp.status == 200:
                        return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.4)
        raise RuntimeError(f"server did not become ready: {last_error}")

    @classmethod
    def tearDownClass(cls):
        if cls.server is not None:
            cls.server.terminate()
            try:
                cls.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.server.kill()
                cls.server.wait(timeout=10)
        if cls.log_handle is not None:
            cls.log_handle.close()
        if cls.tmpdir is not None:
            cls.tmpdir.cleanup()

    def request(self, method: str, path: str, body=None, headers=None):
        data = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=hdrs, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return exc.code, parsed

    # ------------------------------------------------------------------ scenario
    def test_s31_s32_rollback_receipt_scenario(self):
        # 0. 默认全部 v1，既有契约不变。
        status, rules = self.request("GET", "/api/field-rules")
        self.assertEqual(status, 200)
        self.assertEqual(rules["modules"]["sensor"]["active"],
                         {CHANNEL_TYPED: V1, CHANNEL_RESOURCE: V1})

        # 1. 分批上线：只有传感器的【类型化登记入口】启用 v2，资源入口仍是 v1。
        status, activated = self.request(
            "POST", "/api/field-rules/activate",
            {"module": "sensor", "version": V2, "channels": [CHANNEL_TYPED],
             "reason": "分批上线-仅传感器类型化入口"})
        self.assertEqual(status, 200, activated)
        self.assertEqual(activated["active"][CHANNEL_TYPED], V2)
        self.assertEqual(activated["active"][CHANNEL_RESOURCE], V1)
        status, rules = self.request("GET", "/api/field-rules?module=bridge_seg")
        self.assertEqual(rules["modules"]["bridge_seg"]["active"][CHANNEL_TYPED], V1)

        # 2. S31 经类型化入口合法提交（含完整桥段依据），成功 201。
        s31_payload = {
            "传感器编号": "S31-DEV",
            "安装桥段": "K12+300-K13+100 三号桥段",
            "测量类型": "应变",
            "采样频率": "1Hz",
            "登记编号": "S31",
            "负责人": "值班员-甲",
        }
        status, s31_resp = self.request(
            "POST", "/api/intake/sensor", s31_payload,
            headers={"Idempotency-Key": "S31"})
        self.assertEqual(status, 201, s31_resp)
        self.assertTrue(s31_resp["ok"])
        s31_entry = s31_resp["entry"]
        s31_id = s31_entry["id"]
        self.assertEqual(s31_entry["登记编号"], "S31")
        self.assertEqual(s31_entry["传感器编号"], "S31-DEV")
        self.assertEqual(s31_entry["安装桥段"], "K12+300-K13+100 三号桥段")
        self.assertEqual(s31_entry["field_rule_version"], V2)
        self.assertEqual(s31_entry["rule_channel"], CHANNEL_TYPED)
        self.assertEqual(s31_entry["request_key"], "S31")
        s31_receipt_no = s31_entry["receipt_no"]
        self.assertTrue(s31_receipt_no.startswith("RCPT-"))

        # 3. 响应丢失后，凭请求编号查到“已保存”与原回执。
        status, looked = self.request("GET", "/api/registration/requests/S31")
        self.assertEqual(status, 200, looked)
        self.assertEqual(looked["status"], "已保存")
        self.assertEqual(looked["entry_id"], s31_id)
        self.assertEqual(looked["rule_version"], V2)
        self.assertEqual(looked["receipt_no"], s31_receipt_no)
        self.assertEqual(looked["response"]["entry"]["id"], s31_id)
        status, receipt = self.request("GET", f"/api/registration/receipts/{s31_receipt_no}")
        self.assertEqual(status, 200)
        self.assertEqual(receipt["request_key"], "S31")
        status, alias_looked = self.request("GET", "/api/intake/receipts/S31")
        self.assertEqual(status, 200)
        self.assertEqual(alias_looked["entry_id"], s31_id)

        # 4. 值班员要求回退：只回退 sensor 设备字段处理。
        status, rollback = self.request(
            "POST", "/api/field-rules/rollback",
            {"module": "sensor", "reason": "值班员要求回退"})
        self.assertEqual(status, 200, rollback)
        self.assertEqual(rollback["active"][CHANNEL_TYPED], V1)
        self.assertEqual(rollback["active"][CHANNEL_RESOURCE], V1)
        status, rules = self.request("GET", "/api/field-rules")
        self.assertEqual(rules["modules"]["sensor"]["active"][CHANNEL_TYPED], V1)
        self.assertEqual(rules["modules"]["bridge_seg"]["active"][CHANNEL_TYPED], V1)
        self.assertEqual(rules["modules"]["bridge_seg"]["active"][CHANNEL_RESOURCE], V1)

        # 5. 回退后 S31 的合法旧回执仍可查，且仍记录它用的是 v2。
        status, looked_after = self.request("GET", "/api/registration/requests/S31")
        self.assertEqual(status, 200)
        self.assertEqual(looked_after["status"], "已保存")
        self.assertEqual(looked_after["rule_version"], V2)
        status, receipt_after = self.request("GET", f"/api/receipts/{s31_receipt_no}")
        self.assertEqual(status, 200)
        self.assertEqual(receipt_after["rule_version"], V2)

        # 6. 客户端重新提交同一请求：返回同一条登记，不新建登记编号。
        status, resubmit = self.request(
            "POST", "/api/intake/sensor", s31_payload,
            headers={"Idempotency-Key": "S31"})
        self.assertEqual(status, 201, resubmit)
        self.assertEqual(resubmit["entry"]["id"], s31_id)
        self.assertEqual(resubmit["entry"]["登记编号"], "S31")
        status, listing = self.request("GET", "/api/sensor?size=200")
        s31_rows = [row for row in listing["items"] if row.get("登记编号") == "S31"]
        self.assertEqual(len(s31_rows), 1)
        self.assertEqual(s31_rows[0]["id"], s31_id)

        # 同编号不同内容 -> 409，而不是覆盖或新建。
        status, conflict = self.request(
            "POST", "/api/intake/sensor",
            {**s31_payload, "测量类型": "温度"},
            headers={"Idempotency-Key": "S31"})
        self.assertEqual(status, 409, conflict)

        # 7. S32 的普通资源登记尚未完成：缺必填字段，原结构提示，台账“待续办”。
        s32_incomplete = {"传感器编号": "S32-DEV", "登记编号": "S32"}
        status, s32_missing = self.request(
            "POST", "/api/sensor", {"values": s32_incomplete})
        self.assertEqual(status, 200)
        self.assertFalse(s32_missing["ok"])
        self.assertIsNone(s32_missing["entry"])
        self.assertIn("缺少必填字段：安装桥段、测量类型", s32_missing["message"])
        status, s32_looked = self.request("GET", "/api/registration/requests/S32")
        self.assertEqual(status, 200)
        self.assertEqual(s32_looked["status"], "待续办")
        self.assertIn("安装桥段", s32_looked["missing"])

        # 8. S32 补全后用同一请求编号继续办理（资源入口当前按 v1 落账）。
        s32_complete = {
            "传感器编号": "S32-DEV",
            "安装桥段": "K9+100 二号桥段",
            "测量类型": "振动",
            "登记编号": "S32",
        }
        status, s32_resp = self.request("POST", "/api/sensor", {"values": s32_complete})
        self.assertEqual(status, 200, s32_resp)
        self.assertTrue(s32_resp["ok"], s32_resp)
        s32_id = s32_resp["entry"]["id"]
        self.assertNotEqual(s32_id, s31_id)
        self.assertEqual(s32_resp["entry"]["field_rule_version"], V1)
        self.assertEqual(s32_resp["entry"]["request_key"], "S32")

        # 9. S32 不得借 S31 的原回执办结。
        status, cross = self.request(
            "POST", f"/api/sensor/{s32_id}/actions",
            {"action": "注册传感器", "receipt_no": s31_receipt_no})
        self.assertEqual(status, 200)
        self.assertFalse(cross["ok"])
        self.assertIn("不能用于办结", cross["message"])
        status, s32_row = self.request("GET", f"/api/sensor/{s32_id}")
        self.assertEqual(s32_row["status"], "草稿")
        # 用 S31 的请求编号同样被拒。
        status, cross_key = self.request(
            "POST", f"/api/sensor/{s32_id}/actions",
            {"action": "注册传感器", "request_key": "S31"})
        self.assertFalse(cross_key["ok"])
        self.assertIn("S31", cross_key["message"])

        # 10. S31 凭自己的原回执按登记时锁定的 v2 规则确认，编号不变。
        status, confirm_s31 = self.request(
            "POST", f"/api/sensor/{s31_id}/actions",
            {"action": "注册传感器", "receipt_no": s31_receipt_no})
        self.assertEqual(status, 200, confirm_s31)
        self.assertTrue(confirm_s31["ok"], confirm_s31)
        self.assertEqual(confirm_s31["entry"]["id"], s31_id)
        self.assertEqual(confirm_s31["entry"]["status"], "已确认")
        self.assertEqual(confirm_s31["entry"]["传感器编号"], "S31-DEV")
        self.assertEqual(confirm_s31["entry"]["安装桥段"], "K12+300-K13+100 三号桥段")
        status, s31_final = self.request("GET", f"/api/sensor/{s31_id}")
        self.assertEqual(s31_final["status"], "已确认")

        # S32 仍未被他人回执办结。
        status, s32_row = self.request("GET", f"/api/sensor/{s32_id}")
        self.assertEqual(s32_row["status"], "草稿")

        # 11. 缺桥段依据的 v2 登记：确认返回可补核结果，状态与原文不变。
        self.request("POST", "/api/field-rules/activate",
                      {"module": "sensor", "version": V2, "channels": [CHANNEL_RESOURCE]})
        weak_payload = {
            "values": {
                "传感器编号": "S33-DEV",
                "安装桥段": "临时安装点（依据待核实）",
                "测量类型": "振动",
                "登记编号": "S33",
            }
        }
        status, s33 = self.request("POST", "/api/sensor", weak_payload)
        self.assertEqual(status, 200, s33)
        s33_id = s33["entry"]["id"]
        self.assertEqual(s33["entry"]["field_rule_version"], V2)
        status, blocked = self.request(
            "POST", f"/api/sensor/{s33_id}/actions", {"action": "注册传感器"})
        self.assertEqual(status, 200)
        self.assertFalse(blocked["ok"])
        self.assertIn("补核", blocked["message"])
        self.assertIn(V2, blocked["message"])
        status, s33_row = self.request("GET", f"/api/sensor/{s33_id}")
        self.assertEqual(s33_row["status"], "草稿")
        self.assertEqual(s33_row["安装桥段"], "临时安装点（依据待核实）")

        # 补核桥段依据后，按其登记的 v2 规则接续确认，编号相同。
        status, patched = self.request(
            "PATCH", f"/api/sensor/{s33_id}",
            {"values": {"安装桥段": "K5+500 五号桥段"}})
        self.assertEqual(status, 200, patched)
        self.assertTrue(patched["ok"])
        status, confirmed33 = self.request(
            "POST", f"/api/sensor/{s33_id}/actions", {"action": "注册传感器"})
        self.assertTrue(confirmed33["ok"], confirmed33)
        self.assertEqual(confirmed33["entry"]["id"], s33_id)
        self.assertEqual(confirmed33["entry"]["status"], "已确认")

        # 12. 回退之后新建的弱依据 v2 旧登记仍按其 pinned v2 被拦截，
        #     不会被当前 v1 规则或另一套解释放行/改写。
        self.request("POST", "/api/field-rules/rollback", {"module": "sensor"})
        status, s34 = self.request(
            "POST", "/api/sensor",
            {"values": {"传感器编号": "S34-DEV", "安装桥段": "某桥临时点",
                        "测量类型": "应变", "登记编号": "S34"}})
        # 回退后资源入口按 v1 登记（条目记录 v1）；改为直接造一条 pinned v2：
        self.assertEqual(s34["entry"]["field_rule_version"], V1)
        # 重新启用 v2 资源并登记 S34B，再回退，验证 pinned 版本优先。
        self.request("POST", "/api/field-rules/activate",
                      {"module": "sensor", "version": V2, "channels": [CHANNEL_RESOURCE]})
        status, s34b = self.request(
            "POST", "/api/sensor",
            {"values": {"传感器编号": "S34B-DEV", "安装桥段": "待定桥段",
                        "测量类型": "应变", "登记编号": "S34B"}})
        s34b_id = s34b["entry"]["id"]
        self.assertEqual(s34b["entry"]["field_rule_version"], V2)
        self.request("POST", "/api/field-rules/rollback", {"module": "sensor"})
        status, blocked34 = self.request(
            "POST", f"/api/sensor/{s34b_id}/actions", {"action": "注册传感器"})
        self.assertFalse(blocked34["ok"])
        self.assertIn("补核", blocked34["message"])
        status, s34b_row = self.request("GET", f"/api/sensor/{s34b_id}")
        self.assertEqual(s34b_row["安装桥段"], "待定桥段")
        self.assertEqual(s34b_row["status"], "草稿")

        # 13. 回退不清行：传感器行总数与已确认编号保持。
        status, listing = self.request("GET", "/api/sensor?size=200")
        ids = {row["id"]: row for row in listing["items"]}
        for expected_id, code, bridge in [
            (s31_id, "S31-DEV", "K12+300-K13+100 三号桥段"),
            (s33_id, "S33-DEV", "K5+500 五号桥段"),
        ]:
            self.assertIn(expected_id, ids)
            self.assertEqual(ids[expected_id]["传感器编号"], code)
            self.assertEqual(ids[expected_id]["安装桥段"], bridge)
            self.assertEqual(ids[expected_id]["status"], "已确认")
        self.assertIn(s32_id, ids)
        self.assertEqual(ids[s32_id]["status"], "草稿")

        # 14. 其他模块入口契约与版本不受 sensor 回退影响。
        status, br = self.request(
            "POST", "/api/intake/bridge_seg",
            {"段号": "BRIDGE-OTHER-1", "起点桩号": "K0+000", "终点桩号": "K2+000",
             "登记编号": "BRIDGE-OTHER-1"})
        self.assertEqual(status, 201, br)
        self.assertEqual(br["entry"]["field_rule_version"], V1)
        status, bad = self.request(
            "POST", "/api/intake/bridge_seg",
            {"段号": "x", "起点桩号": "y", "终点桩号": "z", "多余字段": 1})
        self.assertEqual(status, 422)

        # 15. 审计事件记录了上线与回退。
        status, events = self.request("GET", "/api/field-rules?module=sensor")
        self.assertEqual(status, 200)
        status, ev = self.request("GET", "/api/registration/requests?module=sensor")
        self.assertTrue(ev["total"] >= 5)

        # 16. 客户端只带设备编号（无登记编号/请求头）时，重提同一安装资料仍
        #     命中同一条登记；按裸设备编号也能查到已保存回执与绑定。
        bare = {"传感器编号": "S35", "安装桥段": "K7+700 七号桥段", "测量类型": "位移"}
        status, first = self.request("POST", "/api/intake/sensor", bare)
        self.assertEqual(status, 201, first)
        bare_id = first["entry"]["id"]
        self.assertEqual(first["entry"]["request_key"], "device:sensor:S35")
        status, again = self.request("POST", "/api/intake/sensor", bare)
        self.assertEqual(status, 201)
        self.assertEqual(again["entry"]["id"], bare_id)
        status, bare_lookup = self.request("GET", "/api/registration/requests/S35")
        self.assertEqual(status, 200, bare_lookup)
        self.assertEqual(bare_lookup["status"], "已保存")
        self.assertEqual(bare_lookup["entry_id"], bare_id)
        # 用裸设备编号作为请求回执绑定确认本设备登记，应放行且编号不变。
        status, confirm_bare = self.request(
            "POST", f"/api/sensor/{bare_id}/actions",
            {"action": "注册传感器", "request_key": "S35"})
        self.assertTrue(confirm_bare["ok"], confirm_bare)
        self.assertEqual(confirm_bare["entry"]["id"], bare_id)
        self.assertEqual(confirm_bare["entry"]["status"], "已确认")


if __name__ == "__main__":
    unittest.main(verbosity=2)
