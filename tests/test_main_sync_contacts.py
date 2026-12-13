import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from telethon.errors import FloodWaitError, UsernameInvalidError, UsernameNotOccupiedError
from telethon.tl.functions.contacts import AddContactRequest


class SyncContactsTests(unittest.IsolatedAsyncioTestCase):
    async def run_sync(self, row, entity):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text())
        function = next(node for node in tree.body
                        if isinstance(node, ast.AsyncFunctionDef) and node.name == "sync_bot")
        client = AsyncMock()
        client.get_entity.return_value = entity
        media = SimpleNamespace(fetch_bot_info_list=AsyncMock(return_value=[row]),
                                update_bot_status=AsyncMock())
        namespace = dict(user_client=client, media_utils=media,
                         asyncio=SimpleNamespace(sleep=AsyncMock()),
                         AddContactRequest=AddContactRequest, FloodWaitError=FloodWaitError,
                         UsernameInvalidError=UsernameInvalidError,
                         UsernameNotOccupiedError=UsernameNotOccupiedError)
        exec(compile(ast.Module(body=[function], type_ignores=[]), "<sync>", "exec"), namespace)
        await namespace["sync_bot"]()
        return client, media

    async def test_user_is_added_as_contact_without_start(self):
        entity = SimpleNamespace(first_name="Alice", last_name="", bot=False)
        client, media = await self.run_sync(
            dict(bot_id="123", user_id=123, bot_name="alice"), entity)
        request = client.await_args.args[0]
        self.assertIsInstance(request, AddContactRequest)
        self.assertIs(request.id, entity)
        self.assertEqual(request.first_name, "Alice")
        self.assertEqual(request.phone, "")
        client.send_message.assert_not_awaited()
        media.update_bot_status.assert_awaited_once_with("123", "used")

    async def test_bot_still_receives_start(self):
        entity = SimpleNamespace(bot=True)
        client, media = await self.run_sync(
            dict(bot_id=456, user_id=123, bot_name="test_bot"), entity)
        client.assert_not_awaited()
        client.send_message.assert_awaited_once_with("test_bot", "/start")
        media.update_bot_status.assert_awaited_once_with(456, "used")
