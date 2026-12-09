"""Run with Python and aiohttp; no real requests or credentials."""
import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp


def load_candidate():
    mods = {n: ModuleType(n) for n in (
        "astrbot", "astrbot.api", "astrbot.api.event", "astrbot.api.star",
        "Crypto", "Crypto.Cipher", "Crypto.Util", "Crypto.Util.Padding",
    )}
    mods["Crypto.Cipher"].AES = None
    mods["Crypto.Util.Padding"].pad = None
    mods["astrbot.api.event"].filter = SimpleNamespace(command=lambda *args: lambda func: func)
    mods["astrbot.api.event"].AstrMessageEvent = object
    mods["astrbot.api.star"].Context = object
    mods["astrbot.api.star"].Star = type("Star", (), {"__init__": lambda self, context: None})
    mods["astrbot.api.star"].register = lambda *args: lambda cls: cls
    mods["astrbot.api"].AstrBotConfig = dict
    mods["astrbot.api"].logger = SimpleNamespace(error=lambda *_: None, info=lambda *_: None)
    path = Path(__file__).with_name("main.py")
    spec = importlib.util.spec_from_file_location("gf2_candidate", path)
    candidate = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, mods):
        spec.loader.exec_module(candidate)
    return candidate


plugin = load_candidate()


class FakeResponse:
    def __init__(self, status, payload, content_type="application/json"):
        self.status = status
        self.content_type = content_type
        self.json = AsyncMock(return_value=payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.response

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None


class GF2Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = plugin.GF2DailyPlugin(None, {"account": "offline-user", "password": "placeholder"})
        self.p._login = AsyncMock(return_value="fake-offline-jwt")
        self.p._get_task_list = AsyncMock(return_value={})
        self.p._get_topic_list = AsyncMock(return_value=[])
        self.p._get_exchange_list = AsyncMock(return_value=[])
        self.p._get_user_info = AsyncMock(return_value=None)
        for method in ("_view_topic", "_like_topic", "_share_topic", "_exchange_item"):
            setattr(self.p, method, AsyncMock(side_effect=AssertionError("no write in mock flow")))

    async def command(self, raw, response):
        session = FakeSession(response)
        with patch.object(plugin.aiohttp, "ClientSession", return_value=session):
            event = SimpleNamespace(message_str=raw, plain_result=lambda s: s)
            output = [msg async for msg in self.p.gf2(event)]
        return output, session

    def assert_stopped(self):
        for method in ("_get_task_list", "_get_topic_list", "_get_exchange_list",
                       "_get_user_info", "_view_topic", "_like_topic", "_share_topic",
                       "_exchange_item"):
            getattr(self.p, method).assert_not_awaited()

    async def test_route_and_explicit_success_no_made_up_reward(self):
        out, session = await self.command("/gf2", FakeResponse(200, {"Code": 0}))
        self.assertIn("签到成功", out[0])
        self.assertNotIn("奖励×0", out[0])
        self.assertNotIn("已签到", out[0])
        self.assertEqual(len(session.calls), 1)
        method, url, options = session.calls[0]
        self.assertEqual((method, url), ("POST", "https://gf2-bbs-api.exiliumgf.com/community/task/common_sign_in"))
        self.assertEqual(options["json"], {})
        self.assertEqual(options["headers"]["Authorization"], "fake-offline-jwt")
        self.assertEqual(options["headers"]["Referer"], "https://gf2-bbs.exiliumgf.com/")
        self.assertEqual(options["headers"]["Content-Type"], "application/json")
        self.p._get_task_list.assert_awaited_once()

    async def test_explicit_reward(self):
        out, _ = await self.command("/gf2", FakeResponse(200, {
            "Code": 0, "data": {"get_item_name": "示例道具", "get_item_count": 10},
        }))
        self.assertIn("示例道具×10", out[0])

    async def test_unverified_already_signed_message_does_not_continue(self):
        # Illustrative fixture only, not an observed service response.
        out, _ = await self.command("/gf2", FakeResponse(200, {"Code": 12345, "Message": "今日已签到。"}))
        self.assertEqual("签到失败：未能确认本次签到结果", out[0])
        self.assertNotIn("今天已经签到过了", out[0])
        self.assert_stopped()

    async def test_old_404_text_is_not_json_and_skips_all_side_effects(self):
        response = FakeResponse(404, {"Code": 0}, content_type="text/plain")
        out, _ = await self.command("/gf2", response)
        self.assertEqual("签到失败：签到接口暂时不可用", out[0])
        self.assertNotIn("已经签到", out[0])
        response.json.assert_not_awaited()
        self.assert_stopped()

    async def test_json_list_is_not_success(self):
        out, _ = await self.command("/gf2", FakeResponse(200, [{"Code": 0}]))
        self.assertIn("签到失败", out[0])
        self.assert_stopped()

    async def test_http_200_bad_content_type_is_not_success(self):
        response = FakeResponse(200, None, "text/plain")
        response.json.side_effect = aiohttp.ContentTypeError(None, (), message="not JSON")
        out, _ = await self.command("/gf2", response)
        self.assertIn("签到失败", out[0])
        self.assert_stopped()

    async def test_nonzero_ambiguous_or_missing_business_code_is_not_already(self):
        for payload in (
            {"Code": 12345, "Message": "未签到"},
            {"Code": 12345, "Message": "查询已签到状态失败"},
            {"Message": "今日已签到"},
            {"Code": False},
        ):
            with self.subTest(payload=payload):
                out, _ = await self.command("/gf2", FakeResponse(200, payload))
                self.assertIn("签到失败", out[0])
                self.assert_stopped()

    async def test_manual_checkin_does_not_trigger_other_tasks(self):
        out, _ = await self.command("/gf2 签到", FakeResponse(200, {"Code": 0, "data": None}))
        self.assertEqual(out, ["签到成功"])
        self.assert_stopped()



    async def test_verified_repeat_manual_reports_already_without_actions(self):
        out, _ = await self.command("/gf2 签到", FakeResponse(200, {
            "Code": 30010, "Message": "今日已签到", "data": None,
        }))
        self.assertEqual(out, ["今日已签到"])
        self.assert_stopped()

    async def test_verified_repeat_daily_exchanges_two_configured_batches(self):
        self.p.config["exchange_1"] = True
        self.p._get_exchange_list.return_value = [{
            "exchange_id": 1, "cycle": "day", "use_score": 30,
            "max_exchange_count": 2, "exchange_count": 0,
            "item_name": "情报拼图", "item_count": 10,
        }]
        self.p._get_user_info.return_value = {"score": 100}
        self.p._exchange_item = AsyncMock(return_value=(True, "兑换成功"))
        with patch.object(plugin.asyncio, "sleep", new=AsyncMock()):
            out, _ = await self.command("/gf2", FakeResponse(200, {
                "Code": 30010, "Message": "今日已签到", "data": None,
            }))
        self.assertIn("今日已签到", out[0])
        self.assertNotIn("签到成功", out[0])
        self.assertEqual(out[0].count("成功兑换『情报拼图×10』"), 2)
        self.assertEqual([c.args[-1] for c in self.p._exchange_item.await_args_list], [1, 1])
        self.p._get_task_list.assert_awaited_once()


    async def test_busy_account_rejects_duplicates_and_unlocks_on_cancel(self):
        entered = asyncio.Event()
        hold = asyncio.Event()

        async def wait_for_task_list(*args):
            entered.set()
            await hold.wait()
            return {}

        self.p._get_task_list.side_effect = wait_for_task_list
        reply = FakeResponse(200, {"Code": 30010})
        first = asyncio.create_task(self.command("/gf2", reply))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            duplicate, session = await self.command("/gf2", reply)
            manual, manual_session = await self.command("/gf2 兑换 1", reply)
            self.assertEqual(duplicate, ["该账号已有少前 2 任务正在运行"])
            self.assertEqual(manual, duplicate)
            self.assertFalse(session.calls or manual_session.calls)
            self.p._login.assert_awaited_once()
        finally:
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
        out, _ = await self.command("/gf2 签到", reply)
        self.assertEqual(out, ["今日已签到"])

    async def test_exchange_error_preserves_json_reason_without_success(self):
        for status, data, expected in (
            (409, {"Code": 30001, "Message": "今日兑换次数已用完"}, "今日兑换次数已用完"),
            (400, {"message": "参数错误"}, "参数错误"),
            (503, {"Code": 0, "Message": "兑换成功"}, "请求失败"),
        ):
            with self.subTest(status=status, data=data):
                result = await plugin.GF2DailyPlugin._exchange_item(self.p, FakeSession(FakeResponse(status, data)), "fake", 1)
                self.assertEqual(result, (False, expected))

    async def test_exchange_non_json_http_error_falls_back(self):
        response = FakeResponse(502, None, "text/plain")
        response.json.side_effect = aiohttp.ContentTypeError(None, (), message="not JSON")
        self.assertEqual(await plugin.GF2DailyPlugin._exchange_item(self.p, FakeSession(response), "fake", 1),
                         (False, "请求失败"))

    async def test_signin_http_error_cannot_use_repeat_code(self):
        response = FakeResponse(409, {"Code": 30010, "Message": "今日已签到"})
        out, _ = await self.command("/gf2", response)
        self.assertEqual(out, ["签到失败：签到接口暂时不可用"])
        response.json.assert_not_awaited()
        self.assert_stopped()

if __name__ == "__main__":
    unittest.main()
