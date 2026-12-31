import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from user_account_manager import UserAccountManager


class UserAccountStatusNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ban_notification_loads_configured_topic(self):
        for config, expected in (({"board_id": 42}, 42), ({"board_id": "42"}, 42),
                                 ({"board_id": "0x2a"}, 42), ({}, 0)):
            with (
                self.subTest(config=config),
                patch.dict(sys.modules),
                patch.dict("os.environ", {"SWITCHBOT_TOKEN": "test", "SWITCHBOT_USERNAME": "bot"}, clear=True),
                patch("shared_config.SharedConfig.load"),
                patch("shared_config.SharedConfig.get", side_effect=config.get),
                patch("notification_service.NotificationService.send_switchbot_message", new_callable=AsyncMock) as send,
            ):
                sys.modules.pop("tgone_config", None)
                manager = UserAccountManager()
                await manager._notify_abnormal_work_status("ban", {"bot_id": 123})
                send.assert_awaited_once()
                self.assertEqual(manager.notification_service.control_topic_id, expected)

    async def test_abnormal_work_status_sends_switchbot_notification(self):
        for work_status in ("ban", "frozen"):
            with self.subTest(work_status=work_status):
                notifier = AsyncMock()
                manager = UserAccountManager(notification_service=notifier)

                await manager._notify_abnormal_work_status(
                    work_status,
                    {
                        "phone": "+123456",
                        "check_status": "Telegram <restricted>",
                    },
                )

                notifier.send_switchbot_message.assert_awaited_once()
                message = notifier.send_switchbot_message.await_args.args[0]
                self.assertIn(work_status, message)
                self.assertIn("+123456", message)
                self.assertIn("Telegram &lt;restricted&gt;", message)

    async def test_normal_work_status_does_not_send_notification(self):
        notifier = AsyncMock()
        manager = UserAccountManager(notification_service=notifier)

        await manager._notify_abnormal_work_status("free", {"phone": "+123456"})

        notifier.send_switchbot_message.assert_not_awaited()

    async def test_check_userbot_notifies_when_login_reports_ban(self):
        notifier = AsyncMock()
        manager = UserAccountManager(notification_service=notifier)
        bot_info = {"bot_id": 123, "phone": "+123456", "work_status": "free"}
        checked_info = {
            **bot_info,
            "check_status": "该用户已被封禁",
            "api_id": 1,
            "api_hash": "hash",
        }
        manager.login_bot = AsyncMock(return_value=(None, 4, checked_info))
        manager.load_config = lambda: {}

        with patch("user_account_manager.MySQLPool.execute", new=AsyncMock()):
            await manager.check_userbot(bot_info)

        notifier.send_switchbot_message.assert_awaited_once()
        self.assertIn("ban", notifier.send_switchbot_message.await_args.args[0])

    async def test_frozen_contact_import_skips_checks_and_records_status(self):
        cases = (
            ("FROZEN_METHOD_INVALID", None, None),
            ("This method is unavailable for frozen accounts", 42, OSError("connection lost")),
        )
        for reason, topic_id, disconnect_error in cases:
            with self.subTest(reason=reason):
                notifier = AsyncMock()
                manager = UserAccountManager(notification_service=notifier)
                info = {"bot_id": 123, "api_id": 1, "api_hash": "test", "topic_id": topic_id}
                client = AsyncMock(side_effect=RuntimeError(reason))
                client.disconnect.side_effect = disconnect_error
                client.get_me.return_value = SimpleNamespace(id=123, username="user", first_name="Test", last_name=None)
                manager.login_bot = AsyncMock(return_value=(client, 1, info.copy()))
                manager.create_account_topic = AsyncMock()
                manager.send_account_topic_response = AsyncMock()
                manager.load_config = lambda: {}

                with (
                    patch("user_account_manager.SharedConfig.get", return_value=7),
                    patch("user_account_manager.time.time", return_value=1700000000),
                    patch("user_account_manager.MySQLPool.execute", new_callable=AsyncMock) as execute,
                ):
                    await manager.check_userbot(info)

                client.assert_awaited_once()
                client.get_entity.assert_not_awaited()
                client.send_message.assert_not_awaited()
                manager.create_account_topic.assert_not_awaited()
                manager.send_account_topic_response.assert_not_awaited()
                client.disconnect.assert_awaited_once()
                notifier.send_switchbot_message.assert_awaited_once()
                self.assertIn(reason, notifier.send_switchbot_message.await_args.args[0])
                self.assertEqual(notifier.send_switchbot_message.await_args.kwargs.get("message_thread_id"), topic_id)
                execute.assert_awaited_once()
                self.assertEqual(execute.await_args.args[1][9:13], (topic_id, "frozen", 1700000000, reason))
