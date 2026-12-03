from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from freight_lane_features.feature_contract_reg.contracts import (
    ALLOWED_TYPE_WIDENINGS,
    SUPPORTED_FIELD_TYPES,
    CONTRACT_STATUS_WITHDRAWN,
    EVENT_ACTIVATE,
    EVENT_ACTIVATE_REJECTED,
    EVENT_EMERGENCY_ROLLBACK,
    EVENT_REGISTER,
    EVENT_ROLLBACK_DEDUPED,
    EVENT_UPDATE,
    EVENT_WITHDRAW,
    ContractActivationReceipt,
    ContractControlError,
    ContractEventRecord,
    ContractNotFoundError,
    ContractRegistrationReceipt,
    ContractSchema,
    ContractWithdrawnError,
    ContractWithdrawalReceipt,
    IncompatibleContractError,
    MigrationViewSpec,
    SchemaDiffEntry,
    SchemaEvolutionDiff,
)


def compute_contract_digest(schema: ContractSchema) -> str:
    canonical_payload = {
        "version": schema.version,
        "fields": {name: spec.to_dict() for name, spec in sorted(schema.fields.items())},
        "rename_map": dict(sorted(schema.rename_map.items())),
        "type_widenings": dict(sorted(schema.type_widenings.items())),
    }
    serialized = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def validate_contract_schema(schema: ContractSchema) -> None:
    if not schema.version:
        raise ValueError("contract version must be non-empty")
    if not schema.fields:
        raise ValueError(f"contract {schema.version} must declare at least one field")
    for field_name, spec in schema.fields.items():
        if spec.field_type not in SUPPORTED_FIELD_TYPES:
            raise ValueError(
                f"unsupported field type {spec.field_type!r} for field {field_name!r}"
            )
        if spec.min_value is not None and spec.max_value is not None and spec.min_value > spec.max_value:
            raise ValueError(f"invalid range for field {field_name!r}: min > max")
    for legacy_name, target_name in schema.rename_map.items():
        if not legacy_name.strip():
            raise ValueError("rename_map contains empty legacy field name")
        if target_name not in schema.fields:
            raise ValueError(
                f"rename_map target {target_name!r} does not exist in contract {schema.version}"
            )


class FeatureContractRegistry:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize_db(self) -> None:
        with self._session() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feature_contracts (
                    version TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    description TEXT NOT NULL,
                    schema_json TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    updated_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contract_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    rollback_token TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # 对换版/回滚审计列做幂等迁移，兼容已存在的旧版 SQLite 台账
            existing_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(contract_events)").fetchall()
            }
            if "reason" not in existing_columns:
                conn.execute("ALTER TABLE contract_events ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
            if "rollback_token" not in existing_columns:
                conn.execute(
                    "ALTER TABLE contract_events ADD COLUMN rollback_token TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rollback_dedup (
                    rollback_token TEXT PRIMARY KEY,
                    target_version TEXT NOT NULL,
                    first_event_id INTEGER NOT NULL,
                    created_utc TEXT NOT NULL
                )
                """
            )
            conn.commit()

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _append_event(
        self,
        conn: sqlite3.Connection,
        version: str,
        event_type: str,
        digest: str,
        reason: str = "",
        rollback_token: str = "",
    ) -> int:
        cursor = conn.execute(
            """
            INSERT INTO contract_events (
                version, event_type, digest, created_utc, reason, rollback_token
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (version, event_type, digest, self._utc_now(), reason, rollback_token),
        )
        return int(cursor.lastrowid or 0)

    def _require_registered(self, conn: sqlite3.Connection, version: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT version, status, digest, is_active, schema_json FROM feature_contracts WHERE version = ?",
            (version,),
        ).fetchone()
        if row is None:
            raise ContractNotFoundError(f"feature contract version not found: {version!r}")
        if str(row["status"]) == CONTRACT_STATUS_WITHDRAWN:
            raise ContractWithdrawnError(
                f"feature contract {version!r} has been withdrawn and cannot serve new batches"
            )
        return row

    def get_contract_status(self, version: str) -> str:
        with self._session() as conn:
            row = conn.execute(
                "SELECT status FROM feature_contracts WHERE version = ?",
                (version,),
            ).fetchone()
        if row is None:
            raise ContractNotFoundError(f"feature contract version not found: {version!r}")
        return str(row["status"])

    def _sync_schema_status(
        self,
        conn: sqlite3.Connection,
        version: str,
        new_status: str,
    ) -> str:
        """同步更新表状态列与 schema_json 内嵌状态，保证 get_contract 读到最新生命周期。"""
        row = conn.execute(
            "SELECT schema_json FROM feature_contracts WHERE version = ?",
            (version,),
        ).fetchone()
        schema = ContractSchema.from_dict(json.loads(row["schema_json"]))
        refreshed = ContractSchema(
            version=schema.version,
            status=new_status,
            description=schema.description,
            fields=schema.fields,
            rename_map=schema.rename_map,
            type_widenings=schema.type_widenings,
            digest=schema.digest,
        )
        serialized = json.dumps(refreshed.to_dict(), sort_keys=True, ensure_ascii=False)
        conn.execute(
            "UPDATE feature_contracts SET status = ?, schema_json = ?, updated_utc = ? WHERE version = ?",
            (new_status, serialized, self._utc_now(), version),
        )
        return serialized

    def is_applicable(self, version: str) -> bool:
        """契约是否仍可用于新批次：已登记且未撤下。"""
        try:
            return self.get_contract_status(version) != CONTRACT_STATUS_WITHDRAWN
        except ContractNotFoundError:
            return False

    def get_journal_mode(self) -> str:
        with self._session() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def register_contract(
        self,
        schema: ContractSchema,
        activate: bool = False,
    ) -> ContractRegistrationReceipt:
        validate_contract_schema(schema)
        digest = compute_contract_digest(schema)
        stamped = ContractSchema(
            version=schema.version,
            status="active" if activate else schema.status,
            description=schema.description,
            fields=schema.fields,
            rename_map=schema.rename_map,
            type_widenings=schema.type_widenings,
            digest=digest,
        )
        serialized = json.dumps(stamped.to_dict(), sort_keys=True, ensure_ascii=False)
        now_utc = self._utc_now()

        with self._session() as conn:
            existing = conn.execute(
                "SELECT version, digest, is_active, status FROM feature_contracts WHERE version = ?",
                (stamped.version,),
            ).fetchone()
            if existing is not None and str(existing["status"]) == CONTRACT_STATUS_WITHDRAWN:
                raise ContractWithdrawnError(
                    f"feature contract {stamped.version!r} is withdrawn; register a new version "
                    "instead of reviving the withdrawn pricing scheme"
                )
            created = existing is None
            if activate:
                conn.execute("UPDATE feature_contracts SET is_active = 0")
            active_flag = 1 if activate else (int(existing["is_active"]) if existing else 0)
            conn.execute(
                """
                INSERT INTO feature_contracts (
                    version, status, description, schema_json, digest, is_active, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version) DO UPDATE SET
                    status = excluded.status,
                    description = excluded.description,
                    schema_json = excluded.schema_json,
                    digest = excluded.digest,
                    is_active = excluded.is_active,
                    updated_utc = excluded.updated_utc
                """,
                (
                    stamped.version,
                    stamped.status,
                    stamped.description,
                    serialized,
                    digest,
                    active_flag,
                    now_utc,
                ),
            )
            event_type = EVENT_REGISTER if created else EVENT_UPDATE
            self._append_event(conn, stamped.version, event_type, digest)
            active_row = conn.execute(
                "SELECT version FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            active_version = str(active_row["version"]) if active_row else stamped.version
            if active_row is None:
                conn.execute(
                    "UPDATE feature_contracts SET is_active = 1 WHERE version = ?",
                    (stamped.version,),
                )
            conn.commit()

        return ContractRegistrationReceipt(
            version=stamped.version,
            digest=digest,
            status=stamped.status,
            created=created,
            active_version=active_version,
        )

    def bootstrap_from_config(self, config_payload: dict[str, Any]) -> list[ContractRegistrationReceipt]:
        target_active = str(config_payload.get("active_version", "v2")).strip()
        receipts: list[ContractRegistrationReceipt] = []
        for raw_contract in config_payload.get("contracts", []):
            schema = ContractSchema.from_dict(raw_contract)
            with self._session() as conn:
                existing = conn.execute(
                    "SELECT version FROM feature_contracts WHERE version = ?",
                    (schema.version,),
                ).fetchone()
            if existing is not None:
                # 已登记契约（含已撤下契约）不能被配置引导静默覆盖，保证撤下/回滚状态持久
                continue
            receipt = self.register_contract(
                schema,
                activate=(schema.version == target_active),
            )
            receipts.append(receipt)

        # 仅当库内尚无激活契约时，才按配置建立激活位
        with self._session() as conn:
            active_row = conn.execute(
                "SELECT version FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
        if active_row is None:
            try:
                self.activate_registered_version(
                    target_active,
                    reason="bootstrap_initial_active_version",
                )
            except ContractControlError:
                self.set_active_version(target_active)
        return receipts

    def get_contract(self, version: str) -> ContractSchema:
        with self._session() as conn:
            row = conn.execute(
                "SELECT schema_json FROM feature_contracts WHERE version = ?",
                (version,),
            ).fetchone()
        if row is None:
            raise KeyError(f"feature contract version not found: {version!r}")
        return ContractSchema.from_dict(json.loads(row["schema_json"]))

    def get_active_contract(self) -> ContractSchema:
        with self._session() as conn:
            row = conn.execute(
                "SELECT schema_json FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
        if row is None:
            raise KeyError("no active feature contract registered")
        return ContractSchema.from_dict(json.loads(row["schema_json"]))

    def set_active_version(self, version: str) -> ContractSchema:
        with self._session() as conn:
            row = self._require_registered(conn, version)
            schema = ContractSchema.from_dict(json.loads(row["schema_json"]))
            now_utc = self._utc_now()
            conn.execute("UPDATE feature_contracts SET is_active = 0")
            conn.execute(
                "UPDATE feature_contracts SET is_active = 1, updated_utc = ? WHERE version = ?",
                (now_utc, version),
            )
            self._append_event(conn, version, EVENT_ACTIVATE, schema.digest)
            conn.commit()
        return schema

    def _compatibility_reason(self, diff: SchemaEvolutionDiff) -> tuple[bool, str]:
        if diff.backward_compatible:
            return True, "backward_compatible_evolution"
        breaking = [entry for entry in diff.entries if not entry.compatible]
        detail = "; ".join(
            f"{entry.change_kind}({entry.source_field or entry.target_field})"
            for entry in breaking
        )
        return False, f"incompatible_change:{detail}"

    def activate_registered_version(
        self,
        version: str,
        reason: str = "",
    ) -> ContractActivationReceipt:
        """常规换版激活：不兼容的新版本不能激活，激活被拒并登记审计事件。"""
        now_utc = self._utc_now()
        max_attempts = 20
        rejection: IncompatibleContractError | None = None
        while True:
            max_attempts -= 1
            try:
                with self._write_transaction() as conn:
                    target_row = self._require_registered(conn, version)
                    target_schema = ContractSchema.from_dict(json.loads(target_row["schema_json"]))
                    active_row = conn.execute(
                        "SELECT version, digest, schema_json FROM feature_contracts WHERE is_active = 1 LIMIT 1"
                    ).fetchone()
                    previous_version = str(active_row["version"]) if active_row else ""

                    if active_row is not None and str(active_row["version"]) == version:
                        self._append_event(
                            conn,
                            version,
                            EVENT_ACTIVATE,
                            target_schema.digest,
                            reason=reason or "idempotent_reactivation_same_version",
                        )
                        return ContractActivationReceipt(
                            requested_version=version,
                            activated_version=version,
                            activated_digest=target_schema.digest,
                            previous_active_version=previous_version,
                            event_type=EVENT_ACTIVATE,
                            compatible=True,
                            reason=reason or "idempotent_reactivation_same_version",
                            applied=False,
                        )

                    diff = self.diff_versions(previous_version, version) if previous_version else None
                    compatible, detail_reason = (
                        self._compatibility_reason(diff)
                        if diff is not None
                        else (True, "first_contract_activation")
                    )
                    full_reason = reason or detail_reason
                    if not compatible:
                        # 先在事务内落审计事件，事务提交后再抛出拒绝异常
                        self._append_event(
                            conn,
                            version,
                            EVENT_ACTIVATE_REJECTED,
                            target_schema.digest,
                            reason=full_reason,
                        )
                        rejection = IncompatibleContractError(
                            f"refuse to activate incompatible contract {version!r}: {full_reason}"
                        )
                    else:
                        conn.execute("UPDATE feature_contracts SET is_active = 0")
                        conn.execute(
                            "UPDATE feature_contracts SET is_active = 1, updated_utc = ? WHERE version = ?",
                            (now_utc, version),
                        )
                        self._append_event(
                            conn,
                            version,
                            EVENT_ACTIVATE,
                            target_schema.digest,
                            reason=full_reason,
                        )
                break
            except sqlite3.OperationalError as exc:
                if max_attempts <= 0 or "locked" not in str(exc).lower():
                    raise
                time.sleep(0.02)

        if rejection is not None:
            raise rejection

        return ContractActivationReceipt(
            requested_version=version,
            activated_version=version,
            activated_digest=target_schema.digest,
            previous_active_version=previous_version,
            event_type=EVENT_ACTIVATE,
            compatible=True,
            reason=full_reason,
            applied=True,
        )

    def withdraw_contract(
        self,
        version: str,
        reason: str = "",
    ) -> ContractWithdrawalReceipt:
        """撤下契约：保留台账与血缘，仅阻止新批次继续沿用。激活中的契约需先换版再撤下。"""
        if not reason.strip():
            raise ContractControlError("withdrawal reason must be non-empty")
        max_attempts = 20
        while True:
            max_attempts -= 1
            try:
                with self._write_transaction() as conn:
                    row = self._require_registered(conn, version)
                    if int(row["is_active"]) == 1:
                        raise ContractControlError(
                            f"cannot withdraw active contract {version!r}; activate another version first"
                        )
                    self._sync_schema_status(conn, version, CONTRACT_STATUS_WITHDRAWN)
                    self._append_event(
                        conn,
                        version,
                        EVENT_WITHDRAW,
                        str(row["digest"]),
                        reason=reason,
                    )
                break
            except ContractControlError:
                raise
            except sqlite3.OperationalError as exc:
                if max_attempts <= 0 or "locked" not in str(exc).lower():
                    raise
                time.sleep(0.02)
        return ContractWithdrawalReceipt(
            version=version,
            digest=str(row["digest"]),
            status=CONTRACT_STATUS_WITHDRAWN,
            reason=reason,
            applied=True,
        )

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        """以 BEGIN IMMEDIATE 立即取写锁，串行化换版/回滚等控制操作，避免并发竞争。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def emergency_rollback(
        self,
        target_version: str,
        rollback_token: str,
        reason: str,
    ) -> ContractActivationReceipt:
        """紧急回滚：同一 rollback_token 重试只生效一次；原报价台账保留不删改。

        回滚是受控例外，允许切回与当前激活版本不兼容的旧契约，兼容性结论仍写入回执与台账。
        并发同令牌重试通过写锁串行化，保证只有一个请求真正执行切换。
        """
        token = str(rollback_token).strip()
        if not token:
            raise ContractControlError("rollback_token must be non-empty")
        if not reason.strip():
            raise ContractControlError("rollback reason must be non-empty")

        max_attempts = 20
        while True:
            max_attempts -= 1
            try:
                return self._emergency_rollback_locked(target_version, token, reason)
            except sqlite3.IntegrityError as exc:
                # 极端并发下另一事务已抢先提交同令牌：退化为一次只读去重查询
                if max_attempts <= 0:
                    raise
                with self._session() as check_conn:
                    dedup_row = check_conn.execute(
                        "SELECT target_version FROM rollback_dedup WHERE rollback_token = ?",
                        (token,),
                    ).fetchone()
                if dedup_row is not None:
                    return self._build_dedup_receipt(target_version, token, reason)
                raise ContractControlError(f"rollback contention failed: {exc}") from exc
            except sqlite3.OperationalError as exc:
                if max_attempts <= 0 or "locked" not in str(exc).lower():
                    raise
                time.sleep(0.02)

    def _build_dedup_receipt(
        self,
        target_version: str,
        token: str,
        reason: str,
    ) -> ContractActivationReceipt:
        with self._session() as conn:
            dedup_row = conn.execute(
                "SELECT target_version FROM rollback_dedup WHERE rollback_token = ?",
                (token,),
            ).fetchone()
            current_active = conn.execute(
                "SELECT version, digest FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            target_row = self._require_registered(conn, target_version)
            target_schema = ContractSchema.from_dict(json.loads(target_row["schema_json"]))
            self._append_event(
                conn,
                str(dedup_row["target_version"]),
                EVENT_ROLLBACK_DEDUPED,
                target_schema.digest,
                reason=f"deduped retry of token {token}: {reason}",
                rollback_token=token,
            )
            conn.commit()
        return ContractActivationReceipt(
            requested_version=target_version,
            activated_version=str(current_active["version"]),
            activated_digest=str(current_active["digest"]),
            previous_active_version="",
            event_type=EVENT_ROLLBACK_DEDUPED,
            compatible=False,
            reason=f"rollback token {token} already applied; retry is a no-op",
            rollback_token=token,
            applied=False,
        )

    def _emergency_rollback_locked(
        self,
        target_version: str,
        token: str,
        reason: str,
    ) -> ContractActivationReceipt:
        with self._write_transaction() as conn:
            dedup_row = conn.execute(
                "SELECT rollback_token, target_version, first_event_id FROM rollback_dedup WHERE rollback_token = ?",
                (token,),
            ).fetchone()
            target_row = self._require_registered(conn, target_version)
            target_schema = ContractSchema.from_dict(json.loads(target_row["schema_json"]))
            active_row = conn.execute(
                "SELECT version, digest FROM feature_contracts WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            previous_version = str(active_row["version"]) if active_row else ""

            if dedup_row is not None:
                # 同一次紧急回滚的重试：只登记去重事件，绝不再产生第二次切换
                self._append_event(
                    conn,
                    str(dedup_row["target_version"]),
                    EVENT_ROLLBACK_DEDUPED,
                    target_schema.digest,
                    reason=f"deduped retry of token {token}: {reason}",
                    rollback_token=token,
                )
                current_active = conn.execute(
                    "SELECT version, digest FROM feature_contracts WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                return ContractActivationReceipt(
                    requested_version=target_version,
                    activated_version=str(current_active["version"]),
                    activated_digest=str(current_active["digest"]),
                    previous_active_version=previous_version,
                    event_type=EVENT_ROLLBACK_DEDUPED,
                    compatible=False,
                    reason=f"rollback token {token} already applied; retry is a no-op",
                    rollback_token=token,
                    applied=False,
                )

            diff = self.diff_versions(previous_version, target_version) if previous_version else None
            compatible, detail_reason = (
                self._compatibility_reason(diff)
                if diff is not None
                else (True, "first_contract_activation")
            )
            full_reason = f"{reason} | {detail_reason}"
            conn.execute("UPDATE feature_contracts SET is_active = 0")
            conn.execute(
                "UPDATE feature_contracts SET is_active = 1, updated_utc = ? WHERE version = ?",
                (self._utc_now(), target_version),
            )
            event_id = self._append_event(
                conn,
                target_version,
                EVENT_EMERGENCY_ROLLBACK,
                target_schema.digest,
                reason=full_reason,
                rollback_token=token,
            )
            conn.execute(
                """
                INSERT INTO rollback_dedup (rollback_token, target_version, first_event_id, created_utc)
                VALUES (?, ?, ?, ?)
                """,
                (token, target_version, event_id, self._utc_now()),
            )

        return ContractActivationReceipt(
            requested_version=target_version,
            activated_version=target_version,
            activated_digest=target_schema.digest,
            previous_active_version=previous_version,
            event_type=EVENT_EMERGENCY_ROLLBACK,
            compatible=compatible,
            reason=full_reason,
            rollback_token=token,
            applied=True,
        )

    def list_contract_events(
        self,
        version: str | None = None,
        event_type: str | None = None,
        limit: int = 100,
    ) -> list[ContractEventRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if version:
            clauses.append("version = ?")
            params.append(version)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = max(1, min(500, int(limit)))
        sql = (
            "SELECT event_id, version, event_type, digest, created_utc, reason, rollback_token "
            f"FROM contract_events {where_sql} ORDER BY event_id DESC LIMIT ?"
        )
        params.append(limit_val)
        with self._session() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            ContractEventRecord(
                event_id=int(row["event_id"]),
                version=str(row["version"]),
                event_type=str(row["event_type"]),
                digest=str(row["digest"]),
                reason=str(row["reason"] or ""),
                rollback_token=str(row["rollback_token"] or ""),
                created_utc=str(row["created_utc"]),
            )
            for row in rows
        ]

    def list_contracts(self) -> list[ContractSchema]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT schema_json FROM feature_contracts ORDER BY version ASC"
            ).fetchall()
        return [ContractSchema.from_dict(json.loads(row["schema_json"])) for row in rows]

    def diff_versions(self, source_version: str, target_version: str) -> SchemaEvolutionDiff:
        source = self.get_contract(source_version)
        target = self.get_contract(target_version)
        entries: list[SchemaDiffEntry] = []
        backward_compatible = True
        consumed_targets: set[str] = set()

        for source_name, source_spec in sorted(source.fields.items()):
            mapped_target = target.rename_map.get(source_name, source_name)
            if mapped_target not in target.fields:
                backward_compatible = False
                entries.append(
                    SchemaDiffEntry(
                        change_kind="removed_field",
                        source_field=source_name,
                        target_field="",
                        source_type=source_spec.field_type,
                        target_type="",
                        compatible=False,
                        detail=f"field {source_name} removed without alias mapping",
                    )
                )
                continue
            consumed_targets.add(mapped_target)
            target_spec = target.fields[mapped_target]
            is_renamed = mapped_target != source_name
            if source_spec.field_type != target_spec.field_type:
                pair = (source_spec.field_type, target_spec.field_type)
                widen_rule = ALLOWED_TYPE_WIDENINGS.get(pair)
                if widen_rule is None:
                    backward_compatible = False
                    entries.append(
                        SchemaDiffEntry(
                            change_kind="incompatible_type_change",
                            source_field=source_name,
                            target_field=mapped_target,
                            source_type=source_spec.field_type,
                            target_type=target_spec.field_type,
                            compatible=False,
                            detail=f"type change {source_spec.field_type} -> {target_spec.field_type} is not safe",
                        )
                    )
                else:
                    entries.append(
                        SchemaDiffEntry(
                            change_kind="rename_and_widen" if is_renamed else "type_widening",
                            source_field=source_name,
                            target_field=mapped_target,
                            source_type=source_spec.field_type,
                            target_type=target_spec.field_type,
                            compatible=True,
                            detail=f"widening rule: {widen_rule}",
                        )
                    )
            elif is_renamed:
                entries.append(
                    SchemaDiffEntry(
                        change_kind="field_renamed",
                        source_field=source_name,
                        target_field=mapped_target,
                        source_type=source_spec.field_type,
                        target_type=target_spec.field_type,
                        compatible=True,
                        detail=f"renamed via contract mapping {source_name} -> {mapped_target}",
                    )
                )

        for target_name, target_spec in sorted(target.fields.items()):
            if target_name in consumed_targets:
                continue
            is_safe_addition = (not target_spec.required) or (target_spec.default is not None)
            if not is_safe_addition:
                backward_compatible = False
            entries.append(
                SchemaDiffEntry(
                    change_kind="added_optional_field" if is_safe_addition else "added_required_field",
                    source_field="",
                    target_field=target_name,
                    source_type="",
                    target_type=target_spec.field_type,
                    compatible=is_safe_addition,
                    detail="safe optional addition with default" if is_safe_addition else "breaking required addition",
                )
            )

        return SchemaEvolutionDiff(
            source_version=source_version,
            target_version=target_version,
            backward_compatible=backward_compatible,
            entries=tuple(entries),
        )

    def build_migration_view(self, source_version: str, target_version: str) -> MigrationViewSpec:
        source = self.get_contract(source_version)
        target = self.get_contract(target_version)
        defaults: dict[str, Any] = {}
        required_fields: list[str] = []
        for field_name, spec in sorted(target.fields.items()):
            if spec.default is not None:
                defaults[field_name] = spec.default
            if spec.required:
                required_fields.append(field_name)

        effective_renames: dict[str, str] = {}
        if source_version != target_version:
            for old_name, new_name in target.rename_map.items():
                if old_name in source.fields or old_name not in target.fields:
                    effective_renames[old_name] = new_name

        return MigrationViewSpec(
            source_version=source.version,
            target_version=target.version,
            source_digest=source.digest,
            target_digest=target.digest,
            rename_map=effective_renames,
            type_widenings=dict(target.type_widenings),
            default_values=defaults,
            required_target_fields=tuple(required_fields),
        )
