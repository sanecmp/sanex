"""Persistent per-account runtime preparation across service restarts and configs."""

from dataclasses import dataclass

from sanelib.protocol import Account, Actor, Config

from ..accounting.runtime import AccountRuntime
from ..model.state import RuntimeState
from ..storage.activity import ActivityStore


@dataclass(frozen=True, slots=True)
class RuntimeRepository:
    """Load, reconcile and durably save account runtime state."""

    store: ActivityStore
    boot_ident: str

    def load(self, account: Account, config: Config) -> RuntimeState:
        """Continue known runs after a service gap, never across OS boots."""
        return self.store.save_checkpoint(account.uid, self.prepare(account, config))

    def prepare(
        self, account: Account, config: Config, current: RuntimeState | None = None,
    ) -> RuntimeState:
        """Project the configuration onto detached state without changing the running service."""

        state = current.model_copy(deep=True) if current is not None else self._restore(account.uid, config.ident)

        if state.config_ident != config.ident:
            self._apply_account_config(state, account, config)

        if not account.collect:
            AccountRuntime(account.uid, state).suspend_collection()

        return state

    def _restore(self, uid: int, config_ident: int) -> RuntimeState:
        state = self.store.load_account(uid)

        if state is None:
            state = RuntimeState(
                config_ident=config_ident, boot_ident=self.boot_ident,
                wnd_seq=0, break_till=None, sess_runs=[], prc_runs=[], wnds=[], occurrences=[],
            )

        elif state.boot_ident != self.boot_ident:
            runtime = AccountRuntime(uid, state)

            for run in state.sess_runs:
                runtime.finish_login(run)

            for run in state.prc_runs:

                if not run.reported:
                    continue

                state.pending.append(run.finish(run.observed_at, Actor.UNKNOWN))

            self._reset_active_state(state)

        else:

            for run in (*state.sess_runs, *state.prc_runs):
                run.interrupt()

        return state

    def _reset_active_state(self, state: RuntimeState) -> None:
        state.boot_ident = self.boot_ident
        state.observed_at = None
        state.sess_runs = []
        state.prc_runs = []
        state.wnds = []

        for occurrence in state.occurrences:

            for usage in occurrence.sessions:
                usage.ident = None
                usage.active = False
                usage.terminate_requested = None

            for usage in occurrence.apps:
                usage.deactivate()

    @staticmethod
    def _apply_account_config(
        state: RuntimeState,
        account: Account,
        config: Config,
    ) -> None:
        state.config_ident = config.ident
        schedule = config.get_schedule(account)
        intervals = {entry.ident: entry for entry in schedule.intervals} if schedule else {}

        for occurrence in state.occurrences:
            rule = intervals.get(occurrence.range_ident)
            active_apps = {app.application for app in rule.apps} if rule is not None else set()

            if rule is not None:

                for usage in occurrence.sessions:

                    if usage.active:
                        usage.max_duration = rule.max_duration
                        usage.break_duration = rule.break_duration

            for usage in occurrence.apps:

                if usage.ident not in active_apps:
                    usage.deactivate()
