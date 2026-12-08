import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import BadRequest

from core.config import OWNER_ID
from features.userlist import (
    _extract_group_users,
    _fetch_bot_groups,
    _render_group_users_view,
    _render_groups_view,
    userlist_callback,
    userlist_command,
)


class _FakeCol:
    def __init__(self, docs):
        self._docs = docs

    def find(self, query=None, projection=None):
        return list(self._docs)

    def distinct(self, field):
        return list({d[field] for d in self._docs if field in d})


class TestUserListFeature(unittest.TestCase):
    def test_owner_only_guard(self):
        async def run():
            update = MagicMock()
            update.effective_user.id = OWNER_ID + 123
            update.message.reply_text = AsyncMock()
            context = MagicMock()
            context.bot_data = {}

            await userlist_command(update, context)
            update.message.reply_text.assert_called_once()
            self.assertIn("bot owner", update.message.reply_text.call_args[0][0].lower())

            cb_update = MagicMock()
            cb_update.callback_query.from_user.id = OWNER_ID + 123
            cb_update.callback_query.answer = AsyncMock()
            await userlist_callback(cb_update, context)
            cb_update.callback_query.answer.assert_called_once()
            self.assertTrue(cb_update.callback_query.answer.call_args.kwargs.get("show_alert"))

        asyncio.run(run())

    def test_group_list_buttons_and_pagination(self):
        groups = [
            {"chat_id": -1001000 + i, "title": f"Test Group {i}", "member_count": 50 - i}
            for i in range(10)
        ]
        text, kb = _render_groups_view(groups, page=0)
        self.assertIn("Total Active Groups:</b> <code>10</code>", text)
        # 8 group buttons + pagination row + footer row = 10 rows
        self.assertEqual(len(kb.inline_keyboard), 10)
        first_btn = kb.inline_keyboard[0][0]
        self.assertIn("Test Group 0", first_btn.text)
        self.assertEqual(first_btn.callback_data, "ul_grp:-1001000:0")

        text_p2, kb_p2 = _render_groups_view(groups, page=1)
        self.assertIn("Page:</b> <code>2/2</code>", text_p2)
        # 2 group buttons + pagination row + footer row = 4 rows
        self.assertEqual(len(kb_p2.inline_keyboard), 4)

    def test_fetch_bot_groups_filters_inactive(self):
        async def run():
            context = MagicMock()
            context.bot_data = {}
            context.bot.id = 999999

            async def fake_get_chat(cid):
                if cid == -100111:
                    return SimpleNamespace(id=-100111, title="Active Supergroup", username="activegrp", type="supergroup")
                if cid == -100222:
                    return SimpleNamespace(id=-100222, title="Kicked Group", username=None, type="supergroup")
                raise BadRequest("Chat not found")

            async def fake_get_member(cid, uid):
                if cid == -100111:
                    return SimpleNamespace(status="administrator")
                return SimpleNamespace(status="left")

            context.bot.get_chat = AsyncMock(side_effect=fake_get_chat)
            context.bot.get_chat_member = AsyncMock(side_effect=fake_get_member)
            context.bot.get_chat_member_count = AsyncMock(return_value=42)

            with patch("features.userlist.get_all_chats", return_value=[{"chat_id": "-100111"}, {"chat_id": "-100222"}, {"chat_id": "12345"}]), \
                 patch("features.userlist.get_collection", return_value=None):
                groups = await _fetch_bot_groups(context, force_refresh=True)

            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["chat_id"], -100111)
            self.assertEqual(groups[0]["title"], "Active Supergroup")
            self.assertEqual(groups[0]["member_count"], 42)

        asyncio.run(run())

    def test_extract_group_users_merges_telethon_admins_and_db(self):
        async def run():
            context = MagicMock()
            context.bot_data = {}
            context.bot.get_chat = AsyncMock(
                return_value=SimpleNamespace(id=-100555, title="Titanic World", username="titanicworld")
            )
            context.bot.get_chat_member_count = AsyncMock(return_value=3)

            admin_user = SimpleNamespace(
                id=101, first_name="Owner", last_name="Boss", username="ownerboss", is_bot=False, is_premium=True
            )
            context.bot.get_chat_administrators = AsyncMock(
                return_value=[SimpleNamespace(status="creator", user=admin_user)]
            )

            tele_participants = [
                SimpleNamespace(id=101, first_name="Owner", last_name="Boss", username="ownerboss", bot=False, premium=True, participant=None),
                SimpleNamespace(id=202, first_name="Alice", last_name="", username="alice_tg", bot=False, premium=False, participant=None),
                SimpleNamespace(id=303, first_name="NoUname", last_name="User", username=None, bot=False, premium=False, participant=None),
            ]

            class _FakeTele:
                def is_connected(self):
                    return True

                async def get_entity(self, target):
                    return SimpleNamespace(id=555)

                async def iter_participants(self, entity, limit=2000):
                    for p in tele_participants:
                        yield p

            db_map = {
                "group_users": _FakeCol([
                    {"chat_id": -100555, "user_id": 404, "first_name": "DbUser", "last_name": "", "username": "db_user", "is_bot": False}
                ]),
                "chat_rankings": _FakeCol([]),
                "recent_user_messages": _FakeCol([]),
                "users": _FakeCol([]),
            }

            import managers.settings_manager_mongo  # noqa: F401
            import features.voice_chat  # noqa: F401
            with patch("features.voice_chat.telethon_client", _FakeTele()), \
                 patch("features.userlist.get_collection", side_effect=lambda name: db_map.get(name)):
                data = await _extract_group_users(context, -100555, force_refresh=True)

            users = data["users"]
            self.assertEqual([u["user_id"] for u in users], [101, 202, 404, 303])
            self.assertEqual(users[0]["role"], "creator")

            text, kb = _render_group_users_view(data, page=0)
            self.assertIn("101", text)
            self.assertIn("303", text)
            self.assertIn("404", text)

            # Check profile URLs on buttons
            btn_owner = kb.inline_keyboard[0][0]
            btn_nouname = kb.inline_keyboard[3][0]
            self.assertEqual(btn_owner.url, "https://t.me/ownerboss")
            self.assertEqual(btn_nouname.url, "tg://user?id=303")

        asyncio.run(run())

    def test_privacy_fallback_and_export(self):
        async def run():
            context = MagicMock()
            context.bot_data = {
                "userlist_members_cache": {
                    -100777: {
                        "ts": 9999999999.0,
                        "chat_id": -100777,
                        "title": "Privacy Group",
                        "member_count": 1,
                        "source": "Admins",
                        "users": [
                            {"user_id": 888, "first_name": "Hidden", "last_name": "", "username": None, "is_bot": False, "role": "member"}
                        ],
                    }
                }
            }
            context.bot.send_document = AsyncMock()

            # Simulate BadRequest Button_user_privacy_restricted on first edit, succeeding on fallback
            edit_mock = AsyncMock(side_effect=[BadRequest("Button_user_privacy_restricted"), None])
            cb_update = MagicMock()
            cb_update.callback_query.from_user.id = OWNER_ID
            cb_update.callback_query.data = "ul_grp:-100777:0"
            cb_update.callback_query.answer = AsyncMock()
            cb_update.callback_query.edit_message_text = edit_mock

            await userlist_callback(cb_update, context)
            self.assertEqual(edit_mock.call_count, 2)
            fallback_kb = edit_mock.call_args_list[1].kwargs["reply_markup"]
            self.assertEqual(fallback_kb.inline_keyboard[0][0].callback_data, "ul_usr:-100777:888:0")

            # Export test
            exp_update = MagicMock()
            exp_update.callback_query.from_user.id = OWNER_ID
            exp_update.callback_query.data = "ul_exp:-100777"
            exp_update.callback_query.message.chat_id = OWNER_ID
            exp_update.callback_query.answer = AsyncMock()

            await userlist_callback(exp_update, context)
            context.bot.send_document.assert_called_once()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
