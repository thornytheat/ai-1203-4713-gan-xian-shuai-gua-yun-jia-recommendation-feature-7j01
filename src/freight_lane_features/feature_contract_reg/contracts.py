from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SUPPORTED_FIELD_TYPES: tuple[str, ...] = (
    "str",
    "int",
    "float",
    "bool",
    "list_str",
    "list_float",
    "list_dict",
)

ALLOWED_TYPE_WIDENINGS: dict[tuple[str, str], str] = {
    ("int", "float"): "numeric_widening",
    ("str", "list_str"): "scalar_to_list_widening",
    ("list_float", "list_dict"): "score_list_to_structured_metrics",
    ("int", "str"): "numeric_to_string_widening",
}

# 契约生命周期状态：已登记可用 / 已撤下（台账保留，不再受理新批次）
CONTRACT_STATUS_REGISTERED = "active"
CONTRACT_STATUS_WITHDRAWN = "withdrawn"

# 契约事件流水类型
EVENT_REGISTER = "REGISTER"
EVENT_UPDATE = "UPDATE"
EVENT_ACTIVATE = "ACTIVATE"
EVENT_ACTIVATE_REJECTED = "ACTIVATE_REJECTED"
EVENT_WITHDRAW = "WITHDRAW"
EVENT_EMERGENCY_ROLLBACK = "EMERGENCY_ROLLBACK"
EVENT_ROLLBACK_DEDUPED = "ROLLBACK_DEDUPED"


class ContractControlError(ValueError):
    """契约换版/回滚控制类错误的统一基类。"""


class IncompatibleContractError(ContractControlError):
    """不兼容的新版本不允许激活。"""


class ContractNotFoundError(ContractControlError):
    """目标契约未登记。"""


class ContractWithdrawnError(ContractControlError):
    """目标契约已撤下，不能再受理新批次或作为激活目标。"""


@dataclass(frozen=True)
class FieldSpec:
    name: str
    field_type: str
    required: bool = False
    default: Any = None
    min_value: float | None = None
    max_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "type": self.field_type,
            "required": self.required,
        }
        if self.default is not None:
            payload["default"] = self.default
        if self.min_value is not None:
            payload["min"] = self.min_value
        if self.max_value is not None:
            payload["max"] = self.max_value
        return payload

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "FieldSpec":
        return cls(
            name=name,
            field_type=str(raw["type"]),
            required=bool(raw.get("required", False)),
            default=raw.get("default"),
            min_value=float(raw["min"]) if raw.get("min") is not None else None,
            max_value=float(raw["max"]) if raw.get("max") is not None else None,
        )


@dataclass(frozen=True)
class ContractSchema:
    version: str
    status: str
    description: str
    fields: dict[str, FieldSpec]
    rename_map: dict[str, str] = field(default_factory=dict)
    type_widenings: dict[str, str] = field(default_factory=dict)
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "status": self.status,
            "description": self.description,
            "fields": {key: spec.to_dict() for key, spec in sorted(self.fields.items())},
            "rename_map": dict(sorted(self.rename_map.items())),
            "type_widenings": dict(sorted(self.type_widenings.items())),
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ContractSchema":
        raw_fields = raw.get("fields", {})
        parsed_fields = {
            field_name: FieldSpec.from_dict(field_name, field_body)
            for field_name, field_body in raw_fields.items()
        }
        return cls(
            version=str(raw["version"]).strip(),
            status=str(raw.get("status", "active")).strip(),
            description=str(raw.get("description", "")).strip(),
            fields=parsed_fields,
            rename_map={str(k): str(v) for k, v in (raw.get("rename_map") or {}).items()},
            type_widenings={str(k): str(v) for k, v in (raw.get("type_widenings") or {}).items()},
            digest=str(raw.get("digest", "")),
        )


@dataclass(frozen=True)
class SchemaDiffEntry:
    change_kind: str
    source_field: str
    target_field: str
    source_type: str
    target_type: str
    compatible: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_kind": self.change_kind,
            "source_field": self.source_field,
            "target_field": self.target_field,
            "source_type": self.source_type,
            "target_type": self.target_type,
            "compatible": self.compatible,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SchemaEvolutionDiff:
    source_version: str
    target_version: str
    backward_compatible: bool
    entries: tuple[SchemaDiffEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "target_version": self.target_version,
            "backward_compatible": self.backward_compatible,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class MigrationViewSpec:
    source_version: str
    target_version: str
    source_digest: str
    target_digest: str
    rename_map: dict[str, str]
    type_widenings: dict[str, str]
    default_values: dict[str, Any]
    required_target_fields: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "target_version": self.target_version,
            "source_digest": self.source_digest,
            "target_digest": self.target_digest,
            "rename_map": dict(self.rename_map),
            "type_widenings": dict(self.type_widenings),
            "default_values": dict(self.default_values),
            "required_target_fields": list(self.required_target_fields),
        }


@dataclass(frozen=True)
class ContractRegistrationReceipt:
    version: str
    digest: str
    status: str
    created: bool
    active_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "digest": self.digest,
            "status": self.status,
            "created": self.created,
            "active_version": self.active_version,
        }


@dataclass(frozen=True)
class ContractActivationReceipt:
    """换版激活回执：记录实际生效版本、兼容性裁定与理由。"""

    requested_version: str
    activated_version: str
    activated_digest: str
    previous_active_version: str
    event_type: str
    compatible: bool
    reason: str
    rollback_token: str = ""
    applied: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_version": self.requested_version,
            "activated_version": self.activated_version,
            "activated_digest": self.activated_digest,
            "previous_active_version": self.previous_active_version,
            "event_type": self.event_type,
            "compatible": self.compatible,
            "reason": self.reason,
            "rollback_token": self.rollback_token,
            "applied": self.applied,
        }


@dataclass(frozen=True)
class ContractWithdrawalReceipt:
    """契约撤下回执：撤下后台账保留，不影响已完成批次的血缘记录。"""

    version: str
    digest: str
    status: str
    reason: str
    applied: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "digest": self.digest,
            "status": self.status,
            "reason": self.reason,
            "applied": self.applied,
        }


@dataclass(frozen=True)
class ContractEventRecord:
    event_id: int
    version: str
    event_type: str
    digest: str
    reason: str
    rollback_token: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "version": self.version,
            "event_type": self.event_type,
            "digest": self.digest,
            "reason": self.reason,
            "rollback_token": self.rollback_token,
            "created_utc": self.created_utc,
        }
