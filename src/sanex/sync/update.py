"""Submit exact-version updates to UMA and follow them across restarts."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from sanelib.protocol import Command, CommandResult, CommandStatus, UpdateCommandPayload
from upmyapp_client import Client, UmaConnectionError, UmaError, UmaRequestError

from .commands import CommandStore, UpdateRequest


@dataclass(frozen=True, slots=True)
class UpdateHandler:
    """Track one local UMA operation without stopping the service ourselves."""

    store: CommandStore
    installed_version: Callable[[], str]
    client: Client = field(default_factory=Client)

    async def run(self, command: Command) -> CommandResult | None:
        """Return a terminal result or leave the command pending for the next sync."""
        ident = command.ident

        if command.type != "update":
            return self._failed(ident, "invalid update command")

        try:
            payload = UpdateCommandPayload.model_validate(command.payload)

        except ValueError:
            return self._failed(ident, "invalid update command")

        if update := self.store.update:

            if update.command_ident != ident:
                return self._failed(ident, "another update is in progress")

            return await self._check(update, payload)

        if payload.matches_version(self.installed_version()):
            return CommandResult(ident=ident, status=CommandStatus.DONE, error=None)

        if not self.client.is_available:
            return self._failed(ident, "UMA socket unavailable")

        self.store.save_update(UpdateRequest(command_ident=ident))
        submission = asyncio.create_task(self._submit(ident, payload.version))
        try:
            return await asyncio.shield(submission)

        except asyncio.CancelledError:
            # systemd may stop us as soon as UMA accepts the operation.
            await submission
            raise

    async def _submit(self, ident: int, version: str) -> CommandResult | None:
        try:
            request_id = await asyncio.to_thread(self.client.request_update, version=version)

        except UmaRequestError as error:
            return self._failed(ident, f"UMA update rejected: {error.error}")

        except UmaError:
            return self._failed(ident, "UMA update outcome unknown")

        self.store.save_update(UpdateRequest(command_ident=ident, request_id=request_id))
        return None

    async def _check(self, update: UpdateRequest, payload: UpdateCommandPayload) -> CommandResult | None:
        ident = update.command_ident

        if update.request_id is None:
            return self._failed(ident, "UMA update outcome unknown")

        try:
            state = await asyncio.to_thread(self.client.get_request_state, update.request_id)

            if state is None:
                return self._failed(ident, "UMA update no longer in history")

            if state.is_running:
                return None

            if state.is_cancelled:
                return self._failed(ident, "UMA update cancelled")

            if state.is_failed:
                return self._failed(ident, f"UMA update failed: {state.error}")

            if not state.is_successful:
                return self._failed(ident, "unknown UMA update status")

        except UmaConnectionError:
            # A read-only status check can be retried on the next synchronization.
            return None

        except (UmaError, KeyError, TypeError, AttributeError):
            return self._failed(ident, "unable to verify UMA update")

        if not payload.matches_version(self.installed_version()):
            return self._failed(ident, "UMA did not install the requested version")

        return CommandResult(ident=ident, status=CommandStatus.DONE, error=None)

    @staticmethod
    def _failed(ident: int, message: str) -> CommandResult:
        return CommandResult(ident=ident, status=CommandStatus.FAILED, error=message[:1_024])
