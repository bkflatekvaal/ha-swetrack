"""Asynchronous client for the public SweTrack API."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from aiohttp import ClientError, ClientResponse, ClientSession

from .models import SweTrackPayloadError, extract_device_list


MAX_RESPONSE_BYTES = 1024 * 1024
MAX_JSON_STRING_LENGTH = 4096
MAX_JSON_NUMBER_LENGTH = 128
MAX_JSON_VALUES = 10_000
_RESPONSE_CHUNK_SIZE = 64 * 1024


class SweTrackApiError(Exception):
    """Base SweTrack API exception."""


class SweTrackAuthError(SweTrackApiError):
    """Authentication failed."""


class SweTrackRateLimitError(SweTrackApiError):
    """API rate limit was reached."""


@dataclass(slots=True)
class SweTrackResponse:
    """Normalized API response."""

    data: Any
    headers: dict[str, str]


class SweTrackApiClient:
    """Small async client for SweTrack."""

    def __init__(self, session: ClientSession, api_key: str, base_url: str) -> None:
        self._session = session
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/") + "/"

    async def async_get_account(self) -> SweTrackResponse:
        """Return account information."""
        return await self._request("GET", "account/info")

    async def async_get_devices(self) -> SweTrackResponse:
        """Return all devices and their current state."""
        response = await self._request("GET", "devices/info")
        try:
            # Validate the collection limit before the coordinator copies or
            # normalizes any response-controlled device objects.
            extract_device_list(response.data)
        except SweTrackPayloadError as err:
            raise SweTrackApiError(str(err)) from err
        return response

    async def async_get_event_count(self) -> SweTrackResponse:
        """Return one event page whose pagination contains the total count."""
        return await self._request(
            "POST",
            "events/list",
            json_data={
                "pagesize": 1,
                "page": 1,
                "sort": "latest",
                "onlywithposition": False,
            },
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_data: dict[str, Any] | None = None,
    ) -> SweTrackResponse:
        url = self._base_url + path.lstrip("/")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Reading an identity body ourselves gives this integration a hard
            # byte ceiling that cannot be bypassed by a compressed response.
            "Accept-Encoding": "identity",
        }

        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                json=json_data,
                timeout=30,
                auto_decompress=False,
            ) as response:
                if response.status in (401, 403):
                    raise SweTrackAuthError("Invalid or expired SweTrack API key")
                if response.status == 429:
                    raise SweTrackRateLimitError("SweTrack API rate limit reached")

                body = await self._read_response_body(response)
                self._raise_for_status(response, body)
                try:
                    payload = json.loads(
                        body,
                        parse_int=self._parse_json_int,
                        parse_float=self._parse_json_float,
                    )
                except (RecursionError, ValueError) as err:
                    text = body[:800].decode("utf-8", errors="replace")
                    raise SweTrackApiError(
                        f"SweTrack returned invalid JSON: {text[:200]}"
                    ) from err

                self._validate_json_payload(payload)

                return SweTrackResponse(
                    data=payload,
                    headers={key.lower(): value for key, value in response.headers.items()},
                )
        except SweTrackApiError:
            raise
        except ClientError as err:
            raise SweTrackApiError(f"Communication with SweTrack failed: {err}") from err

    @staticmethod
    async def _read_response_body(response: ClientResponse) -> bytes:
        """Read an uncompressed response without exceeding the byte ceiling."""
        content_encoding = response.headers.get("Content-Encoding", "identity")
        if content_encoding.strip().lower() not in {"", "identity"}:
            raise SweTrackApiError(
                f"SweTrack returned unsupported content encoding: {content_encoding}"
            )

        if (
            response.content_length is not None
            and response.content_length > MAX_RESPONSE_BYTES
        ):
            raise SweTrackApiError("SweTrack response exceeded the maximum size")

        body = bytearray()
        async for chunk in response.content.iter_chunked(_RESPONSE_CHUNK_SIZE):
            if len(chunk) > MAX_RESPONSE_BYTES - len(body):
                raise SweTrackApiError("SweTrack response exceeded the maximum size")
            body.extend(chunk)
        return bytes(body)

    @staticmethod
    def _parse_json_int(value: str) -> int:
        """Parse an integer only when its token has a conservative size."""
        if len(value) > MAX_JSON_NUMBER_LENGTH:
            raise ValueError("oversized JSON integer")
        return int(value)

    @staticmethod
    def _parse_json_float(value: str) -> float:
        """Parse a float only when its token has a conservative size."""
        if len(value) > MAX_JSON_NUMBER_LENGTH:
            raise ValueError("oversized JSON float")
        return float(value)

    @staticmethod
    def _validate_json_payload(payload: Any) -> None:
        """Reject JSON structures that would amplify downstream processing."""
        pending = [payload]
        value_count = 1

        while pending:
            value = pending.pop()
            if isinstance(value, str):
                if len(value) > MAX_JSON_STRING_LENGTH:
                    raise SweTrackApiError(
                        "SweTrack response contained an oversized text field"
                    )
                continue

            if isinstance(value, dict):
                children = len(value)
                if value_count + children > MAX_JSON_VALUES:
                    raise SweTrackApiError(
                        "SweTrack response contained too many JSON values"
                    )
                value_count += children
                for key in value:
                    if len(key) > MAX_JSON_STRING_LENGTH:
                        raise SweTrackApiError(
                            "SweTrack response contained an oversized field name"
                        )
                pending.extend(value.values())
                continue

            if isinstance(value, list):
                children = len(value)
                if value_count + children > MAX_JSON_VALUES:
                    raise SweTrackApiError(
                        "SweTrack response contained too many JSON values"
                    )
                value_count += children
                pending.extend(value)

    @staticmethod
    def _raise_for_status(response: ClientResponse, body: bytes) -> None:
        if response.status >= 400:
            text = body[:1200].decode("utf-8", errors="replace")
            raise SweTrackApiError(
                f"SweTrack API returned HTTP {response.status}: {text[:300]}"
            )
