from __future__ import annotations

from dataclasses import dataclass

# 整批报价的调度裁定
DISPATCH_ALLOWED = "DISPATCH_ALLOWED"
DISPATCH_BLOCKED = "DISPATCH_BLOCKED"


@dataclass(frozen=True)
class BatchContractPinned:
    """批次开工时钉选的唯一契约快照。"""

    batch_id: str
    pinned_version: str
    pinned_digest: str
    pinned_status: str
    active_version_at_pin: str
    requested_versions: tuple[str, ...]
    overridden_request_versions: tuple[str, ...]
    selection_reason: str

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "pinned_version": self.pinned_version,
            "pinned_digest": self.pinned_digest,
            "pinned_status": self.pinned_status,
            "active_version_at_pin": self.active_version_at_pin,
            "requested_versions": list(self.requested_versions),
            "overridden_request_versions": list(self.overridden_request_versions),
            "selection_reason": self.selection_reason,
        }


@dataclass(frozen=True)
class BatchDispatchAdjudication:
    """批次结束时依据换版影响作出的整批发单裁定。"""

    batch_id: str
    pinned_version: str
    pinned_digest: str
    current_active_version: str
    dispatch_decision: str
    reason_code: str
    reason_detail: str
    compatible: bool

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "pinned_version": self.pinned_version,
            "pinned_digest": self.pinned_digest,
            "current_active_version": self.current_active_version,
            "dispatch_decision": self.dispatch_decision,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "compatible": self.compatible,
        }


@dataclass(frozen=True)
class OfferDispatchMark:
    """单条报价随批次裁定加盖的发单标记，回执与台账共用同一份结论。"""

    dispatch_decision: str
    reason_code: str
    reason_detail: str
    contract_version: str
    contract_digest: str

    def to_dict(self) -> dict:
        return {
            "dispatch_decision": self.dispatch_decision,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "contract_version": self.contract_version,
            "contract_digest": self.contract_digest,
        }
