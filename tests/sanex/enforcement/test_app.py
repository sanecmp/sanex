"""Tests for best-effort enforcement of application-window decisions."""

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sanelib.protocol import EnforcementFailureReason

from sanex.accounting.app_policy import AppPolicyDecision, BlockedWindow
from sanex.accounting.process import ResolvedWindow
from sanex.accounting.runtime import AccountRuntime
from sanex.enforcement.app import AppEnforcer
from sanex.exceptions import AtspiError, WindowAgentError
from sanex.model.process import ProcessIdentity
from sanex.model.state import RuntimeState, decode_runtime_state
from sanex.model.window import AtspiWindow, WindowRole


class FakeCloser:
    """Return or raise configured outcomes for concrete windows."""

    def __init__(self, outcomes: list[bool | Exception]) -> None:
        self.outcomes = outcomes
        self.calls: list[AtspiWindow] = []

    async def close_window(
        self, uid: int, sess_ident: str, window: AtspiWindow
    ) -> bool:
        self.calls.append(window)
        outcome = self.outcomes.pop(0)

        if isinstance(outcome, Exception):
            raise outcome

        return outcome

def blocked_window(
    state: RuntimeState,
    application_idents: tuple[int, ...] = (701,),
) -> BlockedWindow:
    """Build a blocked resolved window from the shared runtime fixture."""
    window = state.wnds[0]
    observed = AtspiWindow(
        bus=window.bus,
        path=window.path,
        pid=window.pid,
        title="Synthetic browser",
        role=WindowRole.FRAME,
    )
    process = ProcessIdentity(
        pid=window.pid,
        parent_pid=1,
        uid=1001,
        started=window.prc_started,
        prc_name="synthetic-browser",
        exe="/usr/bin/synthetic-browser",
    )
    return BlockedWindow(
        window=ResolvedWindow(state=window, observed=observed, process=process),
        application_idents=application_idents,
    )

@pytest.mark.asyncio
async def test_accepted_close_is_sent_once_and_times_out_on_next_snapshot(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    blocked = blocked_window(state, (701, 702))
    decision = AppPolicyDecision(blocked=(blocked,))
    closer = FakeCloser([True])
    enforcer = AppEnforcer(AccountRuntime(1001, state), closer, Mock())

    first = await enforcer.enforce(decision, 1_790_845_000)
    second = await enforcer.enforce(decision, 1_790_845_005)
    repeated = await enforcer.enforce(decision, 1_790_845_010)

    assert first == ()
    assert len(closer.calls) == 1
    assert len({failure.ident for failure in second}) == 2
    assert state.pending == list(second)
    assert [failure.application_ident for failure in second] == [701, 702]
    assert all(
        failure.reason is EnforcementFailureReason.CLOSE_TIMEOUT
        for failure in second
    )
    assert repeated == ()

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (False, EnforcementFailureReason.CLOSE_UNSUPPORTED),
        (WindowAgentError("close", OSError("disconnected")), EnforcementFailureReason.CLOSE_FAILED),
        (
            AtspiError("close window", RuntimeError("rejected")),
            EnforcementFailureReason.CLOSE_FAILED,
        ),
    ],
)
async def test_immediate_close_failure_is_reported_once(
    runtime_payload: dict[str, Any],
    outcome: bool | Exception,
    reason: EnforcementFailureReason,
) -> None:
    state = decode_runtime_state(runtime_payload)
    decision = AppPolicyDecision(blocked=(blocked_window(state),))
    closer = FakeCloser([outcome])
    enforcer = AppEnforcer(AccountRuntime(1001, state), closer, Mock())

    failures = await enforcer.enforce(decision, 1_790_845_000)
    repeated = await enforcer.enforce(decision, 1_790_845_005)

    assert len(closer.calls) == 1
    assert len(failures) == 1
    assert failures[0].reason is reason
    assert failures[0].wnd_ident == state.wnds[0].ident
    assert failures[0].application_ident == 701
    assert repeated == ()

@pytest.mark.asyncio
async def test_close_programming_errors_are_not_reported_as_window_failures(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    decision = AppPolicyDecision(blocked=(blocked_window(state),))
    enforcer = AppEnforcer(AccountRuntime(1001, state), FakeCloser([TypeError("wrong argument")]), Mock())

    with pytest.raises(TypeError, match="wrong argument"):
        await enforcer.enforce(decision, 1_790_845_000)

    assert not state.pending

@pytest.mark.asyncio
async def test_disappearance_clears_attempt_and_allows_a_later_retry(
    runtime_payload: dict[str, Any],
) -> None:
    state = decode_runtime_state(runtime_payload)
    decision = AppPolicyDecision(blocked=(blocked_window(state),))
    closer = FakeCloser([True, True])
    enforcer = AppEnforcer(AccountRuntime(1001, state), closer, Mock())

    await enforcer.enforce(decision, 1_790_845_000)
    await enforcer.enforce(AppPolicyDecision(), 1_790_845_005)
    failures = await enforcer.enforce(decision, 1_790_845_010)

    assert len(closer.calls) == 2
    assert failures == ()

@pytest.mark.asyncio
async def test_failed_intent_write_never_closes_a_window(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    decision = AppPolicyDecision(blocked=(blocked_window(state),))
    closer = FakeCloser([True])
    saver = Mock()
    saver.save.side_effect = OSError("no space")
    enforcer = AppEnforcer(AccountRuntime(1001, state), closer, saver)

    with pytest.raises(OSError, match="no space"):
        await enforcer.enforce(decision, 1_790_845_000)

    assert not closer.calls
    assert state.wnds[0].close_attempt is None
    saver.save.side_effect = None
    await enforcer.enforce(decision, 1_790_845_005)
    assert len(closer.calls) == 1

@pytest.mark.asyncio
async def test_restart_rechecks_persisted_request_without_repeating_it(runtime_payload: dict[str, Any]) -> None:
    state = decode_runtime_state(runtime_payload)
    decision = AppPolicyDecision(blocked=(blocked_window(state),))
    closer = FakeCloser([True])
    saver = Mock()
    saved = []
    saver.save.side_effect = lambda uid, snapshot: saved.append(snapshot.model_dump(mode="json"))
    enforcer = AppEnforcer(AccountRuntime(1001, state), closer, saver)
    assert await enforcer.enforce(decision, 1_790_845_000) == ()

    restored = decode_runtime_state(saved[0])
    resumed = AppEnforcer(AccountRuntime(1001, restored), closer, saver)
    assert await resumed.enforce(AppPolicyDecision(), 1_790_845_001, (restored.wnds[0].ident,)) == ()
    decision = AppPolicyDecision(blocked=(blocked_window(restored),))
    failures = await resumed.enforce(decision, 1_790_845_005)

    assert failures[0].reason is EnforcementFailureReason.CLOSE_TIMEOUT
    assert len(closer.calls) == 1
    assert restored.pending == list(failures)

@pytest.mark.asyncio
async def test_windowless_limit_warns_once_and_only_closes_the_returning_target(
    runtime_payload: dict[str, Any], caplog: pytest.LogCaptureFixture,
) -> None:
    state = decode_runtime_state(runtime_payload)
    target = blocked_window(state)
    unrelated = state.wnds[0].model_copy(update={"ident": 43, "pid": 7000, "path": "/other"})
    state.wnds.append(unrelated)
    state.wnd_seq = 43
    closer = AsyncMock()
    closer.close_window.return_value = True
    enforcer = AppEnforcer(AccountRuntime(1001, state), closer, Mock())
    unreachable = AppPolicyDecision(windowless_over_limit=(701,))

    issue, = await enforcer.enforce(unreachable, 1_790_845_000, (42,))
    assert issue.reason is EnforcementFailureReason.WINDOW_UNAVAILABLE
    assert issue.wnd_ident is None
    assert issue.application_ident == 701
    assert state.pending == [issue]
    assert await enforcer.enforce(unreachable, 1_790_845_005, (42,)) == ()
    closer.close_window.assert_not_awaited()
    assert len(caplog.messages) == 1
    assert "701" in caplog.messages[0]
    assert "without a reachable window" in caplog.messages[0]

    assert await enforcer.enforce(AppPolicyDecision(blocked=(target,)), 1_790_845_010) == ()
    closer.close_window.assert_awaited_once_with(1001, target.window.state.sess_ident, target.window.observed)
    assert unrelated.close_attempt is None
