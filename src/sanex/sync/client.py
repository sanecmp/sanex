"""Bounded authenticated HTTP transport for sanex synchronization channels."""

import ssl
from dataclasses import dataclass, field
from enum import StrEnum
from types import TracebackType
from typing import Self

import httpx
from sanelib.exceptions import ProtocolError
from sanelib.protocol import (
    MAX_ACTIVITY_PACKET_SIZE,
    MAX_CONTROL_RESPONSE_SIZE,
    ActivityBatch,
    ActivityLookup,
    ActivityLookupResult,
    ActivityReceipt,
    SyncRequest,
    SyncResponse,
    encode_activity_batch,
    encode_activity_lookup,
    encode_sync_request,
    parse_activity_lookup_result,
    parse_activity_receipt,
)

from ..exceptions import (
    SyncHttpStatusError,
    SyncProtocolError,
    SyncTransportError,
)
from .http import build_https_origin_url, create_request_timeout
from .protocol import parse_sync_response

MAX_CONNECTIONS = 2
MAX_KEEPALIVE_CONNECTIONS = 1
KEEPALIVE_EXPIRY = 30.0

class LogUploadResult(StrEnum):
    """Documented terminal result of one technical-log attempt."""

    SAVED = "saved"
    TOO_LARGE = "too_large"
    INVALID_ENCODING = "invalid_encoding"

@dataclass(frozen=True, slots=True)
class _Response:
    status: int
    content: bytes

@dataclass(slots=True)
class SyncHttpClient:
    """Own one hardened long-lived httpx client for all sanea channels."""

    ssl_context: ssl.SSLContext
    transport: httpx.AsyncBaseTransport | None = None
    _client: httpx.AsyncClient = field(init=False, repr=False)

    def __post_init__(self) -> None:
        timeout = create_request_timeout()
        limits = httpx.Limits(
            max_connections=MAX_CONNECTIONS,
            max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=KEEPALIVE_EXPIRY,
        )
        self._client = httpx.AsyncClient(
            verify=self.ssl_context,
            timeout=timeout,
            limits=limits,
            trust_env=False,
            follow_redirects=False,
            http2=False,
            transport=self.transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close pooled HTTP connections."""
        await self._client.aclose()

    async def sync(self, base_url: str, request: SyncRequest) -> SyncResponse:
        """Perform and validate the authenticated control exchange."""
        response = await self._request(
            "sync",
            "POST",
            self._url(base_url, "/client/sync"),
            content=encode_sync_request(request),
            headers={"Content-Type": "application/json"},
            response_limit=MAX_CONTROL_RESPONSE_SIZE,
        )

        if response.status != 200:
            raise SyncHttpStatusError("sync", response.status)

        return parse_sync_response(response.content)

    async def upload_log(self, base_url: str, content: bytes) -> LogUploadResult:
        """Upload one already bounded UTF-8 technical-log tail."""
        response = await self._request(
            "log upload",
            "PUT",
            self._url(base_url, "/client/log"),
            content=content,
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        results = {
            204: LogUploadResult.SAVED,
            413: LogUploadResult.TOO_LARGE,
            422: LogUploadResult.INVALID_ENCODING,
        }
        result = results.get(response.status)

        if result is None:
            raise SyncHttpStatusError("log upload", response.status)

        return result

    async def upload_activity(self, base_url: str, uid: int, batch: ActivityBatch) -> ActivityReceipt:
        """Submit complete snapshots and verify every acknowledgement before returning."""
        try:
            content = await self._post_activity(base_url, uid, encode_activity_batch(batch))
            return parse_activity_receipt(content, batch)

        except ProtocolError as error:
            raise SyncProtocolError(error.path, error.detail) from error

    async def lookup_activity(self, base_url: str, uid: int, lookup: ActivityLookup) -> ActivityLookupResult:
        """Read a single server snapshot to reconcile restored local state."""
        try:
            content = await self._post_activity(base_url, uid, encode_activity_lookup(lookup))
            return parse_activity_lookup_result(content, lookup)

        except ProtocolError as error:
            raise SyncProtocolError(error.path, error.detail) from error

    async def _post_activity(self, base_url: str, uid: int, content: bytes) -> bytes:

        if not isinstance(uid, int) or isinstance(uid, bool) or uid < 0:
            raise SyncProtocolError("$.uid", "invalid account UID")

        response = await self._request(
            "activity",
            "POST",
            self._url(base_url, f"/client/activity/{uid}"),
            content=content,
            headers={"Content-Type": "application/json"},
            response_limit=MAX_ACTIVITY_PACKET_SIZE,
        )

        if response.status != 200:
            raise SyncHttpStatusError("activity", response.status)

        return response.content

    async def _request(
        self,
        operation: str,
        method: str,
        url: httpx.URL,
        content: bytes,
        headers: dict[str, str],
        response_limit: int = 0,
    ) -> _Response:
        try:

            async with self._client.stream(
                method,
                url,
                content=content,
                headers=headers,
            ) as response:
                received = bytearray()

                if response_limit:

                    async for chunk in response.aiter_bytes():
                        received.extend(chunk)

                        if len(received) > response_limit:
                            raise SyncProtocolError(
                                "$",
                                f"{operation} response exceeds {response_limit} bytes",
                            )

                return _Response(response.status_code, bytes(received))

        except SyncProtocolError:
            raise

        except httpx.HTTPError as error:
            raise SyncTransportError(operation, error) from error

        finally:
            self._client.cookies.clear()

    @staticmethod
    def _url(base_url: str, path: str) -> httpx.URL:
        try:
            return build_https_origin_url(base_url, path)

        except ValueError as error:
            raise SyncProtocolError("$.base_url", f"{error}") from error
