import unittest
from unittest.mock import AsyncMock, patch

from user_account_manager import UserAccountManager


class UserAccountStatusNotificationTests(unittest.IsolatedAsyncioTestCase):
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
