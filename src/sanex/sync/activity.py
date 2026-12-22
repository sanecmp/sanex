"""Upload bounded snapshots without holding the accounting lock over HTTP."""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from sanelib.protocol import (
    MAX_ACTIVITY_PACKET_SIZE,
    MAX_ACTIVITY_RECORDS,
    MAX_ACTIVITY_SNAPSHOT_SIZE,
    ActivityBatch,
    ActivityLookup,
    ActivityLookupResult,
    ActivityReceipt,
    ActivityRecord,
    ApplicationSnapshot,
    RunSnapshot,
    SessionSnapshot,
    can_extend_history,
)

from ..exceptions import SyncHttpStatusError

if TYPE_CHECKING:
    from ..model.state import RuntimeState
    from ..storage.activity import ActivityStore

_ENVELOPE_SIZE = len(b"{\"kind\":\"batch\",\"records\":[]}")

class ActivityClient(Protocol):
    """Authenticated, validated activity transport."""

    async def upload_activity(self, base_url: str, uid: int, batch: ActivityBatch) -> ActivityReceipt: ...

    async def lookup_activity(self, base_url: str, uid: int, lookup: ActivityLookup) -> ActivityLookupResult: ...

def _merge_restored(
    local: RunSnapshot, remote: RunSnapshot, boundary: int, copied_revision: int,
) -> RunSnapshot | None:

    if type(local) is not type(remote) or local.started != remote.started:
        return None

    if isinstance(local, SessionSnapshot) and local.sess_ident != remote.sess_ident:
        return None

    if isinstance(local, ApplicationSnapshot) and (
        local.prc_name != remote.prc_name or local.exe != remote.exe or local.session_ident != remote.session_ident
        or local.observed_via != remote.observed_via
        or (local.application and remote.application and local.application.ident != remote.application.ident)
    ):
        return None

    # Only observations since the restore are new. A wall clock adjustment can
    # make their timestamps overlap, so do not sort or union them with the copy.
    copied = local.segments[:boundary]
    fresh = local.segments[boundary:]

    if remote.revision < copied_revision:

        if remote.finished is not None or not can_extend_history(remote.segments, copied):
            return None

        return local

    if not can_extend_history(copied, remote.segments, finished=remote.revision == copied_revision):
        return None

    if remote.finished is not None:

        if not fresh and local.finished is not None:
            return remote

        return local.model_copy(update={
            "ident": uuid4(), "revision": 1, "segments": fresh,
            "started": fresh[0][0] if fresh else local.observed_at,
        })

    updates = {
        "revision": max(local.revision, remote.revision) + 1,
        "segments": (*remote.segments, *fresh),
    }

    if not fresh and remote.revision > copied_revision:
        # A reboot can close the copied run without another observation.
        updates["observed_at"] = remote.observed_at

        if local.finished is not None:
            updates["finished"] = remote.observed_at

    if isinstance(local, ApplicationSnapshot) and (local.application is None or (not fresh and remote.application)):
        updates["application"] = remote.application

    return local.model_copy(update=updates)

@dataclass(frozen=True, slots=True)
class ActivitySender:
    """Send only committed data, and acknowledge only the revisions the server saw."""

    store: "ActivityStore"
    state_lock: asyncio.Lock
    state_for: Callable[[int], "RuntimeState | None"]
    enabled: Callable[[int], bool]

    async def send_pending(self, client: ActivityClient, base_url: str, uid: int) -> None:
        """Read a bounded batch at a time; no database cursor spans a network request."""

        async with self.state_lock:

            if not self.enabled(uid):
                return

            restored = self.store.restored_runs(uid)

        for record in restored:
            await self.reconcile_restored(client, base_url, uid, record)

        await self.store.seal_recovery()
        batches = self._iter_batches(uid)

        while True:

            async with self.state_lock:

                if not self.enabled(uid):
                    return

                batch = next(batches, None)

            if batch is None:
                return

            receipt = await client.upload_activity(base_url, uid, batch)
            accepted = []
            stale = set()

            async with self.state_lock:

                runs = {
                    item.ident for item in batch.records if isinstance(item, SessionSnapshot | ApplicationSnapshot)
                }

                for result in receipt.results:

                    if result.status in ("stored", "duplicate"):
                        accepted.append((result.ident, result.revision))

                    elif result.status == "stale" and result.ident in runs:
                        stale.add(result.ident)

                    else:
                        self.store.quarantine(uid, result.ident, result.revision, reason="conflict")

                if accepted:
                    self.store.acknowledge_batch(uid, accepted)

            for record in batch.records:

                if record.ident in stale and isinstance(record, SessionSnapshot | ApplicationSnapshot):
                    await self.reconcile_restored(client, base_url, uid, record)

    def _iter_batches(self, uid: int) -> Iterator[ActivityBatch]:
        entries: list[ActivityRecord] = []
        size = _ENVELOPE_SIZE

        for record in self.store.iter_pending(uid):

            length = len(record.model_dump_json().encode())

            if length + _ENVELOPE_SIZE > MAX_ACTIVITY_PACKET_SIZE or (
                isinstance(record, SessionSnapshot | ApplicationSnapshot) and length > MAX_ACTIVITY_SNAPSHOT_SIZE
            ):
                self.store.quarantine(uid, record.ident, record.revision, reason="oversize")
                continue

            if len(entries) == MAX_ACTIVITY_RECORDS or size + length + bool(entries) > MAX_ACTIVITY_PACKET_SIZE:
                yield ActivityBatch(records=tuple(entries))
                entries.clear()
                size = _ENVELOPE_SIZE

            size += length + bool(entries)
            entries.append(record)

        if entries:
            yield ActivityBatch(records=tuple(entries))

    async def reconcile_restored(
        self, client: ActivityClient, base_url: str, uid: int, record: RunSnapshot,
    ) -> None:
        """Rebase observations collected offline without replaying the old part of a backup."""

        if not self.enabled(uid):
            return

        lookup = ActivityLookup(ident=record.ident)
        try:
            response = await client.lookup_activity(base_url, uid, lookup)

        except SyncHttpStatusError as error:

            if error.status != 413:
                raise

            async with self.state_lock:
                self.store.quarantine(uid, record.ident, record.revision, reason="oversize")

            return

        async with self.state_lock:

            if not self.enabled(uid):
                return

            state = self.state_for(uid)

            if state is not None:
                self.store.save_checkpoint(uid, state)

            current = self.store.get_record(uid, record.ident)

            if not isinstance(current, SessionSnapshot | ApplicationSnapshot):
                return

            remote = response.record

            point = self.store.get_recovery_point(uid, record.ident)

            if point is None and current.revision != record.revision:
                # A stale response for an older revision cannot invalidate a new one.
                return

            boundary, revision, parent = point or (len(current.segments), current.revision, None)
            replacement = current if remote is None else _merge_restored(current, remote, boundary, revision)

            if replacement is None:
                self.store.quarantine(uid, current.ident, current.revision, reason="conflict")
                return

            if (
                parent and isinstance(replacement, ApplicationSnapshot)
                and (remote is None or replacement.ident != current.ident)
            ):
                replacement = replacement.model_copy(update={"session_ident": parent})

            self.store.replace_restored(uid, current.ident, current.revision, replacement, state=state)
