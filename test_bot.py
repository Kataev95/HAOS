import asyncio
import time
import unittest
from unittest.mock import patch

from bot import Membership, NICK, RANDOM, ROOM, RoomBot
from relay import delivery_plan, nickname, rich_post, unpack, utf16
from telegram import APIError, Skipped, Telegram


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.mid = 100
        self.room_gate = asyncio.Event()
        self.room_gate.set()
        self.rich_error = None

    async def call(self, method, *, guard=None, **data):
        if guard:
            await self.room_gate.wait()
            if not guard():
                raise Skipped()
        self.calls.append((method, data))
        if method == "sendRichMessage" and self.rich_error is not None:
            raise APIError(self.rich_error)
        if method == "sendMediaGroup":
            result = []
            for _ in data["media"]:
                self.mid += 1
                result.append({"message_id": self.mid})
            return result
        self.mid += 1
        return {"message_id": self.mid}


class RelayTests(unittest.TestCase):
    def test_text_rebuilt_with_utf16_offsets_and_no_identity_entities(self):
        message = {
            "message_id": 7, "text": "🙂привет",
            "from": {"id": 123, "username": "real"},
            "forward_origin": {"sender_user": {"id": 456}},
            "entities": [
                {"type": "italic", "offset": 2, "length": 6},
                {"type": "text_mention", "offset": 2, "length": 6, "user": {"id": 456}},
                {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "123"},
            ],
        }
        [(method, payload)] = delivery_plan("Сова", [unpack(message)])
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["text"], "Ник: Сова\n🙂привет")
        self.assertEqual(payload["entities"], [
            {"type": "bold", "offset": utf16("Ник: "), "length": 4},
            {"type": "italic", "offset": utf16("Ник: Сова\n🙂"), "length": 6},
        ])
        self.assertNotIn("real", repr(payload))
        self.assertNotIn("456", repr(payload))

    def test_rich_post_marked_heading_bold_body_and_spoiler(self):
        body = "🙂<b>\nсекрет"
        offset = utf16("🙂<b>\n")
        part = unpack({
            "message_id": 7, "text": body,
            "entities": [
                {"type": "spoiler", "offset": offset, "length": 6},
                {"type": "italic", "offset": offset, "length": 6},
                {"type": "text_mention", "offset": offset, "length": 6, "user": {"id": 456}},
            ],
        })
        self.assertEqual(rich_post("Сова", part), {"blocks": [
            {"type": "heading", "size": 3, "text": ["Ник: ", {"type": "marked", "text": "Сова"}]},
            {"type": "paragraph", "text": {"type": "bold", "text": [
                "🙂<b>\n", {"type": "spoiler", "text": {"type": "italic", "text": "секрет"}},
            ]}},
        ]})

    def test_rich_post_preserves_quote_and_code_block(self):
        part = unpack({
            "message_id": 8, "text": "Цитата\nprint(1)",
            "entities": [
                {"type": "expandable_blockquote", "offset": 0, "length": 7},
                {"type": "pre", "offset": 7, "length": 8, "language": "python"},
            ],
        })
        _, quote, pre = rich_post("Сова", part)["blocks"]
        self.assertEqual(quote, {"type": "expandable_blockquote", "blocks": [
            {"type": "paragraph", "text": {"type": "bold", "text": "Цитата\n"}},
        ]})
        self.assertEqual(pre, {"type": "pre", "language": "python", "text": "print(1)"})

    def test_media_and_full_caption(self):
        caption = "я" * 1024
        for field, method in [
            ("video", "sendVideo"), ("audio", "sendAudio"), ("document", "sendDocument"),
            ("voice", "sendVoice"), ("animation", "sendAnimation"), ("sticker", "sendSticker"),
            ("video_note", "sendVideoNote"), ("live_photo", "sendLivePhoto"), ("photo", "sendPhoto"),
        ]:
            with self.subTest(field=field):
                media = [{"file_id": "id"}] if field == "photo" else {"file_id": "id"}
                if field == "live_photo":
                    media["photo"] = [{"file_id": "still"}]
                part = unpack({"message_id": 1, field: media, "caption": caption})
                head, body = delivery_plan("Сова", [part])
                self.assertEqual(head[1]["text"], "Ник: Сова")
                self.assertEqual(body[0], method)
                self.assertEqual(body[1][field], "id")
                if field not in {"sticker", "video_note"}:
                    self.assertEqual(body[1]["caption"], caption)

    def test_live_photo_fallback_only_for_missing_still(self):
        part = unpack({"message_id": 9, "live_photo": {"file_id": "video"}, "caption": "Дождь"})
        [(method, fields)] = delivery_plan("Туча", [part])
        self.assertEqual(method, "copyMessage")
        self.assertEqual(fields["message_id"], 9)
        self.assertEqual(fields["caption"], "Ник: Туча\nДождь")

    def test_sticker_and_protected_or_contacts(self):
        sticker = unpack({"message_id": 2, "sticker": {"file_id": "cat", "type": "regular"}})
        self.assertEqual([item[0] for item in delivery_plan("Сова", [sticker])], ["sendMessage", "sendSticker"])
        self.assertIsNone(unpack({"message_id": 3, "text": "private", "has_protected_content": True}))
        self.assertIsNone(unpack({"message_id": 4, "contact": {"phone_number": "123"}}))

    def test_nick_invalid_and_normalized(self):
        self.assertEqual(nickname("  Кот   7 "), "Кот 7")
        for value in ["@real", "админ", "П\nП", "a", "<b>x</b>"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                nickname(value)


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Membership(":memory:")
        self.api = FakeTelegram()
        self.bot = RoomBot(self.api, self.db, "room_test_bot")

    async def asyncTearDown(self):
        await self.bot.close()
        self.db.db.close()

    def message(self, uid, mid, **fields):
        self.bot.handle({"message": {
            "chat": {"type": "private", "id": uid}, "from": {"id": uid, "username": f"real{uid}"},
            "message_id": mid, "date": int(time.time()), **fields,
        }})

    def activate(self, uid, name):
        self.db.set_nick(uid, name)
        self.db.set_active(uid, True)

    async def settle(self):
        await asyncio.wait_for(self.bot.queue.join(), 1)
        if self.bot.tasks:
            await asyncio.wait_for(asyncio.gather(*self.bot.tasks), 1)

    @staticmethod
    def simple_body(data):
        if blocks := data.get("rich_message", {}).get("blocks"):
            return blocks[1]["text"]["text"]
        return data.get("text", "")

    async def test_join_by_button_nick_and_rename_never_broadcast_input(self):
        self.activate(2, "Сонная Сова")
        with patch("bot.random_nick_candidates", return_value=iter(["сонная сова", "Лунная Рысь"])):
            self.bot.handle({"callback_query": {
                "id": "request", "from": {"id": 1}, "message": {"chat": {"id": 1, "type": "private"}},
                "data": "join",
            }})
        self.assertEqual(self.db.get(1).nick, "Лунная Рысь")
        self.assertTrue(self.db.get(1).active)
        self.assertIsNone(self.db.prompt(1))
        self.message(1, 1, text="/nick")
        self.message(1, 2, text="сонная сова")
        self.assertEqual(self.db.get(1).nick, "Лунная Рысь")  # unique, case insensitive
        self.message(1, 3, text="/nick@room_test_bot Кот")
        self.message(1, 4, text="Первый пост")
        await self.settle()
        [(method, payload)] = [(method, data) for method, data in self.api.calls if data.get("chat_id") == 2]
        self.assertEqual(method, "sendRichMessage")
        self.assertEqual(self.simple_body(payload), "Первый пост")
        self.assertEqual(payload["rich_message"]["blocks"][0]["text"], ["Ник: ", {"type": "marked", "text": "Кот"}])
        notices = [data for method, data in self.api.calls if method == "sendMessage" and data.get("chat_id") == 1]
        self.assertIn("Добро пожаловать в Хаос. Ты внутри.", notices[0]["text"])
        self.assertEqual(notices[0]["reply_markup"]["keyboard"][0][1]["text"], ROOM)

    async def test_rejoin_preserves_nick_and_random_command_rerolls(self):
        self.activate(1, "Рысь")
        self.message(1, 1, text="/leave")
        self.message(1, 2, text="/nick")
        self.message(1, 3, text="/join")
        self.assertEqual(self.db.get(1).nick, "Рысь")
        self.assertTrue(self.db.get(1).active)
        self.assertIsNone(self.db.prompt(1))
        epoch = self.db.get(1).epoch
        with patch("bot.random_nick_candidates", return_value=iter(["РЫСЬ", "Ночная Лиса"])):
            self.message(1, 4, text=RANDOM)
        self.assertEqual(self.db.get(1).nick, "Ночная Лиса")
        self.assertTrue(self.db.get(1).active)
        self.assertEqual(self.db.get(1).epoch, epoch)
        await self.settle()
        self.assertEqual(self.api.calls[-1][1]["reply_markup"]["keyboard"][1],
                         [{"text": NICK}, {"text": RANDOM}])

    async def test_random_inline_button_never_broadcasts_or_changes_membership(self):
        self.activate(1, "Рысь")
        self.activate(2, "Сова")
        with patch("bot.random_nick_candidates", return_value=iter(["Снежная Лиса"])):
            self.bot.handle({"callback_query": {
                "id": "request", "from": {"id": 1}, "message": {"chat": {"id": 1, "type": "private"}},
                "data": "random",
            }})
        await self.settle()
        self.assertEqual(self.db.get(1).nick, "Снежная Лиса")
        self.assertTrue(self.db.get(1).active)
        self.assertEqual([method for method, _ in self.api.calls], ["answerCallbackQuery", "sendMessage"])
        self.assertEqual(self.api.calls[1][1]["chat_id"], 1)

    async def test_full_room_does_not_assign_first_nick(self):
        self.bot.capacity = 2
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.message(3, 1, text="/join")
        self.assertIsNone(self.db.get(3))
        await self.settle()

    async def test_leave_and_rejoin_does_not_deliver_queued_old_post(self):
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.activate(3, "Кот")
        self.api.room_gate.clear()
        self.message(1, 1, text="Старое")
        await asyncio.sleep(0)
        self.message(2, 1, text="/leave")
        self.assertFalse(self.db.get(2).active)
        self.message(2, 2, text="/join")
        self.assertTrue(self.db.get(2).active)
        self.api.room_gate.set()
        await self.settle()
        self.assertFalse(any(data.get("chat_id") == 2 and "Старое" in self.simple_body(data)
                             for _, data in self.api.calls))
        self.assertTrue(any(data.get("chat_id") == 3 and "Старое" in self.simple_body(data)
                            for _, data in self.api.calls))
        self.bot.recent.clear()
        self.message(1, 2, text="Новое")
        await self.settle()
        self.assertTrue(any(data.get("chat_id") == 2 and "Новое" in self.simple_body(data)
                            for _, data in self.api.calls))

    async def test_album_stays_grouped_and_joined_late_gets_nothing(self):
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.message(1, 1, photo=[{"file_id": "p1"}], caption="Первый", media_group_id="batch")
        self.activate(3, "Кот")
        self.message(1, 2, video={"file_id": "v2"}, caption="Второй", media_group_id="batch")
        self.bot._flush_album(1)
        await self.settle()
        [(method, data)] = self.api.calls
        self.assertEqual(method, "sendMediaGroup")
        self.assertEqual(data["chat_id"], 2)
        self.assertEqual([item["media"] for item in data["media"]], ["p1", "v2"])
        self.assertEqual(data["media"][0]["caption"], "Ник: Сова\nПервый")
        self.assertEqual(data["media"][1]["caption"], "Второй")

    async def test_replies_point_to_local_copies(self):
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.activate(3, "Кот")
        self.message(1, 23, text="Привет")
        await self.settle()
        second_copy = self.bot.replies.anchor((1, 23), 2)
        third_copy = self.bot.replies.anchor((1, 23), 3)
        self.api.calls.clear()
        self.message(2, 42, text="Привет!", reply_to_message={"message_id": second_copy})
        await self.settle()
        mapped = {data["chat_id"]: data["reply_parameters"]["message_id"] for _, data in self.api.calls}
        self.assertEqual(mapped, {1: 23, 3: third_copy})

    async def test_room_rich_fallback(self):
        self.api.rich_error = 400
        self.message(1, 1, text="/start")
        await self.settle()
        self.assertEqual([method for method, _ in self.api.calls], ["sendRichMessage", "sendMessage"])
        html = self.api.calls[0][1]["rich_message"]["html"]
        self.assertIn("<h2>🟢 Добро пожаловать в Хаос</h2>", html)
        self.assertIn("<details><summary>Как выжить в Хаосе</summary>", html)
        welcome = "Ты на самом дне Телеграма. Выбирай себе ник и заходи скорее."
        self.assertIn(welcome, html)
        plain = self.api.calls[1][1]["text"]
        self.assertTrue(plain.startswith("🟢 Добро пожаловать в Хаос"))
        self.assertIn(welcome, plain)
        self.assertIn("Двери открыты · в Хаосе: 0", plain)
        buttons = self.api.calls[1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], "join")
        self.assertEqual([item["callback_data"] for item in buttons[1]], ["nick", "random"])

    async def test_room_card_shows_membership_count_not_telegram_online_status(self):
        self.activate(1, "Рысь")
        self.activate(2, "Сова")
        self.db.set_nick(3, "Лиса")
        self.bot.capacity = 2
        self.message(3, 1, text="/room")
        await self.settle()
        [(method, payload)] = self.api.calls
        self.assertEqual(method, "sendRichMessage")
        html = payload["rich_message"]["html"]
        self.assertIn("<b>Мест нет</b> · в Хаосе: 2", html)
        self.assertIn("Ты снаружи · рассылка выключена", html)
        self.assertIn("вернуться под своим ником", html)

    async def test_old_room_keyboard_still_opens_branded_card(self):
        self.activate(1, "Рысь")
        self.message(1, 1, text="👥 Комната")
        await self.settle()
        [(method, payload)] = self.api.calls
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("<h2>🟢 Хаос</h2>", payload["rich_message"]["html"])

    async def test_post_rich_rejection_uses_regular_and_records_its_reply_anchor(self):
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.api.rich_error = 400
        self.message(1, 23, text="Привет")
        await self.settle()
        self.assertEqual([method for method, _ in self.api.calls], ["sendRichMessage", "sendMessage"])
        self.assertEqual(self.api.calls[1][1]["text"], "Ник: Сова\nПривет")
        self.assertEqual(self.bot.replies.anchor((1, 23), 2), 101)

    async def test_ambiguous_network_failure_does_not_duplicate_post(self):
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.api.rich_error = 0
        self.message(1, 23, text="Привет")
        with patch("builtins.print"):
            await self.settle()
        self.assertEqual([method for method, _ in self.api.calls], ["sendRichMessage"])

    async def test_rich_setting_off_keeps_native_text_path(self):
        self.activate(1, "Сова")
        self.activate(2, "Рысь")
        self.bot.rich = False
        self.message(1, 23, text="Привет")
        await self.settle()
        self.assertEqual([method for method, _ in self.api.calls], ["sendMessage"])

    async def test_kicked_does_not_auto_rejoin(self):
        self.activate(1, "Сова")
        for status in ("kicked", "member"):
            self.bot.handle({"my_chat_member": {"chat": {"id": 1, "type": "private"},
                                                "new_chat_member": {"status": status}}})
        self.assertFalse(self.db.get(1).active)

    async def test_stale_guard_never_makes_wire_request(self):
        api = Telegram("42:fixture")
        api._request = lambda *_: self.fail("guard was false but transport was called")
        with self.assertRaises(Skipped):
            await api.call("sendMessage", guard=lambda: False, chat_id=1, text="скрыто")


if __name__ == "__main__":
    unittest.main()
