from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from posthog.clickhouse.event_source_receipts_schema import (
    EVENT_SOURCE_RECEIPT_GUARDS_TABLE,
    EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS,
    EVENT_SOURCE_RECEIPT_TTL_DAYS,
    EVENT_SOURCE_RECEIPTS_TABLE,
    SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE,
    SHARDED_EVENT_SOURCE_RECEIPTS_TABLE,
    SOURCE_INSERTED_AT_VERSION,
)
from posthog.dataclasses import frozen

MAX_SOURCE_RECEIPT_LOOKUP_BATCH = 10_000
MAX_SOURCE_RECEIPT_JSONL_RECORDS = 1000
MAX_SOURCE_RECEIPT_JSONL_BYTES = 1 << 20
_MAX_OPAQUE_FIELD_BYTES = 512
_MAX_OPAQUE_KEY_BYTES = 1800
_MAX_TEAM_ID = (1 << 63) - 1
_GUARD_QUERY_SETTINGS = {
    "skip_unavailable_shards": 0,
    "fallback_to_stale_replicas_for_distributed_queries": 0,
}


def _validate_opaque(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty opaque string")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError(f"{name} must be valid UTF-8") from error
    if len(encoded) > _MAX_OPAQUE_FIELD_BYTES:
        raise ValueError(f"{name} must be at most {_MAX_OPAQUE_FIELD_BYTES} UTF-8 bytes")
    return value


def _validate_opaque_key_bytes(*values: str) -> None:
    if sum(len(value.encode("utf-8")) for value in values) > _MAX_OPAQUE_KEY_BYTES:
        raise ValueError(f"copy key must be at most {_MAX_OPAQUE_KEY_BYTES} UTF-8 bytes")


def _validate_team_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > _MAX_TEAM_ID:
        raise ValueError("team_id must be a positive 64-bit integer")
    return value


def _normalize_utc_datetime(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_inserted_at(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _normalize_utc_datetime(value, "inserted_at")


def _normalize_event_uuid(value: UUID | str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as error:
            raise ValueError("event_uuid must be a UUID") from error
    raise TypeError("event_uuid must be a UUID")


@frozen
class SourceReceiptKey:
    team_id: int
    target_generation: str
    source_id: str
    copy_id: str

    def __post_init__(self) -> None:
        _validate_team_id(self.team_id)
        _validate_opaque(self.target_generation, "target_generation")
        _validate_opaque(self.source_id, "source_id")
        _validate_opaque(self.copy_id, "copy_id")
        _validate_opaque_key_bytes(self.target_generation, self.source_id, self.copy_id)


@frozen
class SourceReceipt:
    team_id: int
    target_generation: str
    source_id: str
    copy_id: str
    inserted_at: datetime | None
    recorded_at: datetime
    source_inserted_at_version: int = SOURCE_INSERTED_AT_VERSION

    def __post_init__(self) -> None:
        SourceReceiptKey(
            team_id=self.team_id,
            target_generation=self.target_generation,
            source_id=self.source_id,
            copy_id=self.copy_id,
        )
        if (
            isinstance(self.source_inserted_at_version, bool)
            or not isinstance(self.source_inserted_at_version, int)
            or self.source_inserted_at_version != SOURCE_INSERTED_AT_VERSION
        ):
            raise ValueError(f"unsupported source_inserted_at_version: {self.source_inserted_at_version!r}")
        object.__setattr__(self, "inserted_at", _normalize_inserted_at(self.inserted_at))
        object.__setattr__(self, "recorded_at", _normalize_utc_datetime(self.recorded_at, "recorded_at"))

    @property
    def key(self) -> SourceReceiptKey:
        return SourceReceiptKey(
            team_id=self.team_id,
            target_generation=self.target_generation,
            source_id=self.source_id,
            copy_id=self.copy_id,
        )


@frozen
class SourceReceiptRecord:
    receipt: SourceReceipt
    event_uuid: UUID
    guard_captured_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, SourceReceipt):
            raise TypeError("receipt must be a SourceReceipt")
        object.__setattr__(self, "event_uuid", _normalize_event_uuid(self.event_uuid))
        if self.guard_captured_at is not None:
            object.__setattr__(
                self,
                "guard_captured_at",
                _normalize_utc_datetime(self.guard_captured_at, "guard_captured_at"),
            )


@frozen
class SourceReceiptErasureKey:
    team_id: int
    target_table: str
    target_generation: str
    source_id: str
    copy_id: str
    event_uuid: UUID

    def __post_init__(self) -> None:
        _validate_team_id(self.team_id)
        _validate_opaque(self.target_table, "target_table")
        _validate_opaque(self.target_generation, "target_generation")
        _validate_opaque(self.source_id, "source_id")
        _validate_opaque(self.copy_id, "copy_id")
        _validate_opaque_key_bytes(self.target_generation, self.source_id, self.copy_id)
        object.__setattr__(self, "event_uuid", _normalize_event_uuid(self.event_uuid))


class SourceReceiptLookupStatus(StrEnum):
    MATCHED = "matched"
    MISSING = "missing"
    CONFLICTING = "conflicting"


@frozen
class SourceReceiptLookupResult:
    key: SourceReceiptKey
    status: SourceReceiptLookupStatus
    record: SourceReceiptRecord | None = None
    conflicting_records: tuple[SourceReceiptRecord, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.key, SourceReceiptKey):
            raise TypeError("key must be a SourceReceiptKey")
        if not isinstance(self.status, SourceReceiptLookupStatus):
            raise TypeError("status must be a SourceReceiptLookupStatus")
        if self.status is SourceReceiptLookupStatus.MATCHED:
            if self.record is None or self.conflicting_records:
                raise ValueError("a matched result requires exactly one record")
            if self.record.guard_captured_at is None:
                raise ValueError("a matched result requires guard evidence")
        elif self.status is SourceReceiptLookupStatus.MISSING:
            if self.record is not None or self.conflicting_records:
                raise ValueError("a missing result cannot carry records")
        elif self.record is not None or len(self.conflicting_records) < 2:
            raise ValueError("a conflicting result requires at least two records")

    @property
    def receipt(self) -> SourceReceipt | None:
        return self.record.receipt if self.record is not None else None

    @property
    def event_uuid(self) -> UUID | None:
        return self.record.event_uuid if self.record is not None else None

    @property
    def is_matched(self) -> bool:
        return self.status is SourceReceiptLookupStatus.MATCHED

    @property
    def is_missing(self) -> bool:
        return self.status is SourceReceiptLookupStatus.MISSING

    @property
    def is_conflicting(self) -> bool:
        return self.status is SourceReceiptLookupStatus.CONFLICTING


class SourceReceiptSink(Protocol):
    def record_source_receipts(self, records: Sequence[SourceReceiptRecord]) -> None: ...


def _lookup_placeholders(keys: Sequence[SourceReceiptKey]) -> tuple[str, dict[str, object]]:
    params: dict[str, object] = {}
    tuples: list[str] = []
    for index, key in enumerate(keys):
        params[f"team_id_{index}"] = key.team_id
        params[f"source_id_{index}"] = key.source_id
        params[f"copy_id_{index}"] = key.copy_id
        tuples.append(f"(%(team_id_{index})s, %(source_id_{index})s, %(copy_id_{index})s)")
    return ", ".join(tuples), params


def _load_receipt_guards(
    *,
    target_generation: str,
    target_table: str,
    unique_keys: Sequence[SourceReceiptKey],
    database: str,
    cluster: str,
) -> dict[SourceReceiptKey, tuple[datetime, bool]]:
    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.workload import Workload

    tuple_placeholders, guard_params = _lookup_placeholders(unique_keys)
    guard_params["target_table"] = target_table
    guard_params["target_generation"] = target_generation
    guard_params["cluster"] = cluster
    guard_key_filters = ", ".join(
        f"(%(team_id_{index})s, hex(sipHash128(%(source_id_{index})s, %(copy_id_{index})s)))"
        for index in range(len(unique_keys))
    )
    query = f"""
        WITH lookup_keys AS (
            SELECT arrayJoin([{tuple_placeholders}]) AS key
        )
        SELECT
            key.1 AS team_id,
            key.2 AS source_id,
            key.3 AS copy_id,
            countIf(guard.key_hash != '') AS guard_count,
            min(guard.captured_at) AS first_captured_at,
            max(guard.erased) AS erased
        FROM lookup_keys
        LEFT JOIN (
            SELECT team_id, target_table, target_generation, key_hash, captured_at, erased
            FROM clusterAllReplicas(%(cluster)s, {database}.{SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE})
            WHERE target_table = %(target_table)s
              AND target_generation = %(target_generation)s
              AND (team_id, key_hash) IN ({guard_key_filters})
        ) AS guard
          ON guard.team_id = key.1
         AND guard.target_table = %(target_table)s
         AND guard.target_generation = %(target_generation)s
         AND guard.key_hash = hex(sipHash128(key.2, key.3))
        GROUP BY team_id, source_id, copy_id
    """
    rows = sync_execute(query, guard_params, settings=_GUARD_QUERY_SETTINGS, workload=Workload.OFFLINE)
    guards: dict[SourceReceiptKey, tuple[datetime, bool]] = {}
    for team_id, source_id, copy_id, guard_count, first_captured_at, erased in rows:
        if not guard_count:
            continue
        key = SourceReceiptKey(
            team_id=team_id,
            target_generation=target_generation,
            source_id=source_id,
            copy_id=copy_id,
        )
        first_captured_at = _normalize_utc_datetime(first_captured_at, "captured_at")
        erased_flag = bool(erased)
        existing = guards.get(key)
        if existing is None:
            guards[key] = (first_captured_at, erased_flag)
        else:
            guards[key] = (min(existing[0], first_captured_at), existing[1] or erased_flag)
    return guards


def lookup_source_receipts(
    *,
    target_generation: str,
    target_table: str,
    keys: Sequence[SourceReceiptKey],
    max_batch_size: int = MAX_SOURCE_RECEIPT_LOOKUP_BATCH,
) -> dict[SourceReceiptKey, SourceReceiptLookupResult]:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.workload import Workload

    _validate_opaque(target_generation, "target_generation")
    _validate_opaque(target_table, "target_table")
    if isinstance(max_batch_size, bool) or not isinstance(max_batch_size, int) or max_batch_size <= 0:
        raise ValueError("max_batch_size must be a positive integer")

    unique_keys = list(dict.fromkeys(keys))
    if len(unique_keys) > max_batch_size:
        raise ValueError(f"at most {max_batch_size} receipt keys can be looked up at once")
    for key in unique_keys:
        if not isinstance(key, SourceReceiptKey):
            raise TypeError("keys must contain SourceReceiptKey values")
        if key.target_generation != target_generation:
            raise ValueError("all keys must belong to the requested target_generation")
    if not unique_keys:
        return {}

    tuple_placeholders, params = _lookup_placeholders(unique_keys)
    params["target_table"] = target_table
    params["target_generation"] = target_generation
    expires_before = datetime.now(UTC) - timedelta(days=EVENT_SOURCE_RECEIPT_TTL_DAYS)
    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        SELECT team_id, target_generation, source_id, copy_id, event_uuid, inserted_at,
               min(captured_at) AS recorded_at, _source_inserted_at_version
        FROM {database}.{EVENT_SOURCE_RECEIPTS_TABLE}
        WHERE target_table = %(target_table)s
          AND target_generation = %(target_generation)s
          AND (team_id, source_id, copy_id) IN ({tuple_placeholders})
        GROUP BY team_id, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version
    """
    rows = sync_execute(query, params, workload=Workload.OFFLINE)
    guards = _load_receipt_guards(
        target_generation=target_generation,
        target_table=target_table,
        unique_keys=unique_keys,
        database=database,
        cluster=settings.CLICKHOUSE_CLUSTER,
    )

    records_by_key: dict[SourceReceiptKey, dict[tuple[object, ...], SourceReceiptRecord]] = {
        key: {} for key in unique_keys
    }
    for team_id, stored_generation, source_id, copy_id, event_uuid, inserted_at, recorded_at, version in rows:
        if stored_generation != target_generation:
            raise ValueError("receipt target_generation does not match the lookup")
        key = SourceReceiptKey(
            team_id=team_id,
            target_generation=stored_generation,
            source_id=source_id,
            copy_id=copy_id,
        )
        if key not in records_by_key:
            continue
        receipt = SourceReceipt(
            team_id=team_id,
            target_generation=stored_generation,
            source_id=source_id,
            copy_id=copy_id,
            inserted_at=inserted_at,
            recorded_at=recorded_at,
            source_inserted_at_version=version,
        )
        record = SourceReceiptRecord(receipt=receipt, event_uuid=event_uuid)
        identity = (record.receipt.inserted_at, record.receipt.source_inserted_at_version, record.event_uuid)
        existing = records_by_key[key].get(identity)
        if existing is None or record.receipt.recorded_at < existing.receipt.recorded_at:
            records_by_key[key][identity] = record

    results: dict[SourceReceiptKey, SourceReceiptLookupResult] = {}
    for key in unique_keys:
        unique_records = list(records_by_key[key].values())
        guard = guards.get(key)
        if guard is None:
            results[key] = SourceReceiptLookupResult(key=key, status=SourceReceiptLookupStatus.MISSING)
            continue
        first_captured_at, erased = guard
        if erased or first_captured_at <= expires_before:
            results[key] = SourceReceiptLookupResult(key=key, status=SourceReceiptLookupStatus.MISSING)
            continue
        unique_records = [
            SourceReceiptRecord(
                receipt=SourceReceipt(
                    team_id=record.receipt.team_id,
                    target_generation=record.receipt.target_generation,
                    source_id=record.receipt.source_id,
                    copy_id=record.receipt.copy_id,
                    inserted_at=record.receipt.inserted_at,
                    recorded_at=min(record.receipt.recorded_at, first_captured_at),
                    source_inserted_at_version=record.receipt.source_inserted_at_version,
                ),
                event_uuid=record.event_uuid,
                guard_captured_at=first_captured_at,
            )
            for record in unique_records
        ]
        if not unique_records or min(record.receipt.recorded_at for record in unique_records) <= expires_before:
            results[key] = SourceReceiptLookupResult(key=key, status=SourceReceiptLookupStatus.MISSING)
        elif len(unique_records) == 1:
            results[key] = SourceReceiptLookupResult(
                key=key,
                status=SourceReceiptLookupStatus.MATCHED,
                record=unique_records[0],
            )
        else:
            conflicting_records = tuple(
                sorted(
                    unique_records,
                    key=lambda record: (
                        str(record.event_uuid),
                        record.receipt.inserted_at.isoformat() if record.receipt.inserted_at is not None else "",
                        record.receipt.source_inserted_at_version,
                        record.receipt.recorded_at.isoformat(),
                    ),
                )
            )
            results[key] = SourceReceiptLookupResult(
                key=key,
                status=SourceReceiptLookupStatus.CONFLICTING,
                conflicting_records=conflicting_records,
            )
    return results


def deliver_source_receipts(
    sink: SourceReceiptSink,
    *,
    target_generation: str,
    target_table: str,
    keys: Sequence[SourceReceiptKey],
) -> dict[SourceReceiptKey, SourceReceiptLookupResult]:
    results = lookup_source_receipts(
        target_generation=target_generation,
        target_table=target_table,
        keys=keys,
    )
    matched_records = [
        result.record
        for result in results.values()
        if result.status is SourceReceiptLookupStatus.MATCHED and result.record is not None
    ]
    if matched_records:
        sink.record_source_receipts(matched_records)
    return results


def resolve_target_generation(target_table: str) -> str:
    _validate_opaque(target_table, "target_table")
    try:
        return EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS[target_table]
    except KeyError as error:
        raise ValueError(f"target table {target_table!r} has no source receipt generation") from error


def _delete_source_receipt_rows(
    table: str,
    conditions: Sequence[str],
    params: dict[str, object],
) -> None:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE
    from posthog.clickhouse.workload import Workload

    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        DELETE FROM {database}.{table}
        {ON_CLUSTER_CLAUSE()}
        WHERE {" AND ".join(conditions)}
    """
    sync_execute(query, params, workload=Workload.OFFLINE)


def _insert_source_receipt_guard_tombstone(
    *,
    team_id: int,
    target_table: str,
    target_generation: str,
    source_id: str,
    copy_id: str,
) -> None:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.workload import Workload

    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        INSERT INTO {database}.{EVENT_SOURCE_RECEIPT_GUARDS_TABLE}
            (team_id, target_table, target_generation, key_hash, captured_at, erased, _version)
        SELECT
            %(team_id)s,
            %(target_table)s,
            %(target_generation)s,
            hex(sipHash128(%(source_id)s, %(copy_id)s)),
            now64(),
            1,
            toInt64(9223372036854775807)
    """
    sync_execute(
        query,
        {
            "team_id": team_id,
            "target_table": target_table,
            "target_generation": target_generation,
            "source_id": source_id,
            "copy_id": copy_id,
        },
        settings={"insert_distributed_sync": 1},
        workload=Workload.OFFLINE,
    )


def _sync_source_receipt_guard_replicas() -> None:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE
    from posthog.clickhouse.workload import Workload

    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        SYSTEM SYNC REPLICA {ON_CLUSTER_CLAUSE()} {database}.{SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE} LIGHTWEIGHT
    """
    sync_execute(query, workload=Workload.OFFLINE)


def _verify_source_receipt_guard_tombstone(
    *,
    team_id: int,
    target_table: str,
    target_generation: str,
    source_id: str,
    copy_id: str,
) -> None:
    from django.conf import settings

    from posthog.clickhouse.client import sync_execute
    from posthog.clickhouse.workload import Workload

    database = settings.CLICKHOUSE_DATABASE
    query = f"""
        SELECT max(erased)
        FROM clusterAllReplicas(%(cluster)s, {database}.{SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE})
        WHERE team_id = %(team_id)s
          AND target_table = %(target_table)s
          AND target_generation = %(target_generation)s
          AND key_hash = hex(sipHash128(%(source_id)s, %(copy_id)s))
    """
    rows = sync_execute(
        query,
        {
            "cluster": settings.CLICKHOUSE_CLUSTER,
            "team_id": team_id,
            "target_table": target_table,
            "target_generation": target_generation,
            "source_id": source_id,
            "copy_id": copy_id,
        },
        settings=_GUARD_QUERY_SETTINGS,
        workload=Workload.OFFLINE,
    )
    if not rows or rows[0][0] != 1:
        raise RuntimeError("source receipt guard tombstone is not visible")


def erase_source_receipts(
    *,
    team_id: int,
    target_table: str,
    target_generation: str,
    source_id: str,
    copy_id: str,
    event_uuid: UUID | str,
) -> None:
    key = SourceReceiptErasureKey(
        team_id=team_id,
        target_table=target_table,
        target_generation=target_generation,
        source_id=source_id,
        copy_id=copy_id,
        event_uuid=_normalize_event_uuid(event_uuid),
    )
    _insert_source_receipt_guard_tombstone(
        team_id=key.team_id,
        target_table=key.target_table,
        target_generation=key.target_generation,
        source_id=key.source_id,
        copy_id=key.copy_id,
    )
    _sync_source_receipt_guard_replicas()
    _verify_source_receipt_guard_tombstone(
        team_id=key.team_id,
        target_table=key.target_table,
        target_generation=key.target_generation,
        source_id=key.source_id,
        copy_id=key.copy_id,
    )
    _delete_source_receipt_rows(
        SHARDED_EVENT_SOURCE_RECEIPTS_TABLE,
        [
            "team_id = %(team_id)s",
            "target_table = %(target_table)s",
            "target_generation = %(target_generation)s",
            "source_id = %(source_id)s",
            "copy_id = %(copy_id)s",
            "event_uuid = %(event_uuid)s",
        ],
        {
            "team_id": key.team_id,
            "target_table": key.target_table,
            "target_generation": key.target_generation,
            "source_id": key.source_id,
            "copy_id": key.copy_id,
            "event_uuid": str(key.event_uuid),
        },
    )


def purge_source_receipts_for_team(*, team_id: int) -> None:
    _validate_team_id(team_id)
    _delete_source_receipt_rows(SHARDED_EVENT_SOURCE_RECEIPTS_TABLE, ["team_id = %(team_id)s"], {"team_id": team_id})
    _delete_source_receipt_rows(
        SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE,
        ["team_id = %(team_id)s"],
        {"team_id": team_id},
    )


def _format_utc_microseconds(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = _normalize_utc_datetime(value, "clock")
    return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _serialize_source_receipt_line(record: SourceReceiptRecord) -> str:
    if not isinstance(record, SourceReceiptRecord):
        raise TypeError("records must contain SourceReceiptRecord values")
    if record.guard_captured_at is None:
        raise ValueError("cannot serialize a source receipt without guard evidence")
    receipt = record.receipt
    recorded_at = min(receipt.recorded_at, record.guard_captured_at)
    line = json.dumps(
        {
            "team_id": receipt.team_id,
            "source_generation": receipt.target_generation,
            "source_id": receipt.source_id,
            "copy_id": receipt.copy_id,
            "event_uuid": str(record.event_uuid),
            "inserted_at": _format_utc_microseconds(receipt.inserted_at),
            "recorded_at": _format_utc_microseconds(recorded_at),
            "_source_inserted_at_version": receipt.source_inserted_at_version,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        line.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("source receipt contains an unpaired surrogate") from error
    return line


def serialize_source_receipts_jsonl(records: Sequence[SourceReceiptRecord]) -> str:
    if len(records) > MAX_SOURCE_RECEIPT_JSONL_RECORDS:
        raise ValueError(f"at most {MAX_SOURCE_RECEIPT_JSONL_RECORDS} source receipts fit in one JSONL batch")
    lines: list[str] = []
    byte_count = 0
    for record in records:
        line = _serialize_source_receipt_line(record)
        byte_count += len(line.encode("utf-8")) + 1
        if byte_count > MAX_SOURCE_RECEIPT_JSONL_BYTES:
            raise ValueError(f"source receipt JSONL batch exceeds {MAX_SOURCE_RECEIPT_JSONL_BYTES} bytes")
        lines.append(line + "\n")
    return "".join(lines)


def iter_source_receipts_jsonl_batches(records: Sequence[SourceReceiptRecord]) -> Iterator[str]:
    batch: list[str] = []
    byte_count = 0
    for record in records:
        line = _serialize_source_receipt_line(record)
        line_bytes = len(line.encode("utf-8")) + 1
        if line_bytes > MAX_SOURCE_RECEIPT_JSONL_BYTES:
            raise ValueError(f"source receipt JSONL record exceeds {MAX_SOURCE_RECEIPT_JSONL_BYTES} bytes")
        if batch and (
            len(batch) >= MAX_SOURCE_RECEIPT_JSONL_RECORDS or byte_count + line_bytes > MAX_SOURCE_RECEIPT_JSONL_BYTES
        ):
            yield "".join(batch)
            batch = []
            byte_count = 0
        batch.append(line + "\n")
        byte_count += line_bytes
        if len(batch) >= MAX_SOURCE_RECEIPT_JSONL_RECORDS:
            yield "".join(batch)
            batch = []
            byte_count = 0
    if batch:
        yield "".join(batch)
