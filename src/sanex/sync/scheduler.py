"""Scheduling of non-overlapping synchronization attempts."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from sanelib.protocol import Config

from ..exceptions import SaneaException

logger = logging.getLogger(__name__)

class FullExchange(Protocol):
    """Prepare and run one complete discovery-led synchronization cycle."""

    async def run(self) -> bool: ...

    async def flush_activity(self) -> None: ...

async def _wait_for_stop(stop_requested: asyncio.Event, delay: float) -> bool:
    try:
        await asyncio.wait_for(stop_requested.wait(), delay)

    except TimeoutError:
        return False

    return True

@dataclass(slots=True)
class SyncScheduler:
    """Serially schedule complete synchronization attempts."""

    config: Callable[[], Config]
    exchange: FullExchange
    waiter: Callable[[asyncio.Event, float], Awaitable[bool]] = _wait_for_stop
    delay_limit: float | None = None
    _requested: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)

    def request_sync(self) -> None:
        """Wake the single worker, coalescing requests made during an exchange."""
        self._requested.set()

    async def flush_activity(self) -> None:
        """Send only activity after the worker has stopped."""
        await self.exchange.flush_activity()

    async def _wait(self, stop_requested: asyncio.Event, delay: float) -> bool:
        timer = asyncio.create_task(self.waiter(stop_requested, delay))
        wake = asyncio.create_task(self._requested.wait())
        try:
            done, _ = await asyncio.wait((timer, wake), return_when=asyncio.FIRST_COMPLETED)
            return timer in done and timer.result()

        finally:
            timer.cancel()
            wake.cancel()
            await asyncio.gather(timer, wake, return_exceptions=True)

    async def run_once(self) -> bool:
        """Run one complete exchange attempt without overlap."""
        return await self.exchange.run()

    async def run(self, stop_requested: asyncio.Event) -> None:
        """Attempt immediately, then wait according to the latest config."""
        previous_outcome: str | None = None

        while not stop_requested.is_set():
            self._requested.clear()
            outcome = "online"
            try:
                successful = await self.run_once()

            except SaneaException as error:
                outcome = type(error).__name__

                if outcome != previous_outcome:
                    logger.error("Synchronization attempt failed (%s)", outcome)

                successful = False

            else:

                if not successful:
                    outcome = "undiscovered"

                    if outcome != previous_outcome:
                        logger.info("Sanea was not discovered; using saved configuration")

            if successful:

                if previous_outcome not in (None, "online"):
                    logger.info("Sanea connection restored")

                logger.info("Synchronization completed")

            previous_outcome = outcome
            current_config = self.config()
            delay = (
                current_config.sync_interval
                if successful
                else current_config.discovery_interval
            )
            delay_limit = self.delay_limit

            if delay_limit is not None:
                delay = min(delay, delay_limit)

            if await self._wait(stop_requested, delay):
                break
