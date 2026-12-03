from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freight_lane_features import FreightLanePipeline, load_runtime_settings
from freight_lane_features.contract_dispatch_guard import (
    DISPATCH_ALLOWED,
    DISPATCH_BLOCKED,
    ContractDispatchGuard,
)
from freight_lane_features.feature_contract_reg import (
    ContractSchema,
    FeatureContractRegistry,
    FieldSpec,
    IncompatibleContractError,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def _incompatible_v3() -> ContractSchema:
    return ContractSchema(
        version="v3",
        status="draft",
        description="breaking contract without rename mappings",
        fields={
            "carrier_id": FieldSpec("carrier_id", "str", required=True),
            "lane_code": FieldSpec("lane_code", "str", required=True),
            "on_time_rate": FieldSpec("on_time_rate", "int", required=True),
            "mandatory_new_col": FieldSpec("mandatory_new_col", "str", required=True),
        },
    )


class TestContractDispatchGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.settings = load_runtime_settings(data_dir=Path(self.tmp_dir.name) / "data")
        self.pipeline = FreightLanePipeline(self.settings)
        self.registry: FeatureContractRegistry = self.pipeline.registry
        self.guard = ContractDispatchGuard(self.registry)
        self.requests = json.loads(
            (SAMPLE_DIR / "lane_requests_normal.json").read_text(encoding="utf-8")
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_batch_pins_single_contract_for_all_offers(self) -> None:
        result = self.pipeline.process_request_batch(self.requests, batch_id="batch-pin-1")
        self.assertTrue(result["dispatch_allowed"])
        pin = result["contract_pin"]
        self.assertEqual(pin["pinned_version"], "v2")
        self.assertTrue(pin["pinned_digest"])
        versions = {decision["contract_version"] for decision in result["decisions"]}
        self.assertEqual(versions, {"v2"})
        for decision in result["decisions"]:
            self.assertEqual(
                decision["dispatch"]["dispatch_decision"],
                DISPATCH_ALLOWED,
            )
            self.assertEqual(
                decision["dispatch"]["contract_digest"],
                pin["pinned_digest"],
            )

    def test_mid_batch_compatible_activation_keeps_offers_dispatchable(self) -> None:
        # 模拟批次算到一半发生「向后兼容」的换版：先钉选 v2，再激活兼容契约
        pin = self.guard.pin_batch_contract(["v2", "v2"], batch_id="batch-mid-compat")
        self.assertEqual(pin.pinned_version, "v2")
        # 注册并激活一个与 v2 同构、仅新增可选字段的兼容版本
        v2_schema = self.registry.get_contract("v2")
        compatible_fields = dict(v2_schema.fields)
        compatible_fields["future_optional_metric"] = FieldSpec(
            "future_optional_metric", "float", required=False, default=0.0
        )
        compatible = ContractSchema(
            version="v2_1",
            status="active",
            description="compatible mid-batch evolution",
            fields=compatible_fields,
            rename_map=dict(v2_schema.rename_map),
            type_widenings=dict(v2_schema.type_widenings),
        )
        self.registry.register_contract(compatible, activate=False)
        receipt = self.registry.activate_registered_version("v2_1", reason="mid batch")
        self.assertTrue(receipt.applied)

        adjudication = self.guard.adjudicate_batch(pin)
        self.assertEqual(adjudication.dispatch_decision, DISPATCH_ALLOWED)
        self.assertEqual(adjudication.reason_code, "PINNED_CONTRACT_COMPATIBLY_EVOLVED")

    def test_mid_batch_incompatible_rollback_blocks_whole_batch_once(self) -> None:
        pin = self.guard.pin_batch_contract(["v2"], batch_id="batch-mid-rollback")
        # 批次途中紧急回滚到与 v2 不兼容方向的旧契约（v1 与 v2 字段体系不同）
        receipt = self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-mid-batch-001",
            reason="v2 pricing revoked mid dispatch",
        )
        self.assertTrue(receipt.applied)
        adjudication = self.guard.adjudicate_batch(pin)
        self.assertEqual(adjudication.dispatch_decision, DISPATCH_BLOCKED)
        self.assertEqual(
            adjudication.reason_code,
            "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED",
        )
        self.assertFalse(adjudication.compatible)
        # 同令牌重试只生效一次，再次裁定结论稳定（不会反复切换造成抖动）
        retry = self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-mid-batch-001",
            reason="client retry",
        )
        self.assertFalse(retry.applied)
        second = self.guard.adjudicate_batch(pin)
        self.assertEqual(second.dispatch_decision, DISPATCH_BLOCKED)
        # 去重事件排在事件流最前面时，仍能正确识别换版来源是紧急回滚
        self.assertEqual(second.reason_code, "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED")

    def test_withdrawal_of_pinned_contract_blocks_dispatch(self) -> None:
        pin = self.guard.pin_batch_contract(["v1"], batch_id="batch-withdraw")
        self.assertEqual(pin.pinned_version, "v1")
        # v1 非激活，可直接撤下；钉选批次随后被拦截
        self.registry.withdraw_contract("v1", reason="tariff basis revoked")
        adjudication = self.guard.adjudicate_batch(pin)
        self.assertEqual(adjudication.dispatch_decision, DISPATCH_BLOCKED)
        self.assertEqual(adjudication.reason_code, "PINNED_CONTRACT_WITHDRAWN")

    def test_non_activation_events_do_not_mask_rollback_origin(self) -> None:
        # 先回滚到 v1，再产生撤下/去重等非激活事件，换版来源仍须判定为紧急回滚
        pin = self.guard.pin_batch_contract(["v2"], batch_id="batch-origin")
        self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-origin-001",
            reason="rollback first",
        )
        # 同令牌重试产生 ROLLBACK_DEDUPED（不移动激活位）
        self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-origin-001",
            reason="dedup retry noise",
        )
        adjudication = self.guard.adjudicate_batch(pin)
        self.assertEqual(adjudication.dispatch_decision, DISPATCH_BLOCKED)
        self.assertEqual(
            adjudication.reason_code,
            "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED",
        )

    def test_incompatible_activation_never_lands_so_batch_using_active_stays_allowed(self) -> None:
        self.registry.register_contract(_incompatible_v3(), activate=False)
        with self.assertRaises(IncompatibleContractError):
            self.registry.activate_registered_version("v3", reason="should be refused")
        pin = self.guard.pin_batch_contract(["v2"], batch_id="batch-refused")
        adjudication = self.guard.adjudicate_batch(pin)
        self.assertEqual(adjudication.dispatch_decision, DISPATCH_ALLOWED)
        self.assertEqual(self.registry.get_active_contract().version, "v2")

    def test_pipeline_end_to_end_blocked_batch_keeps_ledger_and_marks_reason(self) -> None:
        allowed = self.pipeline.process_request_batch(self.requests[:2], batch_id="batch-before")
        self.assertTrue(allowed["dispatch_allowed"])
        # 途中紧急回滚到 v1（与 v2 不兼容），新批次钉选 v2 后应被整批拦截
        self.pipeline.emergency_rollback_contract(
            target_version="v1",
            rollback_token="rb-e2e-001",
            reason="revise tariff urgently",
        )
        blocked = self.pipeline.process_request_batch(self.requests[:2], batch_id="batch-after")
        self.assertTrue(blocked["dispatch_blocked"])
        self.assertEqual(
            blocked["dispatch_adjudication"]["reason_code"],
            "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED",
        )
        # 报价仍然完整算出（不整批重算、不抛异常），只是不允许发给调度
        self.assertEqual(len(blocked["decisions"]), 2)
        for decision in blocked["decisions"]:
            self.assertTrue(decision["ranking"]["ranked_offers"])
            self.assertEqual(
                decision["dispatch"]["dispatch_decision"],
                DISPATCH_BLOCKED,
            )
            # 台账记录实际钉选版本（v2）与拦截理由
            self.assertEqual(decision["lineage"]["contract_version"], "v2")
            self.assertEqual(
                decision["lineage"]["dispatch_reason_code"],
                "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED",
            )
            self.assertEqual(decision["lineage"]["batch_id"], "batch-after")

        # 血缘台账可按批次与裁定结论检索
        ledger_entries = self.pipeline.lineage_ledger.query_entries(
            query_filter=None
        )
        batch_entries = [entry for entry in ledger_entries if entry.batch_id == "batch-after"]
        self.assertEqual(len(batch_entries), 2)
        self.assertTrue(all(entry.dispatch_decision == DISPATCH_BLOCKED for entry in batch_entries))
        # 原报价台账保留：拦截前的批次记录仍然存在且为放行
        before_entries = [entry for entry in ledger_entries if entry.batch_id == "batch-before"]
        self.assertEqual(len(before_entries), 2)
        self.assertTrue(all(entry.dispatch_decision == DISPATCH_ALLOWED for entry in before_entries))

    def test_receipt_and_lineage_carry_actual_version_digest_and_reason(self) -> None:
        result = self.pipeline.process_request_batch(self.requests[:1], batch_id="batch-receipt")
        decision = result["decisions"][0]
        active = self.registry.get_active_contract()
        self.assertEqual(decision["contract_version"], active.version)
        self.assertEqual(decision["contract_digest"], active.digest)
        self.assertEqual(decision["lineage"]["contract_digest"], active.digest)
        self.assertEqual(
            decision["dispatch"]["reason_code"],
            "PINNED_CONTRACT_STILL_APPLICABLE",
        )
        queried = self.pipeline.lineage_ledger.get_by_request_id(
            decision["request"]["request_id"]
        )
        assert queried is not None
        self.assertEqual(queried.contract_version, active.version)
        self.assertEqual(queried.contract_digest, active.digest)
        self.assertEqual(queried.dispatch_reason_detail, decision["dispatch"]["reason_detail"])


if __name__ == "__main__":
    unittest.main()
