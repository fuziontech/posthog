import json
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.event_source_receipts import (
    MAX_SOURCE_RECEIPT_JSONL_BYTES,
    MAX_SOURCE_RECEIPT_JSONL_RECORDS,
    SourceReceipt,
    SourceReceiptKey,
    SourceReceiptLookupStatus,
    SourceReceiptRecord,
    deliver_source_receipts,
    erase_source_receipts,
    iter_source_receipts_jsonl_batches,
    lookup_source_receipts,
    purge_source_receipts_for_team,
    resolve_target_generation,
    serialize_source_receipts_jsonl,
)


@pytest.mark.parametrize("version", [1.0, True, "1", 2])
def test_source_receipt_rejects_unsupported_version_values(version) -> None:
    with pytest.raises(ValueError):
        SourceReceipt(
            team_id=1,
            target_generation="generation",
            source_id="source",
            copy_id="copy",
            inserted_at=None,
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
            source_inserted_at_version=version,
        )


def _multibyte_id(prefix: str, index: int) -> str:
    stem = f"{prefix}-{index:04d}-"
    remaining = 512 - len(stem.encode("utf-8"))
    return stem + "é" * (remaining // 2)


def _receipt_record(
    *,
    index: int = 0,
    source_id: str | None = None,
    copy_id: str | None = None,
    guard_captured_at: datetime | None = datetime(2026, 12, 15, 12, 0, 1, 123456, tzinfo=UTC),
    recorded_at: datetime = datetime(2026, 12, 15, 12, 0, 1, 123456, tzinfo=UTC),
) -> SourceReceiptRecord:
    return SourceReceiptRecord(
        receipt=SourceReceipt(
            team_id=7,
            target_generation="sharded_events-v1",
            source_id=source_id if source_id is not None else f"source-{index}",
            copy_id=copy_id if copy_id is not None else f"copy-{index}",
            inserted_at=None,
            recorded_at=recorded_at,
        ),
        event_uuid=UUID(f"00000000-0000-4000-8000-{index:012d}"),
        guard_captured_at=guard_captured_at,
    )


def test_serialize_source_receipts_jsonl_matches_clock_import_contract() -> None:
    null_record = SourceReceiptRecord(
        receipt=SourceReceipt(
            team_id=7,
            target_generation="sharded_events-v1",
            source_id="source-null",
            copy_id="copy-null",
            inserted_at=None,
            recorded_at=datetime(2026, 12, 15, 12, 0, 1, 123456, tzinfo=UTC),
        ),
        event_uuid=UUID("ABCDEF01-2345-6789-ABCD-EF0123456789"),
        guard_captured_at=datetime(2026, 12, 15, 12, 0, 1, 123456, tzinfo=UTC),
    )
    offset_record = SourceReceiptRecord(
        receipt=SourceReceipt(
            team_id=7,
            target_generation="sharded_events-v1",
            source_id="source-offset",
            copy_id="copy-offset",
            inserted_at=datetime(2026, 12, 15, 14, 0, 0, 654321, tzinfo=timezone(timedelta(hours=2))),
            recorded_at=datetime(2026, 12, 15, 14, 0, 1, 1, tzinfo=timezone(timedelta(hours=2))),
        ),
        event_uuid=UUID("12345678-1234-5678-9abc-def012345678"),
        guard_captured_at=datetime(2026, 12, 15, 14, 0, 1, 1, tzinfo=timezone(timedelta(hours=2))),
    )
    output = serialize_source_receipts_jsonl([null_record, offset_record])
    assert output.endswith("\n")
    assert [json.loads(line) for line in output.splitlines()] == [
        {
            "team_id": 7,
            "source_generation": "sharded_events-v1",
            "source_id": "source-null",
            "copy_id": "copy-null",
            "event_uuid": "abcdef01-2345-6789-abcd-ef0123456789",
            "inserted_at": None,
            "recorded_at": "2026-12-15T12:00:01.123456Z",
            "_source_inserted_at_version": 1,
        },
        {
            "team_id": 7,
            "source_generation": "sharded_events-v1",
            "source_id": "source-offset",
            "copy_id": "copy-offset",
            "event_uuid": "12345678-1234-5678-9abc-def012345678",
            "inserted_at": "2026-12-15T12:00:00.654321Z",
            "recorded_at": "2026-12-15T12:00:01.000001Z",
            "_source_inserted_at_version": 1,
        },
    ]
    assert serialize_source_receipts_jsonl([]) == ""


def test_serializer_refuses_unguarded_evidence() -> None:
    unguarded = _receipt_record(guard_captured_at=None)
    with pytest.raises(ValueError, match="guard evidence"):
        serialize_source_receipts_jsonl([unguarded])
    with pytest.raises(ValueError, match="guard evidence"):
        list(iter_source_receipts_jsonl_batches([unguarded]))


def test_serializer_clamps_recorded_at_to_guard_captured_at() -> None:
    guard_captured_at = datetime(2026, 12, 15, 12, 0, 1, 123456, tzinfo=UTC)
    record = _receipt_record(
        guard_captured_at=guard_captured_at,
        recorded_at=guard_captured_at + timedelta(hours=1),
    )
    payload = json.loads(serialize_source_receipts_jsonl([record]))
    assert payload["recorded_at"] == "2026-12-15T12:00:01.123456Z"


def test_source_receipt_key_enforces_utf8_byte_limits_and_int64_team_id() -> None:
    max_id = "é" * 256
    assert len(max_id.encode("utf-8")) == 512
    key = SourceReceiptKey(team_id=(1 << 63) - 1, target_generation="g", source_id=max_id, copy_id=max_id)
    assert key.source_id == max_id
    with pytest.raises(ValueError, match="512 UTF-8 bytes"):
        SourceReceiptKey(team_id=1, target_generation="g", source_id=max_id + "a", copy_id="c")
    for invalid_team_id in [True, 0, -1, 1 << 63]:
        with pytest.raises(ValueError, match="64-bit integer"):
            SourceReceiptKey(team_id=invalid_team_id, target_generation="g", source_id="s", copy_id="c")


def test_jsonl_batches_respect_record_and_byte_bounds() -> None:
    records = [_receipt_record(index=index) for index in range(MAX_SOURCE_RECEIPT_JSONL_RECORDS + 1)]
    assert len({record.receipt.key for record in records}) == len(records)
    batches = list(iter_source_receipts_jsonl_batches(records))
    assert [len(batch.splitlines()) for batch in batches] == [MAX_SOURCE_RECEIPT_JSONL_RECORDS, 1]
    assert all(len(batch.encode("utf-8")) <= MAX_SOURCE_RECEIPT_JSONL_BYTES for batch in batches)
    with pytest.raises(ValueError):
        serialize_source_receipts_jsonl(records)

    multibyte_records = [
        _receipt_record(
            index=index,
            source_id=_multibyte_id("source", index),
            copy_id=_multibyte_id("copy", index),
        )
        for index in range(MAX_SOURCE_RECEIPT_JSONL_RECORDS)
    ]
    assert len({record.receipt.key for record in multibyte_records}) == len(multibyte_records)
    assert all(len(record.receipt.source_id.encode("utf-8")) <= 512 for record in multibyte_records)
    multibyte_batches = list(iter_source_receipts_jsonl_batches(multibyte_records))
    assert len(multibyte_batches) > 1
    assert all(len(batch.encode("utf-8")) <= MAX_SOURCE_RECEIPT_JSONL_BYTES for batch in multibyte_batches)
    assert sum(len(batch.splitlines()) for batch in multibyte_batches) == len(multibyte_records)
    assert all(len(batch.splitlines()) <= MAX_SOURCE_RECEIPT_JSONL_RECORDS for batch in multibyte_batches)
    assert "é" in multibyte_batches[0]
    with pytest.raises(ValueError):
        serialize_source_receipts_jsonl(multibyte_records)

    per_line = len(serialize_source_receipts_jsonl([multibyte_records[0]]).encode("utf-8"))
    records_by_bytes = MAX_SOURCE_RECEIPT_JSONL_BYTES // per_line
    assert records_by_bytes < MAX_SOURCE_RECEIPT_JSONL_RECORDS
    boundary_records = [
        _receipt_record(
            index=index,
            source_id=_multibyte_id("source", index),
            copy_id=_multibyte_id("copy", index),
        )
        for index in range(records_by_bytes + 1)
    ]
    boundary_batches = list(iter_source_receipts_jsonl_batches(boundary_records))
    assert [len(batch.splitlines()) for batch in boundary_batches] == [records_by_bytes, 1]
    assert len(boundary_batches[0].encode("utf-8")) == records_by_bytes * per_line
    assert len(boundary_batches[0].encode("utf-8")) + per_line > MAX_SOURCE_RECEIPT_JSONL_BYTES


def test_lookup_requires_guard_even_when_receipt_is_visible(monkeypatch) -> None:
    generation = resolve_target_generation("sharded_events")
    key = SourceReceiptKey(team_id=7, target_generation=generation, source_id="source-lag", copy_id="copy-lag")
    event_uuid = uuid4()
    now = datetime.now(UTC)
    receipt_row = (7, generation, key.source_id, key.copy_id, event_uuid, None, now, 1)

    def fake_sync_execute(query, args=None, settings=None, **kwargs):
        if "clusterAllReplicas" in query:
            return []
        return [receipt_row]

    monkeypatch.setattr("posthog.clickhouse.client.sync_execute", fake_sync_execute)
    result = lookup_source_receipts(target_generation=generation, target_table="sharded_events", keys=[key])[key]
    assert result.status is SourceReceiptLookupStatus.MISSING


def test_lookup_treats_any_replica_tombstone_as_erased(monkeypatch) -> None:
    generation = resolve_target_generation("sharded_events")
    key = SourceReceiptKey(team_id=7, target_generation=generation, source_id="source-stale", copy_id="copy-stale")
    event_uuid = uuid4()
    now = datetime.now(UTC)
    receipt_row = (7, generation, key.source_id, key.copy_id, event_uuid, None, now, 1)
    guard_rows = [
        (7, key.source_id, key.copy_id, 1, now, 0),
        (7, key.source_id, key.copy_id, 1, now, 1),
    ]
    queries = []
    query_settings = []

    def fake_sync_execute(query, args=None, settings=None, **kwargs):
        queries.append(query)
        query_settings.append(settings)
        if "clusterAllReplicas" in query:
            return guard_rows
        return [receipt_row]

    monkeypatch.setattr("posthog.clickhouse.client.sync_execute", fake_sync_execute)
    result = lookup_source_receipts(target_generation=generation, target_table="sharded_events", keys=[key])[key]
    assert result.status is SourceReceiptLookupStatus.MISSING
    guard_query = next(query for query in queries if "clusterAllReplicas" in query)
    assert "AND (team_id, key_hash) IN" in guard_query
    assert "hex(sipHash128(%(source_id_0)s, %(copy_id_0)s))" in guard_query
    assert query_settings[1] == {
        "skip_unavailable_shards": 0,
        "fallback_to_stale_replicas_for_distributed_queries": 0,
    }


def test_lookup_fails_closed_when_guard_replicas_are_unavailable(monkeypatch) -> None:
    generation = resolve_target_generation("sharded_events")
    key = SourceReceiptKey(
        team_id=7, target_generation=generation, source_id="source-unavailable", copy_id="copy-unavailable"
    )
    event_uuid = uuid4()
    now = datetime.now(UTC)
    receipt_row = (7, generation, key.source_id, key.copy_id, event_uuid, None, now, 1)

    def fake_sync_execute(query, args=None, settings=None, **kwargs):
        if "clusterAllReplicas" in query:
            raise RuntimeError("replica unavailable")
        return [receipt_row]

    monkeypatch.setattr("posthog.clickhouse.client.sync_execute", fake_sync_execute)
    with pytest.raises(RuntimeError, match="replica unavailable"):
        lookup_source_receipts(target_generation=generation, target_table="sharded_events", keys=[key])


def test_erase_verifies_tombstone_visibility_before_deleting(monkeypatch) -> None:
    calls = []
    settings_calls = []
    verify_result = {"value": 0}

    def fake_sync_execute(query, args=None, settings=None, **kwargs):
        calls.append(query)
        settings_calls.append(settings)
        if "INSERT INTO" in query:
            return None
        if "SYSTEM SYNC REPLICA" in query:
            return None
        if "SELECT max(erased)" in query:
            return [(verify_result["value"],)]
        if "DELETE FROM" in query:
            return None
        raise AssertionError(f"unexpected query: {query}")

    monkeypatch.setattr("posthog.clickhouse.client.sync_execute", fake_sync_execute)
    with pytest.raises(RuntimeError, match="tombstone is not visible"):
        erase_source_receipts(
            team_id=7,
            target_table="sharded_events",
            target_generation="sharded_events-v1",
            source_id="source-erase-check",
            copy_id="copy-erase-check",
            event_uuid=uuid4(),
        )
    assert not any("DELETE FROM" in query for query in calls)
    assert any("SYSTEM SYNC REPLICA" in query for query in calls)

    calls.clear()
    verify_result["value"] = 1
    erase_source_receipts(
        team_id=7,
        target_table="sharded_events",
        target_generation="sharded_events-v1",
        source_id="source-erase-check",
        copy_id="copy-erase-check",
        event_uuid=uuid4(),
    )
    assert any("INSERT INTO" in query for query in calls)
    assert any("SYSTEM SYNC REPLICA" in query for query in calls)
    assert any("SELECT max(erased)" in query for query in calls)
    assert any("DELETE FROM" in query for query in calls)
    verify_settings = next(settings for query, settings in zip(calls, settings_calls) if "SELECT max(erased)" in query)
    assert verify_settings == {
        "skip_unavailable_shards": 0,
        "fallback_to_stale_replicas_for_distributed_queries": 0,
    }


class TestEventSourceReceipts(ClickhouseTestMixin, BaseTest):
    def _insert_legacy_event(
        self,
        *,
        event_uuid,
        source_id: str,
        copy_id: str,
        inserted_at: str,
    ) -> None:
        sync_execute(
            """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', %(source_id)s, %(copy_id)s, %(inserted_at)s, now())
            """,
            {
                "uuid": event_uuid,
                "team_id": self.team.pk,
                "source_id": source_id,
                "copy_id": copy_id,
                "inserted_at": inserted_at,
            },
        )

    def _lookup(
        self,
        source_id: str,
        copy_id: str,
        *,
        target_table: str = "sharded_events",
        target_generation: str | None = None,
    ):
        generation = target_generation or resolve_target_generation(target_table)
        key = SourceReceiptKey(
            team_id=self.team.pk,
            target_generation=generation,
            source_id=source_id,
            copy_id=copy_id,
        )
        return key, lookup_source_receipts(
            target_generation=generation,
            target_table=target_table,
            keys=[key],
        )[key]

    def test_captures_stored_clock_null_and_explicit_values(self) -> None:
        team_id = self.team.pk
        sync_execute(
            """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(default_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-default', 'copy-default', DEFAULT, now()),
                (%(null_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-null', 'copy-null', NULL, now()),
                (%(explicit_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-explicit', 'copy-explicit', '2026-01-02 03:04:05.123456', now()),
                (%(empty_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', '', '', now64(), now())
            """,
            {
                "team_id": team_id,
                "default_uuid": uuid4(),
                "null_uuid": uuid4(),
                "explicit_uuid": uuid4(),
                "empty_uuid": uuid4(),
            },
        )

        stored_default = sync_execute(
            """
            SELECT toString(inserted_at)
            FROM sharded_events
            WHERE team_id = %(team_id)s AND source_id = 'source-default'
            """,
            {"team_id": team_id},
        )[0][0]
        _, default_result = self._lookup("source-default", "copy-default")
        assert default_result.status is SourceReceiptLookupStatus.MATCHED
        assert default_result.record is not None
        assert default_result.receipt is not None
        assert default_result.receipt.inserted_at is not None
        assert default_result.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == stored_default
        assert default_result.receipt.source_inserted_at_version == 1
        stored_recorded_at = sync_execute(
            """
            SELECT toString(captured_at)
            FROM event_source_receipts
            WHERE target_table = 'sharded_events'
              AND target_generation = %(target_generation)s
              AND team_id = %(team_id)s
              AND source_id = 'source-default'
            """,
            {"team_id": team_id, "target_generation": default_result.key.target_generation},
        )[0][0]
        assert default_result.receipt.recorded_at.strftime("%Y-%m-%d %H:%M:%S.%f") == stored_recorded_at

        _, null_result = self._lookup("source-null", "copy-null")
        assert null_result.status is SourceReceiptLookupStatus.MATCHED
        assert null_result.receipt is not None
        assert null_result.receipt.inserted_at is None

        _, explicit_result = self._lookup("source-explicit", "copy-explicit")
        assert explicit_result.status is SourceReceiptLookupStatus.MATCHED
        assert explicit_result.receipt is not None
        assert explicit_result.receipt.inserted_at is not None
        assert explicit_result.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:05.123456"

        _, stale_generation_result = self._lookup(
            "source-explicit", "copy-explicit", target_generation="stale-generation"
        )
        assert stale_generation_result.status is SourceReceiptLookupStatus.MISSING

        assert (
            sync_execute(
                """
                SELECT count()
                FROM event_source_receipts
                WHERE target_table = 'sharded_events' AND team_id = %(team_id)s
                """,
                {"team_id": team_id},
            )[0][0]
            == 3
        )

    def test_captures_native_events_json_receipt(self) -> None:
        event_uuid = uuid4()
        sync_execute(
            """
            INSERT INTO sharded_events_json
                (uuid, event, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(uuid)s, 'receipt-test', now64(), %(team_id)s, 'distinct', 'source-json', 'copy-json', '2026-01-02 03:04:05.123456', now())
            """,
            {"uuid": event_uuid, "team_id": self.team.pk},
        )

        target_generation = resolve_target_generation("sharded_events_json")
        key = SourceReceiptKey(
            team_id=self.team.pk,
            target_generation=target_generation,
            source_id="source-json",
            copy_id="copy-json",
        )
        result = lookup_source_receipts(
            target_generation=target_generation,
            target_table="sharded_events_json",
            keys=[key],
        )[key]
        assert result.status is SourceReceiptLookupStatus.MATCHED
        assert result.event_uuid == event_uuid
        assert result.receipt is not None
        assert result.receipt.inserted_at is not None
        assert result.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:05.123456"

    def test_conflicting_retry_survives_merge_and_fails_closed(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-retry",
            copy_id="copy-retry",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-retry",
            copy_id="copy-retry",
            inserted_at="2026-01-02 03:04:06.654321",
        )

        key, result = self._lookup("source-retry", "copy-retry")
        assert result.status is SourceReceiptLookupStatus.CONFLICTING
        assert len(result.conflicting_records) == 2
        assert {
            record.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f")
            for record in result.conflicting_records
            if record.receipt.inserted_at is not None
        } == {"2026-01-02 03:04:05.123456", "2026-01-02 03:04:06.654321"}

        sync_execute("OPTIMIZE TABLE sharded_events FINAL")
        after_merge = lookup_source_receipts(
            target_generation=key.target_generation,
            target_table="sharded_events",
            keys=[key],
        )[key]
        assert after_merge.status is SourceReceiptLookupStatus.CONFLICTING
        assert len(after_merge.conflicting_records) == 2

        _, missing_result = self._lookup("source-missing", "copy-missing")
        assert missing_result.status is SourceReceiptLookupStatus.MISSING

    def test_delivers_matched_receipt_with_stored_clock(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-deliver",
            copy_id="copy-deliver",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        generation = resolve_target_generation("sharded_events")
        key = SourceReceiptKey(
            team_id=self.team.pk,
            target_generation=generation,
            source_id="source-deliver",
            copy_id="copy-deliver",
        )

        class Sink:
            def __init__(self) -> None:
                self.records = []

            def record_source_receipts(self, records) -> None:
                self.records.extend(records)

        sink = Sink()
        results = deliver_source_receipts(
            sink,
            target_generation=generation,
            target_table="sharded_events",
            keys=[key],
        )
        assert results[key].status is SourceReceiptLookupStatus.MATCHED
        assert len(sink.records) == 1
        record = sink.records[0]
        assert record.receipt.key == key
        assert record.event_uuid == event_uuid
        assert record.receipt.inserted_at is not None
        assert record.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:05.123456"
        assert record.receipt.recorded_at > datetime(2020, 1, 1, tzinfo=UTC)

    def test_erases_receipts_only_for_the_stored_generation(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-erase",
            copy_id="copy-erase",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        generation = resolve_target_generation("sharded_events")
        erase_source_receipts(
            team_id=self.team.pk,
            target_table="sharded_events",
            target_generation="stale-generation",
            source_id="source-erase",
            copy_id="copy-erase",
            event_uuid=event_uuid,
        )
        _, still_present = self._lookup("source-erase", "copy-erase")
        assert still_present.status is SourceReceiptLookupStatus.MATCHED

        erase_source_receipts(
            team_id=self.team.pk,
            target_table="sharded_events",
            target_generation=generation,
            source_id="source-erase",
            copy_id="copy-erase",
            event_uuid=event_uuid,
        )
        _, erased = self._lookup("source-erase", "copy-erase")
        assert erased.status is SourceReceiptLookupStatus.MISSING

    def test_erases_exact_copy_and_keeps_other_copy_evidence(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-copy-a",
            copy_id="copy-a",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-copy-b",
            copy_id="copy-b",
            inserted_at="2026-01-02 03:04:06.654321",
        )
        generation = resolve_target_generation("sharded_events")
        erase_source_receipts(
            team_id=self.team.pk,
            target_table="sharded_events",
            target_generation=generation,
            source_id="source-copy-a",
            copy_id="copy-a",
            event_uuid=event_uuid,
        )
        _, erased = self._lookup("source-copy-a", "copy-a")
        assert erased.status is SourceReceiptLookupStatus.MISSING
        _, survivor = self._lookup("source-copy-b", "copy-b")
        assert survivor.status is SourceReceiptLookupStatus.MATCHED
        assert survivor.event_uuid == event_uuid
        assert survivor.receipt is not None
        assert survivor.receipt.inserted_at is not None
        assert survivor.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:06.654321"

        purge_source_receipts_for_team(team_id=self.team.pk)
        _, purged = self._lookup("source-copy-b", "copy-b")
        assert purged.status is SourceReceiptLookupStatus.MISSING

    def test_lookup_expires_receipts_and_retry_keeps_original_retention(self) -> None:
        generation = resolve_target_generation("sharded_events")
        event_uuid = uuid4()
        params = {
            "team_id": self.team.pk,
            "generation": generation,
            "event_uuid": event_uuid,
        }
        sync_execute(
            """
            INSERT INTO sharded_event_source_receipts
                (team_id, target_table, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version, captured_at)
            VALUES
                (%(team_id)s, 'sharded_events', %(generation)s, 'source-expired', 'copy-expired', %(event_uuid)s,
                 '2026-01-02 03:04:05.123456', 1, toDateTime64('2020-01-01 00:00:00', 6, 'UTC'))
            """,
            params,
        )
        _, expired = self._lookup("source-expired", "copy-expired")
        assert expired.status is SourceReceiptLookupStatus.MISSING

        sync_execute(
            """
            INSERT INTO sharded_event_source_receipts
                (team_id, target_table, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version, captured_at)
            VALUES
                (%(team_id)s, 'sharded_events', %(generation)s, 'source-expired', 'copy-expired', %(event_uuid)s,
                 '2026-01-02 03:04:05.123456', 1, now64())
            """,
            params,
        )
        _, retried = self._lookup("source-expired", "copy-expired")
        assert retried.status is SourceReceiptLookupStatus.MISSING

        sync_execute(
            """
            INSERT INTO sharded_event_source_receipts
                (team_id, target_table, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version, captured_at)
            VALUES
                (%(team_id)s, 'sharded_events', %(generation)s, 'source-expired', 'copy-expired', %(event_uuid)s,
                 '2026-01-02 03:04:06.654321', 1, now64())
            """,
            params,
        )
        _, conflicting_retry = self._lookup("source-expired", "copy-expired")
        assert conflicting_retry.status is SourceReceiptLookupStatus.MISSING

    def test_retry_after_ttl_deletion_keeps_original_deadline(self) -> None:
        generation = resolve_target_generation("sharded_events")
        old_uuid, retry_uuid = uuid4(), uuid4()
        params = {
            "team_id": self.team.pk,
            "generation": generation,
            "old_uuid": old_uuid,
        }
        sync_execute(
            """
            INSERT INTO sharded_event_source_receipts
                (team_id, target_table, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version, captured_at)
            VALUES
                (%(team_id)s, 'sharded_events', %(generation)s, 'source-ttl-retry', 'copy-ttl-retry', %(old_uuid)s,
                 '2026-01-02 03:04:05.123456', 1, toDateTime64('2020-01-01 00:00:00', 6, 'UTC'))
            """,
            params,
        )
        try:
            sync_execute("ALTER TABLE sharded_event_source_receipts MODIFY TTL captured_at + INTERVAL 7 DAY DELETE")
            sync_execute("OPTIMIZE TABLE sharded_event_source_receipts FINAL")
            assert (
                sync_execute(
                    """
                    SELECT count() FROM event_source_receipts
                    WHERE team_id = %(team_id)s AND source_id = 'source-ttl-retry' AND copy_id = 'copy-ttl-retry'
                    """,
                    params,
                )[0][0]
                == 0
            )
            self._insert_legacy_event(
                event_uuid=retry_uuid,
                source_id="source-ttl-retry",
                copy_id="copy-ttl-retry",
                inserted_at="2026-01-02 03:04:06.654321",
            )
            _, retried = self._lookup("source-ttl-retry", "copy-ttl-retry")
            assert retried.status is SourceReceiptLookupStatus.MISSING
            guard_captured_at = sync_execute(
                """
                SELECT toString(min(captured_at))
                FROM event_source_receipt_guards
                WHERE team_id = %(team_id)s
                  AND key_hash = hex(sipHash128('source-ttl-retry', 'copy-ttl-retry'))
                """,
                params,
            )[0][0]
            assert guard_captured_at == "2020-01-01 00:00:00.000000"
        finally:
            sync_execute("ALTER TABLE sharded_event_source_receipts REMOVE TTL")

    def test_erased_link_does_not_return_on_retry(self) -> None:
        old_uuid, retry_uuid = uuid4(), uuid4()
        self._insert_legacy_event(
            event_uuid=old_uuid,
            source_id="source-erased-retry",
            copy_id="copy-erased-retry",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        generation = resolve_target_generation("sharded_events")
        erase_source_receipts(
            team_id=self.team.pk,
            target_table="sharded_events",
            target_generation=generation,
            source_id="source-erased-retry",
            copy_id="copy-erased-retry",
            event_uuid=old_uuid,
        )
        _, erased = self._lookup("source-erased-retry", "copy-erased-retry")
        assert erased.status is SourceReceiptLookupStatus.MISSING
        self._insert_legacy_event(
            event_uuid=retry_uuid,
            source_id="source-erased-retry",
            copy_id="copy-erased-retry",
            inserted_at="2026-01-02 03:04:06.654321",
        )
        _, after_retry = self._lookup("source-erased-retry", "copy-erased-retry")
        assert after_retry.status is SourceReceiptLookupStatus.MISSING
