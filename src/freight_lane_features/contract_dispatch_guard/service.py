from __future__ import annotations

from typing import Sequence

from freight_lane_features.contract_dispatch_guard.contracts import (
    DISPATCH_ALLOWED,
    DISPATCH_BLOCKED,
    BatchContractPinned,
    BatchDispatchAdjudication,
)
from freight_lane_features.feature_contract_reg import (
    CONTRACT_STATUS_WITHDRAWN,
    EVENT_EMERGENCY_ROLLBACK,
    FeatureContractRegistry,
    IncompatibleContractError,
)

# 裁定理由码
REASON_STILL_APPLICABLE = "PINNED_CONTRACT_STILL_APPLICABLE"
REASON_COMPATIBLE_EVOLUTION = "PINNED_CONTRACT_COMPATIBLY_EVOLVED"
REASON_WITHDRAWN = "PINNED_CONTRACT_WITHDRAWN"
REASON_INCOMPATIBLE_ROLLBACK = "INCOMPATIBLE_EMERGENCY_ROLLBACK_DETECTED"
REASON_INCOMPATIBLE_ACTIVATION = "INCOMPATIBLE_ACTIVATION_DETECTED"
REASON_REGISTRY_MISSING = "PINNED_CONTRACT_DEREGISTERED"


class ContractDispatchGuard:
    """批次级契约钉选与换版影响裁定。

    同一批并发派单只允许钉选一份仍适用的已登记契约；批次结束时再依据注册表
    当前状态裁定整批报价能否发给调度，避免整批重算错过发车，也杜绝沿用撤下口径。
    """

    def __init__(self, registry: FeatureContractRegistry) -> None:
        self.registry = registry

    def pin_batch_contract(
        self,
        requested_versions: Sequence[str],
        batch_id: str = "",
    ) -> BatchContractPinned:
        requested = [str(ver).strip() for ver in requested_versions if str(ver).strip()]
        unique_requested = tuple(dict.fromkeys(requested))
        active_contract = self.registry.get_active_contract()
        active_version = active_contract.version

        # 钉选顺序：请求中第一份「仍适用的已登记契约」，否则回落到当前激活契约
        pinned_version = ""
        selection_reason = ""
        for candidate in unique_requested:
            try:
                self.registry.get_contract(candidate)
            except KeyError:
                continue
            if self.registry.is_applicable(candidate):
                pinned_version = candidate
                selection_reason = "pinned_from_requested_version"
                break
        if not pinned_version:
            if self.registry.is_applicable(active_version):
                pinned_version = active_version
                selection_reason = "pinned_fallback_to_active_version"
            else:
                raise IncompatibleContractError(
                    "no applicable registered contract available for this batch; dispatch blocked"
                )

        pinned_contract = self.registry.get_contract(pinned_version)
        overridden_requests = tuple(
            ver for ver in unique_requested if ver and ver != pinned_version
        )
        return BatchContractPinned(
            batch_id=batch_id,
            pinned_version=pinned_version,
            pinned_digest=pinned_contract.digest,
            pinned_status=pinned_contract.status,
            active_version_at_pin=active_version,
            requested_versions=unique_requested,
            overridden_request_versions=overridden_requests,
            selection_reason=selection_reason,
        )

    def _latest_activation_event_type(self) -> str:
        """返回最近一次导致激活位变化的事件类型（紧急回滚或常规激活）。

        只比较激活类事件（ACTIVATE / EMERGENCY_ROLLBACK），忽略撤下、去重重试等
        不会移动激活位的事件，避免它们干扰换版来源判定。
        """
        events = self.registry.list_contract_events(limit=500)
        for event in events:  # 已按 event_id 倒序返回
            if event.event_type == EVENT_EMERGENCY_ROLLBACK:
                return EVENT_EMERGENCY_ROLLBACK
            if event.event_type == "ACTIVATE":
                return "ACTIVATE"
        return "ACTIVATE"

    def adjudicate_batch(self, pin: BatchContractPinned) -> BatchDispatchAdjudication:
        """批次算完后裁定：仅依据变更影响决定整批报价的放行/拦截。"""
        current_active = self.registry.get_active_contract()

        try:
            current_pinned = self.registry.get_contract(pin.pinned_version)
        except KeyError:
            return BatchDispatchAdjudication(
                batch_id=pin.batch_id,
                pinned_version=pin.pinned_version,
                pinned_digest=pin.pinned_digest,
                current_active_version=current_active.version,
                dispatch_decision=DISPATCH_BLOCKED,
                reason_code=REASON_REGISTRY_MISSING,
                reason_detail=(
                    f"pinned contract {pin.pinned_version!r} is no longer registered; "
                    "refuse to dispatch with an unregistered pricing scheme"
                ),
                compatible=False,
            )

        # 撤下判定优先于一切：钉选契约一旦撤下，无论当前激活位是谁都整批拦截
        if current_pinned.status == CONTRACT_STATUS_WITHDRAWN:
            return BatchDispatchAdjudication(
                batch_id=pin.batch_id,
                pinned_version=pin.pinned_version,
                pinned_digest=pin.pinned_digest,
                current_active_version=current_active.version,
                dispatch_decision=DISPATCH_BLOCKED,
                reason_code=REASON_WITHDRAWN,
                reason_detail=(
                    f"pinned contract {pin.pinned_version!r} was withdrawn mid-batch; "
                    "its pricing basis is revoked, whole batch held back from dispatch"
                ),
                compatible=False,
            )

        # 钉选契约仍是当前激活契约：批次口径未被换版影响，直接放行
        if current_active.version == pin.pinned_version:
            if current_pinned.digest == pin.pinned_digest:
                return BatchDispatchAdjudication(
                    batch_id=pin.batch_id,
                    pinned_version=pin.pinned_version,
                    pinned_digest=pin.pinned_digest,
                    current_active_version=current_active.version,
                    dispatch_decision=DISPATCH_ALLOWED,
                    reason_code=REASON_STILL_APPLICABLE,
                    reason_detail=(
                        f"pinned contract {pin.pinned_version!r} remains active with unchanged digest"
                    ),
                    compatible=True,
                )
            return BatchDispatchAdjudication(
                batch_id=pin.batch_id,
                pinned_version=pin.pinned_version,
                pinned_digest=pin.pinned_digest,
                current_active_version=current_active.version,
                dispatch_decision=DISPATCH_ALLOWED,
                reason_code=REASON_COMPATIBLE_EVOLUTION,
                reason_detail=(
                    f"pinned contract {pin.pinned_version!r} content evolved but stays the active "
                    "registered contract; migration view keeps offers dispatchable"
                ),
                compatible=True,
            )

        # 激活位已切到另一契约：按钉选契约 -> 当前激活契约的演进兼容性裁定影响
        diff = self.registry.diff_versions(pin.pinned_version, current_active.version)
        if diff.backward_compatible:
            return BatchDispatchAdjudication(
                batch_id=pin.batch_id,
                pinned_version=pin.pinned_version,
                pinned_digest=pin.pinned_digest,
                current_active_version=current_active.version,
                dispatch_decision=DISPATCH_ALLOWED,
                reason_code=REASON_COMPATIBLE_EVOLUTION,
                reason_detail=(
                    f"active contract moved {pin.pinned_version!r} -> {current_active.version!r} "
                    "through a backward-compatible evolution; pinned offers remain dispatchable"
                ),
                compatible=True,
            )

        switch_event = self._latest_activation_event_type()
        if switch_event == EVENT_EMERGENCY_ROLLBACK:
            reason_code = REASON_INCOMPATIBLE_ROLLBACK
            reason_detail = (
                f"emergency rollback switched active contract to {current_active.version!r}, which "
                f"is incompatible with pinned {pin.pinned_version!r}; whole batch held back once"
            )
        else:
            reason_code = REASON_INCOMPATIBLE_ACTIVATION
            reason_detail = (
                f"active contract switched to incompatible {current_active.version!r}; pinned "
                f"{pin.pinned_version!r} offers cannot share one still-applicable contract"
            )
        return BatchDispatchAdjudication(
            batch_id=pin.batch_id,
            pinned_version=pin.pinned_version,
            pinned_digest=pin.pinned_digest,
            current_active_version=current_active.version,
            dispatch_decision=DISPATCH_BLOCKED,
            reason_code=reason_code,
            reason_detail=reason_detail,
            compatible=False,
        )
