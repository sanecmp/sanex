"""Tests for runtime reconciliation across configuration snapshots and OS boots."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from sanelib.protocol import Actor, ApplicationIdentity, ApplicationSnapshot, SessionSnapshot, decode_config

from sanex.accounting.app import AppQuota
from sanex.accounting.runtime import AccountRuntime
from sanex.accounting.session import SessionLimit, SessionQuota
from sanex.exceptions import ActivityStorageError
from sanex.model.state import decode_runtime_state
from sanex.service.runtime import RuntimeRepository
from sanex.storage.activity import ActivityStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ActivityStore]:
    """Close the accounting database even after a failed assertion."""

    with closing(ActivityStore.open(tmp_path)) as store:
        yield store

def test_config_change_preserves_stable_budgets_and_updates_active_limits(
    store: ActivityStore,
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload["ident"] += 1
    rule = config_payload["schedules"][0]["intervals"][0]
    rule["max_duration"] = 900
    rule["break_duration"] = 300
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    store.save(1001, state)
    runtimes = RuntimeRepository(store, state.boot_ident)

    migrated = runtimes.load(config.accounts[0], config)

    assert migrated.config_ident == config.ident
    assert migrated.occurrences[0].sessions[0].spent == 812
    assert migrated.occurrences[0].sessions[0].max_duration == 900
    assert migrated.occurrences[0].sessions[0].break_duration == 300
    assert migrated.occurrences[0].apps[0].spent == 918
    assert migrated.occurrences[0].apps[0].launches == 2
    assert migrated.occurrences[0].apps[0].active
    assert migrated.occurrences[0].apps[0].active_wnds == [42]

def test_shared_schedule_keeps_independent_uid_budgets_after_catalogue_change(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config_payload["accounts"].append(dict(config_payload["accounts"][0], uid=1002))
    config_payload["ident"] += 1
    config_payload["applications"][0].update(name="Renamed", detections=[{"app_id": "desktop:browser"}])
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    store.save(1001, state)
    repository = RuntimeRepository(store, state.boot_ident)
    first, second = config.accounts

    resumed = repository.load(first, config)
    added = repository.load(second, config)

    assert not added.occurrences
    usage, = resumed.occurrences[0].apps
    assert (usage.ident, usage.spent, usage.launches) == (701, 918, 2)

@pytest.mark.parametrize(
    ("boot_changed", "expected_launches"), [pytest.param(False, 2, id="restart"), pytest.param(True, 3, id="reboot")],
)
def test_reloading_a_windowless_application_with_a_tighter_quota(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
    boot_changed: bool, expected_launches: int,
) -> None:
    state = decode_runtime_state(runtime_payload)
    state.wnds.clear()
    state.prc_runs[0].wnds.clear()
    state.occurrences[0].apps[0].active_wnds.clear()
    store.save(1001, state)
    repository = RuntimeRepository(store, "another-boot" if boot_changed else state.boot_ident)
    config_payload["ident"] += 1
    config_payload["applications"][0]["name"] = "Renamed"
    config_payload["schedules"][0]["intervals"][0]["apps"][0].update(max_launches=2, max_time=920)
    config = decode_config(config_payload)
    account, = config.accounts
    assert config.get_schedule(account) is not None

    restored = repository.load(account, config)
    quota = AppQuota(restored.occurrences[0], config.get_schedule(account).intervals[0].apps[0])
    resumed = quota.reconcile((), process_active=True)
    assert resumed.exhausted is boot_changed
    assert resumed.usage is not None
    assert resumed.usage.launches == expected_launches
    assert resumed.usage.spent == 918

    assert quota.spend(2).exhausted
    assert quota.reconcile((43,)).time_blocked == (43,)

def test_new_app_ident_starts_without_inheriting_removed_budget(
    store: ActivityStore,
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload["ident"] += 1
    config_payload["applications"][0]["ident"] += 1
    config_payload["schedules"][0]["intervals"][0]["apps"][0]["application"] += 1
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    runtimes = RuntimeRepository(store, state.boot_ident)
    store.save(1001, state)

    migrated = runtimes.load(config.accounts[0], config)

    assert migrated.occurrences[0].sessions[0].spent == 812
    old_usage = migrated.occurrences[0].apps[0]
    assert old_usage.ident == 701
    assert old_usage.spent == 918
    assert not old_usage.active
    assert old_usage.active_wnds == []
    assert all(usage.ident != 702 for usage in migrated.occurrences[0].apps)

def test_removing_limits_keeps_dormant_budget_history(
    store: ActivityStore,
    config_payload: dict[str, Any],
    runtime_payload: dict[str, Any],
) -> None:
    config_payload["ident"] += 1
    config_payload.update(accounts=[{"uid": 1001, "mode": "observe"}], schedules=[], applications=[])
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    runtimes = RuntimeRepository(store, state.boot_ident)
    store.save(1001, state)

    migrated = runtimes.load(config.accounts[0], config)

    assert migrated.occurrences[0].sessions[0].spent == 812
    assert migrated.occurrences[0].apps[0].spent == 918
    assert not migrated.occurrences[0].apps[0].active
    assert migrated.occurrences[0].apps[0].active_wnds == []

def test_new_boot_finishes_all_runs_at_each_last_observation(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.observed_at = 1_790_850_000

    for run in (*state.sess_runs, *state.prc_runs):
        run.advance(state.observed_at + run.duration, 17)

    store.save(1001, state)
    restored = RuntimeRepository(store, "next-boot").load(config.accounts[0], config)
    endings = {record.ident: record for record in store.iter_pending(1001)}

    assert len(endings) == 2

    for run in (*state.sess_runs, *state.prc_runs):
        record = endings[run.run_ident]
        assert record == run.finish(run.observed_at, Actor.UNKNOWN)
        assert len(record.segments) == 2

    assert restored.boot_ident == "next-boot"
    assert restored.observed_at is None
    assert restored.sess_runs == restored.prc_runs == restored.wnds == []
    assert not restored.occurrences[0].sessions[0].active
    assert not restored.occurrences[0].apps[0].active
    assert restored.occurrences[0].sessions[0].spent == 812
    assert store.load_account(1001) == restored

def test_same_boot_preserves_runs_and_breaks_continuity(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    config = decode_config(config_payload)
    store.save(1001, state)

    for run in (*state.sess_runs, *state.prc_runs):
        assert store.acknowledge(1001, run.run_ident, run.revision)
        run.interrupt()

    restored = RuntimeRepository(store, state.boot_ident).load(config.accounts[0], config)

    assert restored == state
    assert not tuple(store.iter_pending(1001))

    for run in (*restored.sess_runs, *restored.prc_runs):
        run.advance(run.observed_at + 1, 1)
        assert len(run.segments) == 2

def test_new_boot_retries_both_endings_after_failed_checkpoint(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    application = ApplicationIdentity(ident="steam:game:440", name="Team Fortress 2")
    state.prc_runs[0].application = application
    state.prc_runs[0].name_changed = True
    store.save(1001, state)
    repository = RuntimeRepository(store, "next-boot")
    connection = store.database.connection
    connection.execute("""
        CREATE TEMP TRIGGER fail_second BEFORE UPDATE ON activity
        WHEN NEW.finished=1 AND EXISTS (SELECT 1 FROM activity WHERE finished=1)
        BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
    """)

    with pytest.raises(ActivityStorageError, match="Accounting database error"):
        repository.load(config.accounts[0], config)

    assert store.load_account(1001) == state
    connection.execute("DROP TRIGGER fail_second")
    restored = repository.load(config.accounts[0], config)
    assert restored.sess_runs == restored.prc_runs == []
    assert repository.load(config.accounts[0], config) == restored
    records = {record.ident: record for record in store.iter_pending(1001)}
    assert len(records) == 2
    process = records[state.prc_runs[0].run_ident]
    assert isinstance(process, ApplicationSnapshot)
    assert process.application == application
    assert process.finished == state.prc_runs[0].observed_at
    assert process.segments == tuple(state.prc_runs[0].segments)

def test_new_boot_discards_unreported_process(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    state.prc_runs[0].reported = False
    store.save(1001, state)
    restored = RuntimeRepository(store, "next-boot").load(config.accounts[0], config)

    assert restored.sess_runs == restored.prc_runs == []
    assert store.get_record(1001, state.prc_runs[0].run_ident) is None
    ending, = store.iter_pending(1001)
    assert isinstance(ending, SessionSnapshot)
    assert ending.finished == state.sess_runs[0].observed_at

@pytest.mark.parametrize("reboot", [False, True])
def test_service_gap_finishes_missing_session_at_last_confirmed_observation(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any], reboot: bool,
) -> None:
    config = decode_config(config_payload)
    state = decode_runtime_state(runtime_payload)
    usage = state.occurrences[0].sessions[0]
    usage.max_duration = 120
    usage.spent = 105
    usage.break_duration = 60
    observed = state.sess_runs[0].observed_at
    store.save(1001, state)

    repository = RuntimeRepository(store, "another-boot" if reboot else state.boot_ident)
    restored = repository.load(config.accounts[0], config)
    runtime = AccountRuntime(1001, restored)
    runtime.reconcile_sessions((), observed + 100, 0, existing=True)

    assert restored.break_till == observed + 60
    assert runtime.break_remaining(observed + 5) == 55
    assert runtime.break_remaining(observed + 100) == 0
    assert restored.occurrences[0].sessions[0].spent == 105

def test_logind_ident_reuse_after_reboot_cannot_resume_previous_quota(
    store: ActivityStore, config_payload: dict[str, Any], runtime_payload: dict[str, Any],
) -> None:
    config_payload["schedules"][0]["intervals"][0]["max_sessions"] = 1
    config = decode_config(config_payload)
    account = config.accounts[0]
    assert config.get_schedule(account) is not None
    state = decode_runtime_state(runtime_payload)
    store.save(1001, state)
    restored = RuntimeRepository(store, "another-boot").load(account, config)

    quota = SessionQuota(restored.occurrences[0], config.get_schedule(account).intervals[0])
    result = quota.start("3", state.sess_runs[0].observed_at + 5)

    assert result.limit == SessionLimit.MAX_SESSIONS
    assert result.usage is None
    assert restored.occurrences[0].sessions[0].spent == 812
