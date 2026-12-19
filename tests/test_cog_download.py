from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

try:
    import discord.ext.commands  # noqa: F401
except (ImportError, ModuleNotFoundError):
    HAS_DISCORD = False
else:
    HAS_DISCORD = True

if HAS_DISCORD:
    from open_workshop_discord_bot.cogs.workshop import WorkshopCog
    from open_workshop_discord_bot.service import DownloadResponse, OpenWorkshopDownloadTooLarge


@unittest.skipUnless(HAS_DISCORD, "install discord.py to exercise the cog")
class DownloadCogTests(unittest.IsolatedAsyncioTestCase):
    def make_cog(self, fetch):
        api_config = SimpleNamespace(max_concurrent_downloads=1, direct_download_threshold_bytes=100)
        config = SimpleNamespace(
            api=api_config,
            messages=SimpleNamespace(download_started="started", download_duration_template="{elapsed}"),
        )
        bot = SimpleNamespace(config=config, api_client=SimpleNamespace(fetch_download=fetch))
        cog = WorkshopCog(bot)
        cog._fetch_mod_info = AsyncMock(return_value=(1, {"name": "mod", "size_direct": None}))
        cog._record_statistics_outcome = AsyncMock()
        cog._build_mod_links_view = lambda *_args, **_kwargs: None
        return cog

    def interaction(self, send):
        return SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=send),
            edit_original_response=AsyncMock(),
            filesize_limit=5,
        )

    async def test_known_direct_size_skips_archive_download(self):
        fetch = AsyncMock()
        cog = self.make_cog(fetch)
        cog._fetch_mod_info = AsyncMock(return_value=(1, {"name": "mod", "size_direct": 20, "size_torrent": 3}))
        cog._send_large_mod = AsyncMock()
        await cog._handle_download(self.interaction(AsyncMock()), "https://openworkshop.miskler.ru/mod/1")
        fetch.assert_not_awaited()
        self.assertEqual(cog._send_large_mod.await_args.args[-1], 20)

    async def test_slot_stays_held_until_discord_finishes_sending(self):
        sending = asyncio.Event()
        release = asyncio.Event()
        fetch = AsyncMock(return_value=DownloadResponse(kind="archive", content_type="application/zstd", data=b"abc", filename="mod.tar.zst"))
        cog = self.make_cog(fetch)

        async def slow_send(**_kwargs):
            sending.set()
            await release.wait()

        first = asyncio.create_task(cog._handle_download(self.interaction(slow_send), "https://openworkshop.miskler.ru/mod/1"))
        await asyncio.wait_for(sending.wait(), 1)
        second = asyncio.create_task(cog._handle_download(self.interaction(AsyncMock()), "https://openworkshop.miskler.ru/mod/1"))
        await asyncio.sleep(0.02)
        self.assertEqual(fetch.await_count, 1)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(fetch.await_count, 2)
        self.assertTrue(all(call.kwargs["max_bytes"] == 5 for call in fetch.await_args_list))

    async def test_oversized_stream_uses_direct_link_and_releases_slot(self):
        fetch = AsyncMock(side_effect=OpenWorkshopDownloadTooLarge(20))
        cog = self.make_cog(fetch)
        cog._send_large_mod = AsyncMock()
        await cog._handle_download(self.interaction(AsyncMock()), "https://openworkshop.miskler.ru/mod/1")
        cog._send_large_mod.assert_awaited_once()
        self.assertIsNone(cog._send_large_mod.await_args.args[-1])
        await asyncio.wait_for(cog._download_slots.acquire(), 1)
        cog._download_slots.release()

    async def test_cancelled_send_releases_slot(self):
        sending = asyncio.Event()
        fetch = AsyncMock(return_value=DownloadResponse(kind="archive", content_type="application/zip", data=b"abc", filename="mod.zip"))
        cog = self.make_cog(fetch)

        async def wait_forever(**_kwargs):
            sending.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(cog._handle_download(self.interaction(wait_forever), "https://openworkshop.miskler.ru/mod/1"))
        await asyncio.wait_for(sending.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(cog._download_slots.acquire(), 1)
        cog._download_slots.release()

    async def test_unknown_total_does_not_claim_observed_prefix_is_the_file_size(self):
        cog = self.make_cog(AsyncMock())
        cog.config.messages.large_mod_unknown_size_title = "Large archive: {name}"
        cog.config.messages.large_mod_description = "Use the link"
        cog.config.ui = SimpleNamespace(large_mod_embed_color="blurple")
        interaction = self.interaction(AsyncMock())
        await cog._send_large_mod(interaction, 1, {"name": "mod"}, None)
        self.assertEqual(interaction.followup.send.await_args.kwargs["embed"].title, "Large archive: mod")
