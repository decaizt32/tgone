import ast
import asyncio
from datetime import datetime, timedelta, timezone
from html import escape
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


class GetAuthorizationsRequest:
    pass


class ResetAuthorizationRequest:
    def __init__(self, hash):
        self.hash = hash


class Authorizations:
    def __init__(self, authorizations):
        self.authorizations = authorizations


def load_check_active_sessions():
    source = Path(__file__).resolve().parents[1] / "user_account_manager.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    manager = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "UserAccountManager"
    )
    function = next(
        node for node in manager.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "check_active_sessions"
    )
    namespace = {
        "datetime": datetime,
        "timedelta": timedelta,
        "APP_TIMEZONE": timezone.utc,
        "TelegramClient": Client,
        "GetAuthorizationsRequest": GetAuthorizationsRequest,
        "ResetAuthorizationRequest": ResetAuthorizationRequest,
        "Authorizations": Authorizations,
        "WHITELIST": {"trusted"},
        "BLACKLIST": {"blocked"},
        "SharedConfig": SimpleNamespace(get=Mock(return_value=123)),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
    return namespace["check_active_sessions"]


def authorization(hash, device, age):
    return SimpleNamespace(
        hash=hash, device_model=device, platform="test", ip="test",
        date_created=datetime.now(timezone.utc) - timedelta(days=age),
    )


class Client:
    def __init__(self, authorizations, fail_hash=None):
        self.authorizations = authorizations
        self.fail_hash = fail_hash
        self.reset_hashes = []
        self.send_message = AsyncMock()

    async def __call__(self, request):
        if isinstance(request, GetAuthorizationsRequest):
            return Authorizations(self.authorizations)
        if request.hash == self.fail_hash:
            raise RuntimeError("reset failed")
        self.reset_hashes.append(request.hash)


class ActiveSessionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_preserves_session_rules_and_sends_report(self):
        sessions = [
            authorization(0, "current", 30),
            authorization(1, "trusted", 30),
            authorization(2, "blocked", 1),
            authorization(3, "blocked", 30),
            authorization(-212406687192506612, "other", 30),
            authorization(4, "other", 30),
        ]
        client = Client(sessions)
        with patch("builtins.print"):
            result = await load_check_active_sessions()(None, client)
        self.assertEqual(client.reset_hashes, [3, -212406687192506612])
        self.assertEqual(
            result,
            "✅ (本身)current\n✅ (白名单)trusted\n❗️ (七天新增)blocked\n"
            "❌ (黑名单)blocked\n❌ (特殊)other\n⚠️ (建議删除)other\n",
        )
        client.send_message.assert_awaited_once_with(
            123, f"\ndevice_model=\n{result}", parse_mode="HTML"
        )

    async def test_failed_reset_is_logged_and_remaining_sessions_are_processed(self):
        client = Client([
            authorization(3, "blocked", 30),
            authorization(4, "blocked", 30),
        ], fail_hash=3)
        with patch("builtins.print") as print_mock:
            result = await load_check_active_sessions()(None, client)
        print_mock.assert_any_call("❌ 删除 3 失败: reset failed")
        self.assertEqual(client.reset_hashes, [4])
        self.assertEqual(result, "❌ (黑名单)blocked\n")
        client.send_message.assert_awaited_once()


class ScheduledLoginCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                 and node.name in {"run_time_print_job_if_due", "_inspect_userbot_devices"}]
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.last_run = Path(directory.name) / "last_run.txt"
        self.client = AsyncMock(return_value=Authorizations([]))
        self.client.is_connected = Mock(return_value=True)
        self.get_me = AsyncMock(return_value=SimpleNamespace(username="local_bot"))
        self.report = AsyncMock()
        namespace = dict(
            os=os, datetime=datetime, asyncio=asyncio, APP_TIMEZONE=timezone.utc,
            LAST_TIME_FILE=self.last_run, MIN_EXEC_INTERVAL_SECONDS=12 * 3600,
            KEY_USER_ID=123, WHITELIST={"trusted"}, BOT_NAME="local_bot", escape=escape,
            GetAuthorizationsRequest=GetAuthorizationsRequest, ResetAuthorizationRequest=ResetAuthorizationRequest,
            TelegramUnauthorizedError=PermissionError, user_client=self.client,
            bot_client=SimpleNamespace(get_me=self.get_me),
            notification_service=SimpleNamespace(send_switchbot_message=self.report),
        )
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
        self.run_check = namespace["run_time_print_job_if_due"]

    async def test_reports_device_actions_and_token_once_per_due_run(self):
        self.client.side_effect = [
            Authorizations([authorization(0, "current", 0), authorization(1, "trusted", 0),
                            authorization(2, "<other>", 0), authorization(3, "other2", 0)]),
            True, False,
        ]
        await self.run_check()
        await self.run_check()

        self.get_me.assert_awaited_once_with()
        self.report.assert_awaited_once()
        message = self.report.await_args.args[0]
        self.assertIn("共 4 个会话，已终止 1 个，处理失败 1 个", message)
        self.assertIn("&lt;other&gt;（已终止）", message)
        self.assertIn("other2（处理失败）", message)
        self.assertIn("本机 Bot token 正常：@local_bot", message)
        self.assertEqual([call.args[0].hash for call in self.client.await_args_list[1:]], [2, 3])

    async def test_invalid_token_still_reports_completed_device_check(self):
        self.get_me.side_effect = PermissionError("private error detail")
        await self.run_check()
        self.report.assert_awaited_once()
        message = self.report.await_args.args[0]
        self.assertIn("共 0 个会话", message)
        self.assertIn("token 错误或已失效", message)
        self.assertNotIn("private error detail", message)
        self.assertTrue(self.last_run.is_file())

    async def test_failed_device_query_and_bot_network_error_are_both_reported(self):
        self.client.side_effect = RuntimeError("device query failed")
        self.get_me.side_effect = TimeoutError()
        await self.run_check()
        self.report.assert_awaited_once()
        message = self.report.await_args.args[0]
        self.assertIn("登录设备检查失败", message)
        self.assertIn("token 验证未完成（TimeoutError）", message)
        self.assertFalse(self.last_run.exists())

    async def test_disconnected_userbot_skips_the_scheduled_check(self):
        self.client.is_connected.return_value = False
        await self.run_check()
        self.get_me.assert_not_awaited()
        self.report.assert_not_awaited()
        self.assertFalse(self.last_run.exists())


if __name__ == "__main__":
    unittest.main()
