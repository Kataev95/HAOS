"""Хаос — анонимная комната в личке Telegram. Python 3.11+."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from html import escape
import os
from pathlib import Path
from random import choice, randint
import re
import sqlite3
import time

from relay import delivery_plan, nickname, rich_post, unpack
from telegram import APIError, Skipped, Telegram


ENTER, LEAVE, NICK, ROOM = "🚪 Войти", "⏸ Выйти", "✏️ Сменить ник", "👥 Хаос"
RANDOM = "🎲 Случайный ник"
ROOM_TITLE = "🟢 Хаос"
WELCOME_TITLE = "🟢 Добро пожаловать в Хаос"
WELCOME = "Ты на самом дне Телеграма. Выбирай себе ник и заходи скорее."
WELCOME_HINT = "Не хочешь придумывать? Жми «Войти» — Хаос сам подкинет ник."
SHORTCUTS = {ENTER: "join", LEAVE: "leave", NICK: "nick", ROOM: "room", "👥 Комната": "room", RANDOM: "random"}
COMMANDS = {
    "start": "Добро пожаловать в Хаос", "room": "Статус и правила Хаоса", "join": "Зайти в Хаос",
    "leave": "Выйти из Хаоса и отключить рассылку", "nick": "Задать или сменить ник",
    "random": "Получить новый случайный ник",
    "cancel": "Отменить ввод ника", "help": "Как это работает",
}
COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]+))?(?:\s+(.*))?$", re.S)
NICK_ADJECTIVES = (
    "Лунная", "Сонная", "Шустрая", "Хитрая", "Рыжая", "Лесная", "Ночная", "Тихая",
    "Пёстрая", "Дикая", "Смелая", "Горная", "Морская", "Белая", "Серая", "Снежная",
    "Шальная", "Теневая", "Подвальная", "Бродячая",
)
NICK_ANIMALS = (
    "Сова", "Рысь", "Лиса", "Выдра", "Куница", "Ласка", "Галка", "Сойка",
    "Белка", "Панда", "Ворона", "Чайка", "Утка", "Норка", "Сорока", "Зебра",
)


def random_nick_candidates():
    for _ in range(8):
        yield f"{choice(NICK_ADJECTIVES)} {choice(NICK_ANIMALS)}"
    for _ in range(16):
        yield f"{choice(NICK_ANIMALS)} {randint(1000, 999999)}"


@dataclass(frozen=True)
class Member:
    nick: str
    active: bool
    epoch: int


class Membership:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS member(
                uid INTEGER PRIMARY KEY, nick TEXT NOT NULL, nick_key TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 0, epoch INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.db.execute("CREATE INDEX IF NOT EXISTS member_active ON member(active)")
        self.db.execute("CREATE TABLE IF NOT EXISTS nick_prompt(uid INTEGER PRIMARY KEY, then_join INTEGER NOT NULL)")
        self.db.commit()

    def get(self, uid):
        row = self.db.execute("SELECT nick, active, epoch FROM member WHERE uid=?", (uid,)).fetchone()
        return Member(row[0], bool(row[1]), row[2]) if row else None

    def set_nick(self, uid, nick):
        with self.db:
            self.db.execute("""
                INSERT INTO member(uid, nick, nick_key) VALUES (?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET nick=excluded.nick, nick_key=excluded.nick_key
            """, (uid, nick, nick.casefold()))

    def set_active(self, uid, active):
        with self.db:
            self.db.execute("UPDATE member SET active=?, epoch=epoch+1 WHERE uid=? AND active<>?",
                            (active, uid, active))

    def active_count(self):
        return self.db.execute("SELECT COUNT(*) FROM member WHERE active=1").fetchone()[0]

    def audience(self, sender):
        return self.db.execute("SELECT uid, epoch FROM member WHERE active=1 AND uid<>?", (sender,)).fetchall()

    def prompt(self, uid):
        row = self.db.execute("SELECT then_join FROM nick_prompt WHERE uid=?", (uid,)).fetchone()
        return bool(row[0]) if row else None

    def ask(self, uid, join):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO nick_prompt(uid, then_join) VALUES (?, ?)", (uid, join))

    def cancel(self, uid):
        with self.db:
            self.db.execute("DELETE FROM nick_prompt WHERE uid=?", (uid,))


class ReplyIndex:
    def __init__(self, limit=500):
        self.limit = limit
        self.posts = OrderedDict()
        self.by_local = {}

    def record(self, post, chat, ids):
        if post not in self.posts:
            self.posts[post] = {}
        self.posts[post].setdefault(chat, []).extend(ids)
        for mid in ids:
            self.by_local[chat, mid] = post
        while len(self.posts) > self.limit:
            _, mapping = self.posts.popitem(last=False)
            for room_user, local_ids in mapping.items():
                for mid in local_ids:
                    self.by_local.pop((room_user, mid), None)

    def anchor(self, post, recipient):
        ids = self.posts.get(post, {}).get(recipient)
        return ids[-1] if ids else None


@dataclass(frozen=True)
class Post:
    key: tuple
    nick: str
    parts: tuple
    peers: tuple
    reply: tuple | None
    expires: float


class RoomBot:
    def __init__(self, api, membership, username, capacity=40, rich=True):
        self.api = api
        self.members = membership
        self.username = username.casefold()
        self.capacity = capacity
        self.rich = rich
        self.timers = {}
        self.recent = OrderedDict()
        self.queue = asyncio.Queue(maxsize=32)
        self.replies = ReplyIndex()
        self.tasks = set()
        self.worker = asyncio.create_task(self._run_deliveries())

    def _spawn(self, coro):
        if len(self.tasks) >= 160:
            coro.close()
            return
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self):
        for timer, _ in self.timers.values():
            timer.cancel()
        tasks = [self.worker, *self.tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _throttle(self, key, seconds):
        now = time.monotonic()
        if now - self.recent.get(key, -float("inf")) < seconds:
            return False
        self.recent[key] = now
        self.recent.move_to_end(key)
        if len(self.recent) > 4000:
            self.recent.popitem(last=False)
        return True

    def _keyboard(self, uid):
        member = self.members.get(uid)
        return {
            "keyboard": [[{"text": LEAVE if member and member.active else ENTER}, {"text": ROOM}],
                         [{"text": NICK}, {"text": RANDOM}]],
            "is_persistent": True, "resize_keyboard": True,
            "input_field_placeholder": "Напиши в Хаос…" if member and member.active else "На пороге Хаоса",
        }

    async def _notice(self, uid, text):
        try:
            await self.api.call("sendMessage", chat_id=uid, text=text,
                                reply_markup=self._keyboard(uid), disable_notification=True)
        except APIError as exc:
            if exc.code not in {400, 403, 429}:
                print(f"Служебное сообщение не доставлено ({exc.code}).", flush=True)

    async def _card(self, uid, start=False):
        member = self.members.get(uid)
        active = bool(member and member.active)
        count = self.members.active_count()
        title = WELCOME_TITLE if start or not active else ROOM_TITLE
        if not active:
            intro = [
                WELCOME,
                "Жми «Войти», чтобы вернуться под своим ником, или выбери новый." if member else WELCOME_HINT,
            ]
        else:
            intro = ["Ты уже в Хаосе. Осваивайся."] if start else []
        availability = "Двери открыты" if count < self.capacity else "Мест нет"
        occupancy = f"в Хаосе: {count}"
        status = "Ты внутри · реплики без звука" if active else "Ты снаружи · рассылка выключена"
        nick = member.nick if member else "пока без ника"
        markup = {"inline_keyboard": [
            [{"text": LEAVE if active else ENTER, "callback_data": "leave" if active else "join"}],
            [{"text": NICK, "callback_data": "nick"}, {"text": RANDOM, "callback_data": "random"}],
        ]}
        common = dict(chat_id=uid, reply_markup=markup, disable_notification=True)
        if self.rich:
            intro_html = "".join(f"<p>{line}</p>" for line in intro)
            html = (
                f"<h2>{title}</h2>{intro_html}"
                f"<p><b>{availability}</b> · {occupancy}<br>{status}<br>Твой ник: {escape(nick)}</p>"
                "<details><summary>Как выжить в Хаосе</summary>"
                "<p>Ни имён, ни анкет. Остальные видят только твой ник и то, что ты отправляешь. "
                "Ник меняется в любой момент. Чтобы подхватить разговор, ответь на реплику в Telegram.</p>"
                "<p>Вышел — Хаос замолкает. Вернёшься — пропущенное не догонит. "
                "Не трави других и не сливай чужие данные.</p></details>"
            )
            try:
                await self.api.call("sendRichMessage", rich_message={"html": html}, **common)
                return
            except APIError as exc:
                if exc.code not in {400, 404}:
                    return
        try:
            intro_text = "\n\n".join(intro) + "\n\n" if intro else ""
            await self.api.call("sendMessage", **common,
                                text=f"{title}\n\n{intro_text}{availability} · {occupancy}\n{status}\nТвой ник: {nick}\n\n"
                                     "Ни имён, ни анкет — только ник и то, что отправляешь. "
                                     "Вышел — Хаос замолкает. Пропущенное не догонит.")
        except APIError:
            pass

    async def _ack(self, query_id):
        try:
            await self.api.call("answerCallbackQuery", callback_query_id=query_id)
        except APIError:
            pass

    def _ask_nick(self, uid, join):
        self.members.ask(uid, join)
        self._spawn(self._notice(
            uid, "Под каким ником тебя узнают в Хаосе? Напиши его одним сообщением: 2–24 символа. "
                 "Твой ввод никто в комнате не увидит.\n"
                 "🎲 «Случайный ник» — если лень выбирать. /cancel — передумать.",
        ))

    def _set_nick(self, uid, value, join=False):
        try:
            nick = nickname(value)
            self.members.set_nick(uid, nick)
        except ValueError as exc:
            self._spawn(self._notice(uid, f"Этот ник не прошёл. {exc}"))
            return
        except sqlite3.IntegrityError:
            self._spawn(self._notice(uid, "Этот ник уже кто-то утащил. Придумай другой или брось кубик 🎲."))
            return
        self.members.cancel(uid)
        if join:
            self._join(uid)
        else:
            self._spawn(self._notice(uid, f"Теперь в Хаосе тебя знают как {nick}."))

    def _roll_nick(self, uid):
        previous = self.members.get(uid)
        for candidate in random_nick_candidates():
            if previous and candidate.casefold() == previous.nick.casefold():
                continue
            try:
                self.members.set_nick(uid, candidate)
            except sqlite3.IntegrityError:
                continue
            self.members.cancel(uid)
            return candidate
        self._spawn(self._notice(uid, "Кубик застрял: свободный ник не попался. Брось снова или задай свой через /nick."))
        return None

    def _join(self, uid):
        member = self.members.get(uid)
        if member and member.active:
            self._spawn(self._notice(uid, f"Ты уже в Хаосе, {member.nick}."))
            return
        if self.members.active_count() >= self.capacity:
            self._spawn(self._notice(uid, "Хаос забит под завязку. Попробуй зайти чуть позже."))
            return
        nick = member.nick if member else self._roll_nick(uid)
        if not nick:
            return
        self.members.cancel(uid)
        self.members.set_active(uid, True)
        intro = f"Твой ник: {nick}." if member else f"Хаос подкинул тебе ник: {nick}. Можешь выбрать свой."
        self._spawn(self._notice(uid, f"Добро пожаловать в Хаос. Ты внутри.\n\n{intro}\n\n"
                                      "Кидай реплику или медиа. Хочешь тишины — жми «Выйти»."))

    def _leave(self, uid):
        self.members.set_active(uid, False)
        self.members.cancel(uid)
        if uid in self.timers:
            timer, _ = self.timers.pop(uid)
            timer.cancel()

    def _command(self, uid, command, argument=""):
        if command in {"start", "room", "help"}:
            if self._throttle((uid, "menu"), 1):
                self._spawn(self._card(uid, start=command == "start"))
        elif command == "join":
            self._join(uid)
        elif command == "leave":
            self._leave(uid)
            self._spawn(self._notice(uid, "Ты вынырнул из Хаоса. Рассылка выключена, ник остаётся за тобой."))
        elif command == "nick":
            if argument:
                self._set_nick(uid, argument, bool(self.members.prompt(uid)))
            else:
                self._ask_nick(uid, join=bool(self.members.prompt(uid)))
        elif command == "random":
            join = self.members.prompt(uid)
            if nick := self._roll_nick(uid):
                if join:
                    self._join(uid)
                else:
                    self._spawn(self._notice(uid, f"🎲 Хаос бросил кубик. Твой новый ник: {nick}."))
        elif command == "cancel":
            self.members.cancel(uid)
            self._spawn(self._notice(uid, "Отбой. Ник не менялся."))

    def handle(self, update):
        if change := update.get("my_chat_member"):
            if change["chat"]["type"] == "private" and change["new_chat_member"]["status"] == "kicked":
                self._leave(change["chat"]["id"])
            return
        if query := update.get("callback_query"):
            message = query.get("message", {})
            user = query["from"]
            if message.get("chat", {}).get("type") == "private" and message["chat"]["id"] == user["id"]:
                self._spawn(self._ack(query["id"]))
                if query.get("data") in {"join", "leave", "nick", "random"}:
                    self._command(user["id"], query["data"])
            return
        message = update.get("message")
        if not message or message["chat"]["type"] != "private":
            return
        uid = message["chat"]["id"]
        if message.get("from", {}).get("id") != uid or message.get("from", {}).get("is_bot"):
            return
        text = message.get("text", "")
        # Forwarded commands are content, not controls.
        if "forward_origin" not in message and not message.get("has_protected_content"):
            if text in SHORTCUTS:
                self._command(uid, SHORTCUTS[text])
                return
            if match := COMMAND_RE.fullmatch(text):
                command, target, argument = match.groups()
                if not target or target.casefold() == self.username:
                    if command.lower() in COMMANDS:
                        self._command(uid, command.lower(), argument or "")
                        return
        prompt = self.members.prompt(uid)
        if prompt is not None:
            if text and "forward_origin" not in message:
                self._set_nick(uid, text, prompt)
            elif self._throttle((uid, "nick_hint"), 5):
                self._spawn(self._notice(uid, "Хаос ждёт ник обычным текстом. /cancel — передумать."))
            return
        member = self.members.get(uid)
        if not member or not member.active or message.get("date", 0) < time.time() - 90:
            return
        group = message.get("media_group_id")
        if uid in self.timers and self.timers[uid][1][0] != group:
            self._flush_album(uid)
        part = unpack(message)
        if not part:
            if self._throttle((uid, "unsupported"), 7):
                self._spawn(self._notice(uid, "Такое Хаос не пропускает. Можно отправить текст или обычные медиа."))
            return
        key = self.replies.by_local.get((uid, message.get("reply_to_message", {}).get("message_id")))
        if not group:
            self._publish(uid, member, [part], key)
        else:
            if uid in self.timers:
                timer, data = self.timers[uid]
                timer.cancel()
                if len(data[2]) < 10:
                    data[2].append(part)
            else:
                data = (group, member, [part], key, tuple(self.members.audience(uid)))
            self.timers[uid] = (asyncio.get_running_loop().call_later(0.7, self._flush_album, uid), data)

    def _flush_album(self, uid):
        if uid not in self.timers:
            return
        timer, (_, member, parts, key, peers) = self.timers.pop(uid)
        timer.cancel()
        current = self.members.get(uid)
        if current and current.active and current.epoch == member.epoch:
            self._publish(uid, member, sorted(parts, key=lambda part: part.id), key, peers)

    def _publish(self, uid, member, parts, reply, peers=None):
        if not self._throttle((uid, "post"), 0.9):
            if self._throttle((uid, "slow"), 6):
                self._spawn(self._notice(uid, "Притормози: последнее сообщение не ушло."))
            return
        if peers is None:
            peers = tuple(self.members.audience(uid))
        if not peers:
            if self._throttle((uid, "alone"), 20):
                self._spawn(self._notice(uid, "На дне пока никого, кроме тебя. Сообщение не ушло."))
            return
        key = (uid, parts[0].id)
        post = Post(key, member.nick, tuple(parts), peers, reply, time.monotonic() + 90)
        try:
            self.queue.put_nowait(post)
        except asyncio.QueueFull:
            if self._throttle((uid, "overload"), 6):
                self._spawn(self._notice(uid, "Даже Хаос перегружен. Последнее сообщение не ушло."))
            return
        self.replies.record(key, uid, [part.id for part in parts])

    async def _run_deliveries(self):
        while True:
            post = await self.queue.get()
            try:
                plan = delivery_plan(post.nick, post.parts)
                if self.rich and len(post.parts) == 1 and post.parts[0].type == "text":
                    if rich := rich_post(post.nick, post.parts[0]):
                        plan.insert(0, ("sendRichMessage", {"rich_message": rich}))
                await asyncio.gather(*(self._deliver(post, plan, uid, epoch) for uid, epoch in post.peers))
            finally:
                self.queue.task_done()

    async def _deliver(self, post, plan, uid, epoch):
        def guard():
            member = self.members.get(uid)
            return bool(member and member.active and member.epoch == epoch and time.monotonic() < post.expires)

        anchor = self.replies.anchor(post.reply, uid)
        for method, fields in plan:
            payload = {**fields, "chat_id": uid, "disable_notification": True}
            if method == "sendMessage":
                payload["link_preview_options"] = {"is_disabled": True}
            if method == "copyMessage":
                payload["from_chat_id"] = post.key[0]
            if anchor:
                payload["reply_parameters"] = {"message_id": anchor, "allow_sending_without_reply": True}
            try:
                result = await self.api.call(method, guard=guard, **payload)
            except Skipped:
                return
            except APIError as exc:
                if method == "sendRichMessage" and exc.code in {400, 404}:
                    continue  # An explicit rejection: try the native text without duplicating.
                if exc.code == 403 and guard():
                    self._leave(uid)
                elif exc.code != 403:
                    print(f"Ошибка доставки: {method} ({exc.code}).", flush=True)
                return
            ids = [item["message_id"] for item in result] if isinstance(result, list) else [result["message_id"]]
            self.replies.record(post.key, uid, ids)
            anchor = ids[-1]
            if method == "sendRichMessage":
                return


async def run(token, db_path, rich, capacity):
    api = Telegram(token)
    identity = await api.call("getMe")
    await api.call("setMyCommands", scope={"type": "all_private_chats"}, commands=[
        {"command": command, "description": label} for command, label in COMMANDS.items()
    ])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    members = Membership(db_path)
    bot = RoomBot(api, members, identity["username"], capacity, rich)
    offset = 0
    delay = 1
    print(f"Бот запущен: https://t.me/{identity['username']}", flush=True)
    try:
        while True:
            try:
                updates = await api.call("getUpdates", offset=offset, timeout=30, limit=100,
                                         allowed_updates=["message", "callback_query", "my_chat_member"])
            except APIError as exc:
                if exc.code in {401, 404, 409}:
                    raise
                print(f"Связь с Telegram прервалась ({exc.code}); повторяем.", flush=True)
                await asyncio.sleep(max(delay, exc.retry_after))
                delay = min(delay * 2, 20)
                continue
            delay = 1
            for update in updates:
                bot.handle(update)
                offset = update["update_id"] + 1
    finally:
        await bot.close()
        members.db.close()


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Задай TELEGRAM_BOT_TOKEN токеном из @BotFather.")
    try:
        capacity = int(os.environ.get("ROOM_CAPACITY", "40"))
        if not 2 <= capacity <= 200:
            raise ValueError()
    except ValueError:
        raise SystemExit("ROOM_CAPACITY должен быть целым числом от 2 до 200.") from None
    try:
        asyncio.run(run(token, Path(os.environ.get("ROOM_DB", "data/room.sqlite3")),
                        os.environ.get("ROOM_RICH", "1") != "0", capacity))
    except KeyboardInterrupt:
        pass
    except APIError as exc:
        errors = {
            0: "Нет связи с api.telegram.org.", 401: "Telegram не принял токен.",
            404: "Telegram не принял токен.",
            409: "Токен уже используется другим процессом или webhook. Для этого бота нужен один polling-процесс.",
        }
        raise SystemExit(errors.get(exc.code, f"Telegram Bot API: {exc.code}")) from None


if __name__ == "__main__":
    main()
