from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freight_lane_features.feature_contract_reg import (
    CONTRACT_STATUS_WITHDRAWN,
    ContractControlError,
    ContractSchema,
    ContractWithdrawnError,
    FeatureContractRegistry,
    FieldSpec,
    IncompatibleContractError,
)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "configs" / "feature_contracts.json"


def _compatible_v3() -> ContractSchema:
    """向后兼容的 v3：仅放宽类型并新增带默认值的可选字段。"""
    return ContractSchema(
        version="v3",
        status="draft",
        description="compatible widening contract",
        fields={
            "carrier_id": FieldSpec("carrier_id", "str", required=True),
            "lane_code": FieldSpec("lane_code", "str", required=True),
            "snapshot_utc": FieldSpec("snapshot_utc", "str", required=True),
            "on_time_rate": FieldSpec("on_time_rate", "float", required=True),
            "quote_cny_per_ton_km": FieldSpec("quote_cny_per_ton_km", "float", required=True),
            "tractor_capacity_kg": FieldSpec("tractor_capacity_kg", "float", required=True),
            "empty_return_ratio": FieldSpec(
                "empty_return_ratio", "float", required=False, default=0.22
            ),
            "fleet_tags": FieldSpec(
                "fleet_tags", "list_str", required=False, default=["standard"]
            ),
            "drop_hook_turns_7d": FieldSpec(
                "drop_hook_turns_7d", "float", required=False, default=4.0
            ),
            "recent_trip_metrics": FieldSpec(
                "recent_trip_metrics", "list_dict", required=False, default=[]
            ),
            "new_optional_signal": FieldSpec(
                "new_optional_signal", "float", required=False, default=1.0
            ),
        },
        rename_map={
            "snapshot_ts": "snapshot_utc",
            "ontime_pct": "on_time_rate",
            "unit_price_fen": "quote_cny_per_ton_km",
            "tractor_cap_ton": "tractor_capacity_kg",
            "empty_return_pct": "empty_return_ratio",
            "fleet_tag": "fleet_tags",
            "trip_history_scores": "recent_trip_metrics",
        },
    )


def _incompatible_v3() -> ContractSchema:
    """不兼容的 v3：缺少重命名映射导致旧字段被移除，并新增必填字段。"""
    return ContractSchema(
        version="v3",
        status="draft",
        description="breaking contract",
        fields={
            "carrier_id": FieldSpec("carrier_id", "str", required=True),
            "lane_code": FieldSpec("lane_code", "str", required=True),
            "on_time_rate": FieldSpec("on_time_rate", "int", required=True),
            "mandatory_new_col": FieldSpec("mandatory_new_col", "str", required=True),
        },
    )


class TestContractControl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "contracts.sqlite3"
        self.registry = FeatureContractRegistry(self.db_path)
        self.raw_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.registry.bootstrap_from_config(self.raw_config)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_incompatible_new_version_cannot_activate(self) -> None:
        breaking = _incompatible_v3()
        self.registry.register_contract(breaking, activate=False)
        with self.assertRaises(IncompatibleContractError):
            self.registry.activate_registered_version("v3", reason="try breaking switch")
        # 激活位保持在 v2，拒绝事件可在事件流水查到
        self.assertEqual(self.registry.get_active_contract().version, "v2")
        events = self.registry.list_contract_events(version="v3", event_type="ACTIVATE_REJECTED")
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].reason)
        self.assertIn("try breaking switch", events[0].reason)

    def test_compatible_new_version_activates_with_receipt(self) -> None:
        self.registry.register_contract(_compatible_v3(), activate=False)
        receipt = self.registry.activate_registered_version("v3", reason="smooth evolution")
        self.assertTrue(receipt.applied)
        self.assertTrue(receipt.compatible)
        self.assertEqual(receipt.activated_version, "v3")
        self.assertEqual(receipt.previous_active_version, "v2")
        self.assertEqual(self.registry.get_active_contract().version, "v3")

    def test_withdraw_blocks_usage_but_keeps_ledger_rows(self) -> None:
        # v1 非激活，可以撤下；撤下后状态可查且不再适用
        receipt = self.registry.withdraw_contract("v1", reason="revoked pricing basis")
        self.assertTrue(receipt.applied)
        self.assertEqual(receipt.status, CONTRACT_STATUS_WITHDRAWN)
        self.assertEqual(self.registry.get_contract_status("v1"), CONTRACT_STATUS_WITHDRAWN)
        self.assertFalse(self.registry.is_applicable("v1"))
        # 撤下的契约仍然可以读出（台账保留），只是不能再激活
        retained = self.registry.get_contract("v1")
        self.assertEqual(retained.version, "v1")
        with self.assertRaises(ContractWithdrawnError):
            self.registry.activate_registered_version("v1")
        # 撤下激活中的契约必须先换版
        with self.assertRaises(ContractControlError):
            self.registry.withdraw_contract("v2", reason="not allowed while active")

    def test_withdrawn_contract_cannot_be_re_registered(self) -> None:
        self.registry.withdraw_contract("v1", reason="revoked")
        with self.assertRaises(ContractWithdrawnError):
            self.registry.register_contract(
                ContractSchema(
                    version="v1",
                    status="active",
                    description="attempted revival",
                    fields={"carrier_id": FieldSpec("carrier_id", "str", required=True)},
                )
            )

    def test_emergency_rollback_switch_is_recorded(self) -> None:
        self.registry.register_contract(_incompatible_v3(), activate=False)
        # 常规路径不允许激活不兼容版本
        with self.assertRaises(IncompatibleContractError):
            self.registry.activate_registered_version("v3")
        # 紧急回滚是受控例外，可以切回旧的已登记契约
        receipt = self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-20261203-001",
            reason="hotfix bad pricing口径",
        )
        self.assertTrue(receipt.applied)
        self.assertEqual(receipt.activated_version, "v1")
        self.assertEqual(receipt.event_type, "EMERGENCY_ROLLBACK")
        self.assertFalse(receipt.compatible)
        self.assertEqual(receipt.rollback_token, "rb-20261203-001")
        self.assertEqual(self.registry.get_active_contract().version, "v1")

    def test_emergency_rollback_retry_with_same_token_applies_once(self) -> None:
        first = self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-once-only",
            reason="first rollback",
        )
        self.assertTrue(first.applied)
        # 同一次回滚的重试：不产生第二次切换，回执标记 applied=False
        retry = self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-once-only",
            reason="retry after timeout",
        )
        self.assertFalse(retry.applied)
        self.assertEqual(retry.event_type, "ROLLBACK_DEDUPED")
        self.assertEqual(retry.activated_version, "v1")
        rollback_events = self.registry.list_contract_events(event_type="EMERGENCY_ROLLBACK")
        dedup_events = self.registry.list_contract_events(event_type="ROLLBACK_DEDUPED")
        self.assertEqual(len(rollback_events), 1)
        self.assertEqual(len(dedup_events), 1)
        self.assertEqual(dedup_events[0].rollback_token, "rb-once-only")
        # 原报价台账（契约表内容）未被删改
        self.assertTrue(self.registry.get_contract("v2").digest)

    def test_new_token_rollback_can_switch_again(self) -> None:
        self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-token-a",
            reason="first incident",
        )
        second = self.registry.emergency_rollback(
            target_version="v2",
            rollback_token="rb-token-b",
            reason="second incident",
        )
        self.assertTrue(second.applied)
        self.assertEqual(second.activated_version, "v2")
        self.assertEqual(self.registry.get_active_contract().version, "v2")

    def test_rollback_requires_registered_non_withdrawn_target(self) -> None:
        self.registry.withdraw_contract("v1", reason="revoked")
        with self.assertRaises(ContractWithdrawnError):
            self.registry.emergency_rollback(
                target_version="v1",
                rollback_token="rb-bad-target",
                reason="cannot roll back to withdrawn pricing",
            )
        with self.assertRaises(ContractControlError):
            self.registry.emergency_rollback(
                target_version="v1",
                rollback_token=" ",
                reason="missing token",
            )
        with self.assertRaises(ContractControlError):
            self.registry.emergency_rollback(
                target_version="v2",
                rollback_token="rb-no-reason",
                reason="   ",
            )

    def test_event_journal_persists_across_reopen(self) -> None:
        self.registry.emergency_rollback(
            target_version="v1",
            rollback_token="rb-persist",
            reason="durability check",
        )
        reopened = FeatureContractRegistry(self.db_path)
        events = reopened.list_contract_events(event_type="EMERGENCY_ROLLBACK")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].version, "v1")
        self.assertEqual(events[0].rollback_token, "rb-persist")
        self.assertTrue(events[0].reason)


if __name__ == "__main__":
    unittest.main()
