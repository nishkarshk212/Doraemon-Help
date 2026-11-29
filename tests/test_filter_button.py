import unittest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from moderation.filter import (
    extract_trigger_and_reply,
    set_filter,
    filter_reply_handler,
)
from core.config import parse_markdown_buttons, build_colored_keyboard


class TestFilterButton(unittest.TestCase):
    def test_extract_trigger_and_reply(self):
        cmd = "/filter hi [#g Claim your Gift | https://t.me/addlist/VpBZh1G4QRdlMzE1]"
        trigger, reply = extract_trigger_and_reply(cmd)
        self.assertEqual(trigger, "hi")
        self.assertEqual(reply, "[#g Claim your Gift | https://t.me/addlist/VpBZh1G4QRdlMzE1]")

        cmd2 = "/filter hi Hello! [#g Claim your Gift | https://t.me/addlist/VpBZh1G4QRdlMzE1]"
        trigger2, reply2 = extract_trigger_and_reply(cmd2)
        self.assertEqual(trigger2, "hi")
        self.assertEqual(reply2, "Hello! [#g Claim your Gift | https://t.me/addlist/VpBZh1G4QRdlMzE1]")

    def test_button_parsing(self):
        text = "[#g Claim your Gift | https://t.me/addlist/VpBZh1G4QRdlMzE1]"
        clean, buttons = parse_markdown_buttons(text)
        self.assertEqual(clean, "")
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0][0]["text"], "Claim your Gift")
        self.assertEqual(buttons[0][0]["url"], "https://t.me/addlist/VpBZh1G4QRdlMzE1")
        self.assertEqual(buttons[0][0]["color"], "green")

    def test_set_filter_and_reply_flow(self):
        async def run_async():
            # 1. Test set_filter with only button (clean_text is empty)
            update = MagicMock()
            update.effective_chat.id = -1001234567890
            update.effective_user.id = 11111
            update.message.text = "/filter hi [#g Claim your Gift | https://t.me/addlist/VpBZh1G4QRdlMzE1]"
            update.message.reply_to_message = None
            update.message.reply_text = AsyncMock()

            context = MagicMock()

            with patch("moderation.filter.can_user_ban", new=AsyncMock(return_value=(True, None))), \
                 patch("moderation.filter.add_chat_filter") as mock_add_filter:
                await set_filter(update, context)

                mock_add_filter.assert_called_once()
                args = mock_add_filter.call_args[0]
                chat_id, trigger, content_data = args
                self.assertEqual(chat_id, -1001234567890)
                self.assertEqual(trigger, "hi")
                self.assertEqual(content_data["type"], "text")
                # When no text is provided, content should be \u200b so Telegram doesn't reject empty text
                self.assertEqual(content_data["content"], "\u200b")
                self.assertEqual(len(content_data["buttons"]), 1)
                self.assertEqual(content_data["buttons"][0][0]["text"], "Claim your Gift")

            # 2. Test filter_reply_handler when user says "hi"
            msg_update = MagicMock()
            msg_update.effective_chat.id = -1001234567890
            msg_update.message.text = "hi"
            msg_update.message.caption = None
            msg_update.message.reply_text = AsyncMock()

            stored_filters = {
                "hi": content_data
            }

            with patch("moderation.filter.get_chat_filters", return_value=stored_filters):
                await filter_reply_handler(msg_update, context)
                msg_update.message.reply_text.assert_called_once()
                call_args, call_kwargs = msg_update.message.reply_text.call_args
                # Should send \u200b and reply_markup
                self.assertEqual(call_args[0], "\u200b")
                self.assertIsNotNone(call_kwargs.get("reply_markup"))

        asyncio.run(run_async())


if __name__ == "__main__":
    unittest.main()
