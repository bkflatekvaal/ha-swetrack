"""Static-friendly regression coverage for cloud response resource limits."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "swetrack"


def load_module(name, path):
    """Load one integration module without importing Home Assistant."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


MODELS = load_module("swetrack_resource_models", COMPONENT / "models.py")


class FakeContent:
    """Provide response chunks through aiohttp's streaming interface."""

    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class FakeResponse:
    """Minimal response accepted by the bounded reader."""

    def __init__(
        self,
        chunks,
        *,
        content_encoding="identity",
        content_length=None,
        status=200,
    ):
        self.headers = {"Content-Encoding": content_encoding}
        self.content_length = content_length
        self.content = FakeContent(chunks)
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeSession:
    """Capture request controls while returning one fake response."""

    def __init__(self, response):
        self.response = response
        self.request_kwargs = None

    def request(self, method, url, **kwargs):
        self.request_kwargs = kwargs
        return self.response


class ResponseLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        package_name = "swetrack_resource_api"
        package = type(sys)(package_name)
        package.__path__ = []
        sys.modules[package_name] = package
        sys.modules[f"{package_name}.models"] = MODELS
        self.api = load_module(f"{package_name}.api", COMPONENT / "api.py")

    async def test_bounded_identity_json_remains_accepted(self):
        body = json.dumps({"data": {"devices": [{"id": "tracker-1"}]}}).encode()
        response = FakeResponse([body], content_length=len(body))

        result = await self.api.SweTrackApiClient._read_response_body(response)

        self.assertEqual(json.loads(result), json.loads(body))

    async def test_request_disables_automatic_decompression(self):
        body = b'{"data":{"devices":[]}}'
        session = FakeSession(FakeResponse([body], content_length=len(body)))
        client = self.api.SweTrackApiClient(session, "key", "https://example.test")

        result = await client.async_get_devices()

        self.assertEqual(result.data, {"data": {"devices": []}})
        self.assertFalse(session.request_kwargs["auto_decompress"])
        self.assertEqual(
            session.request_kwargs["headers"]["Accept-Encoding"], "identity"
        )

    async def test_device_limit_at_api_boundary(self):
        for count in (50, 51):
            body = json.dumps(
                {"devices": [{"id": i} for i in range(1, count + 1)]}
            ).encode()
            client = self.api.SweTrackApiClient(
                FakeSession(FakeResponse([body])), "key", "https://example.test"
            )
            if count == 50:
                response = await client.async_get_devices()
                self.assertEqual(len(response.data["devices"]), count)
            else:
                with self.assertRaisesRegex(self.api.SweTrackApiError, "more than 50"):
                    await client.async_get_devices()

    async def test_streamed_body_over_limit_is_rejected(self):
        response = FakeResponse(
            [b"x" * self.api.MAX_RESPONSE_BYTES, b"x"],
            content_length=None,
        )

        with self.assertRaisesRegex(
            self.api.SweTrackApiError, "exceeded the maximum size"
        ):
            await self.api.SweTrackApiClient._read_response_body(response)

    async def test_encoded_body_is_rejected_before_reading(self):
        response = FakeResponse([b"compressed"], content_encoding="gzip")

        with self.assertRaisesRegex(
            self.api.SweTrackApiError, "unsupported content encoding"
        ):
            await self.api.SweTrackApiClient._read_response_body(response)

    def test_oversized_json_field_is_rejected(self):
        payload = {"name": "x" * (self.api.MAX_JSON_STRING_LENGTH + 1)}

        with self.assertRaisesRegex(self.api.SweTrackApiError, "oversized text field"):
            self.api.SweTrackApiClient._validate_json_payload(payload)

    def test_oversized_number_is_rejected_before_conversion(self):
        number = "1" * (self.api.MAX_JSON_NUMBER_LENGTH + 1)

        with self.assertRaisesRegex(ValueError, "oversized JSON integer"):
            json.loads(number, parse_int=self.api.SweTrackApiClient._parse_json_int)


class DeviceLimitTests(unittest.TestCase):
    def device(self, device_id):
        return {"id": device_id, "name": f"Tracker {device_id}", "status": "online"}

    def test_ordinary_device_payload_is_preserved(self):
        payload = {"data": {"devices": [self.device("one"), self.device("two")]}}

        devices, device_count = MODELS.normalize_devices(payload)

        self.assertEqual(set(devices), {"one", "two"})
        self.assertEqual(device_count, 2)
        self.assertEqual(devices["one"].name, "Tracker one")

    def test_excessive_device_array_is_rejected_before_copy(self):
        payload = [
            self.device(str(index)) for index in range(MODELS.MAX_DEVICE_COUNT + 1)
        ]

        with self.assertRaisesRegex(MODELS.SweTrackPayloadError, "more than"):
            MODELS.extract_device_list(payload)

    def test_allowlist_filters_before_normalization(self):
        selected = self.device("selected")
        disabled = self.device("disabled")

        with patch.object(
            MODELS, "normalize_device", wraps=MODELS.normalize_device
        ) as normalize:
            devices, device_count = MODELS.normalize_devices(
                [selected, disabled], {"selected"}
            )

        self.assertEqual(set(devices), {"selected"})
        self.assertEqual(device_count, 2)
        normalize.assert_called_once_with(selected)


if __name__ == "__main__":
    unittest.main()
