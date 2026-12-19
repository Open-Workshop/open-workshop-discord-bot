from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import types
import unittest

from aiohttp import ClientSession, web

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

try:
    import discord  # noqa: F401
except ModuleNotFoundError:
    discord_stub = types.ModuleType("discord")
    discord_stub.Color = type("Color", (), {"__init__": lambda self, value=0: setattr(self, "value", value)})
    sys.modules["discord"] = discord_stub

from open_workshop_discord_bot.service import (
    OpenWorkshopAPI, OpenWorkshopDownloadTooLarge, OpenWorkshopResponseError,
)


class _DummyContent:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.bytes_read = 0

    async def iter_chunked(self, size):
        for offset in range(0, len(self.data), min(size, 4)):
            chunk = self.data[offset : offset + min(size, 4)]
            self.bytes_read += len(chunk)
            yield chunk


class _DummyResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_payload: object | None = None,
        read_payload: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._json_payload = json_payload
        self._read_payload = read_payload
        self.headers = headers or {}
        self.content = _DummyContent(read_payload if json_payload is None else json.dumps(json_payload).encode())
        self.exited = False

    async def __aenter__(self) -> "_DummyResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.exited = True
        return False

    async def text(self) -> str:
        if self._json_payload is not None:
            return json.dumps(self._json_payload)
        return self._read_payload.decode("utf-8", errors="replace")

    async def read(self) -> bytes:
        return self._read_payload


class _DummySession:
    def __init__(self, responses: dict[tuple[str, str], _DummyResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def request(self, method: str, url: str, **kwargs) -> _DummyResponse:
        self.calls.append((method, url, dict(kwargs)))
        return self.responses[(method, url)]

    def get(self, url: str, **kwargs) -> _DummyResponse:
        self.calls.append(("GET", url, dict(kwargs)))
        return self.responses[("GET", url)]


class OpenWorkshopServiceTests(unittest.TestCase):
    def test_fetch_mod_info_uses_direct_object_payload(self) -> None:
        session = _DummySession(
            {
                ("GET", "https://api.example/mods/784"): _DummyResponse(
                    status=200,
                    json_payload={"id": 784, "name": "Wolfein Race", "size_direct": 1234},
                )
            }
        )
        api = OpenWorkshopAPI(session, "https://api.example", request_timeout_seconds=5)

        payload = asyncio.run(api.fetch_mod_info(784))

        self.assertEqual(payload["id"], 784)
        self.assertEqual(payload["name"], "Wolfein Race")
        self.assertEqual(session.calls[0][0], "GET")
        self.assertEqual(session.calls[0][1], "https://api.example/mods/784")

    def test_fetch_mod_info_by_source_id_uses_items_response(self) -> None:
        session = _DummySession(
            {
                ("GET", "https://api.example/mods"): _DummyResponse(
                    status=200,
                    json_payload={
                        "items": [
                            {
                                "id": 784,
                                "name": "Wolfein Race",
                                "size_direct": 1234,
                                "source": "steam",
                                "source_id": 3701480464,
                            }
                        ]
                    },
                )
            }
        )
        api = OpenWorkshopAPI(session, "https://api.example", request_timeout_seconds=5)

        mod_id, payload = asyncio.run(api.fetch_mod_info_by_source_id("steam", 3701480464))

        self.assertEqual(mod_id, 784)
        self.assertEqual(payload["source"], "steam")
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://api.example/mods")
        self.assertEqual(kwargs["params"]["page_size"], 1)
        self.assertEqual(kwargs["params"]["page"], 0)
        self.assertEqual(kwargs["params"]["sources"], ["steam"])
        self.assertEqual(kwargs["params"]["source_ids"], ["3701480464"])

    def test_fetch_mod_info_by_source_id_supports_factorio_source_ids(self) -> None:
        session = _DummySession(
            {
                ("GET", "https://api.example/mods"): _DummyResponse(
                    status=200,
                    json_payload={
                        "items": [
                            {
                                "id": 107531,
                                "name": "Planet Ribbonia",
                                "size_direct": 1616434,
                                "source": "factorio",
                                "source_id": "ribbonia",
                            }
                        ]
                    },
                )
            }
        )
        api = OpenWorkshopAPI(session, "https://api.example", request_timeout_seconds=5)

        mod_id, payload = asyncio.run(api.fetch_mod_info_by_source_id("factorio", "ribbonia"))

        self.assertEqual(mod_id, 107531)
        self.assertEqual(payload["source"], "factorio")
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://api.example/mods")
        self.assertEqual(kwargs["params"]["page_size"], 1)
        self.assertEqual(kwargs["params"]["page"], 0)
        self.assertEqual(kwargs["params"]["sources"], ["factorio"])
        self.assertEqual(kwargs["params"]["source_ids"], ["ribbonia"])

    def test_fetch_download_follows_download_url(self) -> None:
        download_url = "https://storage.example/download/archive/mods/784/main.zip?filename=Wolfein_Race.zip"
        session = _DummySession(
            {
                ("POST", "https://api.example/mods/784/download-url"): _DummyResponse(
                    status=200,
                    json_payload={
                        "download_url": download_url,
                        "filename": "Wolfein_Race.zip",
                    },
                ),
                ("GET", download_url): _DummyResponse(
                    status=200,
                    read_payload=b"zip-bytes",
                    headers={
                        "content-type": "application/zip",
                        "content-disposition": "attachment; filename=Wolfein_Race.zip",
                    },
                ),
            }
        )
        api = OpenWorkshopAPI(session, "https://api.example", request_timeout_seconds=5)

        result = asyncio.run(api.fetch_download(784, max_bytes=1024))

        self.assertEqual(result.kind, "archive")
        self.assertEqual(result.data, b"zip-bytes")
        self.assertEqual(result.filename, "Wolfein_Race.zip")
        self.assertEqual(
            [call[:2] for call in session.calls],
            [
                ("POST", "https://api.example/mods/784/download-url"),
                ("GET", download_url),
            ],
        )

    def test_stream_without_length_and_dishonest_length_is_limited(self) -> None:
        for headers in ({}, {"content-length": "2"}):
            with self.subTest(headers=headers):
                response = _DummyResponse(read_payload=b"x" * 100, headers=headers)
                session = _DummySession({
                    ("POST", "https://api.example/mods/1/download-url"): _DummyResponse(json_payload={"download_url": "https://storage.example/file"}),
                    ("GET", "https://storage.example/file"): response,
                })
                api = OpenWorkshopAPI(session, "https://api.example", request_timeout_seconds=5)
                with self.assertRaises(OpenWorkshopDownloadTooLarge):
                    asyncio.run(api.fetch_download(1, max_bytes=10))
                self.assertLess(response.content.bytes_read, 100)
                self.assertTrue(response.exited)

    def test_error_response_body_is_bounded_and_zstd_gets_correct_extension(self) -> None:
        error = _DummyResponse(status=503, read_payload=b"x" * 100_000)
        session = _DummySession({
            ("POST", "https://api.example/mods/1/download-url"): _DummyResponse(json_payload={"download_url": "https://storage.example/file", "filename": "mod.zip"}),
            ("GET", "https://storage.example/file"): error,
        })
        api = OpenWorkshopAPI(session, "https://api.example", request_timeout_seconds=5)
        with self.assertRaises(OpenWorkshopResponseError):
            asyncio.run(api.fetch_download(1, max_bytes=200_000))
        self.assertLess(error.content.bytes_read, 100_000)
        self.assertTrue(error.exited)

        session.responses[("GET", "https://storage.example/file")] = _DummyResponse(
            read_payload=b"zstd", headers={"content-type": "application/zstd"}
        )
        result = asyncio.run(api.fetch_download(1, max_bytes=100))
        self.assertEqual(result.filename, "mod.tar.zst")


class OpenWorkshopStreamIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_chunked_response_without_content_length_is_cut_off(self):
        app = web.Application()
        disconnected = asyncio.Event()
        base = ""

        async def download_url(_request):
            return web.json_response({"download_url": f"{base}/archive", "filename": "mod.zip"})

        async def archive(request):
            response = web.StreamResponse(headers={"Content-Type": "application/zstd"})
            await response.prepare(request)
            try:
                for _ in range(100):
                    await response.write(b"x" * 1024)
                    await asyncio.sleep(0.002)
            except ConnectionResetError:
                disconnected.set()
            return response

        app.router.add_post("/mods/1/download-url", download_url)
        app.router.add_get("/archive", archive)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with ClientSession() as session:
                api = OpenWorkshopAPI(session, base, request_timeout_seconds=5)
                with self.assertRaises(OpenWorkshopDownloadTooLarge):
                    await api.fetch_download(1, max_bytes=2048)
                await asyncio.wait_for(disconnected.wait(), 2)
        finally:
            await runner.cleanup()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
