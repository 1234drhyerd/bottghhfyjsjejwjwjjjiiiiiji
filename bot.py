"""
Telegram AI-бот + Userbot на GigaChat (только GigaChat).
Userbot может: менять аватар, менять username, ставить реакции,
создавать группы, отправлять сообщения, отвечать от имени пользователя.
Управление — через промпт, но действия ограничены API Telegram.
"""
import asyncio
import base64
import contextlib
import datetime as dt
import html
import io
import json
import logging
import os
import random
import re
import signal
import time
import zipfile
import zlib

from aiohttp import web, ClientSession, ClientTimeout, ClientError, FormData
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton, BufferedInputFile, BotCommand)
from aiogram.utils.chat_action import ChatActionSender

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.account import UpdateUsernameRequest
from telethon.tl.functions.photos import UploadProfilePhotoRequest
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.functions.channels import CreateChannelRequest, InviteToChannelRequest
from telethon.errors import (SessionPasswordNeededError, PhoneCodeInvalidError,
                             PhoneCodeExpiredError, FloodWaitError)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")


def env(name, default=""):
    return (os.getenv(name) or default).strip()


# ─── GigaChat (единственный провайдер) ───
GIGACHAT_CREDENTIALS = env("GIGACHAT_CREDENTIALS")
GIGACHAT_SCOPE = env("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
GIGACHAT_MODEL = env("GIGACHAT_MODEL", "GigaChat-3-Ultra")
GIGACHAT_BASE_URL = env("GIGACHAT_BASE_URL", "https://api.giga.chat/v1")

BOT_TOKEN = env("BOT_TOKEN")
ADMIN_PASSWORD = env("ADMIN_PASSWORD")
TELEGRAM_API_ID = int(env("TELEGRAM_API_ID", "0") or "0")
TELEGRAM_API_HASH = env("TELEGRAM_API_HASH")

ADMIN_IDS = set(int(x) for x in env("ADMIN_IDS", "").split(",") if x.strip().isdigit())
CHANNEL_ID = env("CHANNEL_ID", "@etehodrop")
CHANNEL_URL = env("CHANNEL_URL", "https://t.me/etehodrop")
REQUIRE_SUB = env("REQUIRE_SUB", "true").lower() == "true"
DAILY_LIMIT = int(env("DAILY_LIMIT", "100"))
REDIS_URL = env("REDIS_URL")
PORT = int(env("PORT", "8080"))
DATA_DIR = "."


# ─── Store ───
class Store:
    SECTIONS = ("users", "langs", "uprompts", "gprompts", "roles", "usage",
                "banned", "stats", "userbot_sessions", "userbot_prompts",
                "userbot_allowed", "userbot_denied", "models")
    KEY = "aibot:data"

    def __init__(self):
        self.data = {s: {} for s in self.SECTIONS}
        self.dirty = False
        self.redis = None
        self.path = os.path.join(DATA_DIR, "data.json")
        self._lock = asyncio.Lock()

    def __getitem__(self, section):
        return self.data[section]

    async def load(self):
        raw = None
        if REDIS_URL:
            import redis.asyncio as aioredis
            self.redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            raw = await self.redis.get(self.KEY)
        elif os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                raw = f.read()
        if raw:
            loaded = json.loads(raw)
            self.data.update(loaded)
            for s in self.SECTIONS:
                self.data.setdefault(s, {})

    async def flush(self):
        async with self._lock:
            if not self.dirty:
                return
            self.dirty = False
            raw = json.dumps(self.data, ensure_ascii=False)
            try:
                if self.redis:
                    await self.redis.set(self.KEY, raw)
                else:
                    os.makedirs(DATA_DIR, exist_ok=True)
                    with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                        f.write(raw)
                    os.replace(self.path + ".tmp", self.path)
            except Exception:
                self.dirty = True
                log.exception("flush error")

    async def autoflush(self):
        while True:
            await asyncio.sleep(3)
            await self.flush()


store = Store()


def put(section, key, value):
    if value is None:
        store[section].pop(str(key), None)
    else:
        store[section][str(key)] = value
    store.dirty = True


def today_key():
    return dt.date.today().isoformat()


def daily_used(uid):
    bucket = store["usage"].get(str(uid))
    if not isinstance(bucket, dict):
        return 0
    return int(bucket.get(today_key(), 0))


def daily_inc(uid):
    uid = str(uid)
    bucket = store["usage"].get(uid)
    if not isinstance(bucket, dict):
        bucket = {}
        store["usage"][uid] = bucket
    bucket[today_key()] = int(bucket.get(today_key(), 0)) + 1
    store.dirty = True


# ─── Globals ───
router = Router()
dp = Dispatcher(storage=MemoryStorage())
http: ClientSession = None
MAIN_ID = 0
bots = {}
usernames = {}
histories = {}
locks = {}
sub_cache = {}
admins = set(ADMIN_IDS)
userbot_clients = {}
_tasks = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(lambda t: _tasks.discard(t))
    return task


class UserbotStates(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_2fa = State()
    waiting_userbot_prompt = State()
    waiting_prompt = State()
    waiting_model = State()


# ─── GigaChat API ───
class ApiError(Exception):
    pass


async def gigachat_token():
    """Получить access token GigaChat."""
    if not GIGACHAT_CREDENTIALS:
        raise ApiError("GIGACHAT_CREDENTIALS не задан")
    headers = {"Authorization": f"Basic {GIGACHAT_CREDENTIALS}",
               "RqUID": str(random.randint(10**9, 10**10 - 1)),
               "Content-Type": "application/x-www-form-urlencoded"}
    data = {"scope": GIGACHAT_SCOPE}
    try:
        async with http.post("https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                             headers=headers, data=data,
                             timeout=ClientTimeout(total=30)) as r:
            if r.status != 200:
                raise ApiError(f"GigaChat auth HTTP {r.status}: {(await r.text())[:200]}")
            result = await r.json()
            return result["access_token"]
    except asyncio.TimeoutError:
        raise ApiError("GigaChat auth timeout")
    except ClientError as e:
        raise ApiError(f"GigaChat auth network: {e}")


async def call_gigachat(system, messages, model=None):
    """Вызов GigaChat chat/completions."""
    token = await gigachat_token()
    model = model or GIGACHAT_MODEL
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}] + messages,
        "temperature": 0.7,
        "max_tokens": 4096,
    }
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    try:
        async with http.post(f"{GIGACHAT_BASE_URL}/chat/completions",
                             headers=headers, json=payload,
                             timeout=ClientTimeout(total=120)) as r:
            if r.status != 200:
                err = (await r.text())[:300]
                raise ApiError(f"GigaChat HTTP {r.status}: {err}")
            result = await r.json()
    except asyncio.TimeoutError:
        raise ApiError("GigaChat timeout")
    except ClientError as e:
        raise ApiError(f"GigaChat network: {e}")
    try:
        reply = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ApiError("GigaChat: непонятный ответ")
    if not reply:
        raise ApiError("GigaChat: пустой ответ")
    return reply


# ─── Userbot: полный контроль через промпт ───
async def userbot_ai_handler(client, event):
    """
    Обработчик входящих сообщений userbot.
    AI решает, что делать, но действия ограничены API Telegram.
    """
    uid = event.sender_id
    session_data = store["userbot_sessions"].get(str(uid))
    if not session_data:
        return

    prompt = store["userbot_prompts"].get(str(uid), "Ты универсальный ассистент.")
    text = event.message.text or ""
    if not text:
        return

    system = f"""Ты управляешь Telegram-аккаунтом через userbot.
Твой промпт: {prompt}

Доступные действия (только они реально работают):
1. reply <текст> — ответить на сообщение
2. react <эмодзи> — поставить реакцию на сообщение
3. change_avatar <url> — сменить аватар (URL картинки)
4. change_username <username> — сменить username
5. create_group <название> — создать группу
6. invite <username> — пригласить в группу (только в созданную)
7. send <текст> — отправить сообщение в чат

Ответь ТОЛЬКО одной командой в формате:
ACTION: <действие>
VALUE: <значение>

Если действие не нужно — ответь:
ACTION: none
"""
    try:
        reply = await call_gigachat(system, [{"role": "user", "content": text}])
    except ApiError as e:
        log.warning("userbot AI: %s", e)
        return

    action = None
    value = None
    for line in reply.split("\n"):
        if line.startswith("ACTION:"):
            action = line.split(":", 1)[1].strip().lower()
        elif line.startswith("VALUE:"):
            value = line.split(":", 1)[1].strip()

    if not action or action == "none":
        return

    try:
        if action == "reply" and value:
            await event.message.answer(value)
        elif action == "react" and value:
            await client(SendReactionRequest(
                peer=event.chat_id,
                msg_id=event.message.id,
                reaction=value
            ))
        elif action == "change_avatar" and value:
            # Скачать картинку и загрузить как аватар
            async with http.get(value, timeout=ClientTimeout(total=60)) as r:
                img_data = await r.read()
            file = await client.upload_file(img_data, file_name="avatar.jpg")
            await client(UploadProfilePhotoRequest(file=file))
            log.info("Userbot: аватар изменён")
        elif action == "change_username" and value:
            await client(UpdateUsernameRequest(value))
            log.info("Userbot: username изменён на %s", value)
        elif action == "create_group" and value:
            result = await client(CreateChannelRequest(
                title=value, about="Created by userbot", megagroup=True))
            chat_id = result.chats[0].id
            store["userbot_created_group"] = str(chat_id)
            log.info("Userbot: группа создана %s", value)
        elif action == "invite" and value:
            # Пригласить в последнюю созданную группу
            gid = store["userbot_created_group"]
            if gid:
                await client(InviteToChannelRequest(
                    channel=int(gid),
                    users=[value.lstrip("@")]
                ))
        elif action == "send" and value:
            await client.send_message(event.chat_id, value)
    except FloodWaitError as e:
        log.warning("Userbot FloodWait %s", e.seconds)
        await asyncio.sleep(e.seconds)
    except Exception as e:
        log.error("Userbot action error: %s", e)


async def start_userbot_for(uid):
    """Запустить userbot-клиент для пользователя."""
    session_str = store["userbot_sessions"].get(str(uid))
    if not session_str or uid in userbot_clients:
        return
    client = TelegramClient(StringSession(session_str),
                            TELEGRAM_API_ID, TELEGRAM_API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        return
    client.add_event_handler(
        lambda e: spawn(userbot_ai_handler(client, e)),
        events.NewMessage(incoming=True)
    )
    userbot_clients[uid] = client
    log.info("Userbot запущен для %s", uid)


# ─── Handlers ───
@router.message(Command("start"))
async def cmd_start(m: Message):
    if REQUIRE_SUB and m.from_user.id not in admins:
        try:
            member = await bots[MAIN_ID].get_chat_member(CHANNEL_ID, m.from_user.id)
            if member.status not in ("member", "administrator", "creator"):
                await m.answer(f"❗ Подпишись: {CHANNEL_URL}",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                   [InlineKeyboardButton(text="📢 Подписаться", url=CHANNEL_URL)],
                                   [InlineKeyboardButton(text="✅ Проверить", callback_data="check_sub")]]))
                return
        except Exception:
            pass
    await m.answer("Привет! Я AI-бот на GigaChat.\n\n"
                   "/login — вход в userbot\n"
                   "/userbot_prompt — промпт для userbot\n"
                   "/logout — выход\n"
                   "/prompt — личный промпт для твоих ответов\n"
                   "/model — модель GigaChat для твоих ответов\n"
                   "/new — новый диалог\n"
                   "/help — помощь")


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(
        "<b>Что умею</b>\n"
        "• отвечать на вопросы (GigaChat)\n"
        "• /new — очистить диалог\n"
        "• /prompt — задать свой системный промпт\n"
        "• /model — выбрать модель GigaChat\n\n"
        "<b>Userbot</b>\n"
        "/login — войти в аккаунт\n"
        "/userbot_prompt — задать промпт\n"
        "/logout — выйти\n\n"
        "Userbot может: отвечать, ставить реакции, менять аватар, "
        "менять username, создавать группы, приглашать."
    )


@router.message(Command("new"))
async def cmd_new(m: Message):
    histories[(m.bot.id, m.chat.id)] = []
    await m.answer("🧹 Диалог очищен.")


@router.message(Command("prompt"))
async def cmd_prompt(m: Message, state: FSMContext):
    await state.set_state(UserbotStates.waiting_prompt)
    await m.answer("Отправь системный промпт для своих ответов.\n"
                   "Например: «Отвечай по-русски, коротко, с примерами.»\n"
                   "Сбросить: /new")


@router.message(UserbotStates.waiting_prompt)
async def process_prompt(m: Message, state: FSMContext):
    prompt = m.text
    if not prompt:
        await m.answer("Промпт пустой, попробуй ещё раз.")
        return
    put("uprompts", str(m.from_user.id), prompt)
    await state.clear()
    await m.answer(f"✅ Промпт установлен:\n{prompt}")


@router.message(Command("model"))
async def cmd_model(m: Message, state: FSMContext):
    await state.set_state(UserbotStates.waiting_model)
    await m.answer("Отправь название модели GigaChat.\n"
                   f"Сейчас: {GIGACHAT_MODEL}\n"
                   "Например: GigaChat-3-Ultra, GigaChat-2-Max.\n"
                   "Сбросить к стандартной: /new")


@router.message(UserbotStates.waiting_model)
async def process_model(m: Message, state: FSMContext):
    model = m.text.strip()
    if not model:
        await m.answer("Название модели пустое, попробуй ещё раз.")
        return
    put("models", str(m.from_user.id), model)
    await state.clear()
    await m.answer(f"✅ Модель установлена: {model}")


@router.message(Command("login"))
async def cmd_login(m: Message, state: FSMContext):
    if m.from_user.id not in admins:
        await m.answer("Только администраторы могут входить в аккаунт.")
        return
    await state.set_state(UserbotStates.waiting_phone)
    await m.answer("📱 Отправь номер телефона в формате <code>+79123456789</code>")


@router.message(UserbotStates.waiting_phone)
async def process_phone(m: Message, state: FSMContext):
    phone = m.text.strip()
    if not phone.startswith("+"):
        phone = "+" + phone
    await state.update_data(phone=phone)

    client = TelegramClient(StringSession(), TELEGRAM_API_ID, TELEGRAM_API_HASH)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
        await state.update_data(phone_code_hash=sent.phone_code_hash,
                                session=str(client.session))
        await state.set_state(UserbotStates.waiting_code)
        await m.answer("✅ Код отправлен в Telegram.\nОтправь код сюда.")
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await m.answer(f"❌ Ошибка: {e}")


@router.message(UserbotStates.waiting_code)
async def process_code(m: Message, state: FSMContext):
    code = m.text.strip().replace(" ", "")
    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")
    session_str = data.get("session")
  
    if not session_str or not 
isinstance(session_str, str) or not session_str.startswith('1'):
        await message.answer("❌ Сессия не
найдена. Пройди /add_account заново.")
        return
    client = TelegramClient(StringSession(session_str),
                            TELEGRAM_API_ID, TELEGRAM_API_HASH)
    await client.connect()
    try:
        await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
    except SessionPasswordNeededError:
        await state.set_state(UserbotStates.waiting_2fa)
        await m.answer("🔐 Включена 2FA. Отправь пароль.")
        return
    except PhoneCodeInvalidError:
        await m.answer("❌ Неверный код. Попробуй /login снова.")
        await state.clear()
        await client.disconnect()
        return
    except PhoneCodeExpiredError:
        await m.answer("❌ Код истёк. Попробуй /login снова.")
        await state.clear()
        await client.disconnect()
        return
    except Exception as e:
        await m.answer(f"❌ Ошибка: {e}")
        await state.clear()
        await client.disconnect()
        return

    # Успешный вход
    new_session = str(client.session)
    await client.disconnect()
    put("userbot_sessions", str(m.from_user.id), new_session)
    await state.clear()
    await m.answer("🎉 Вход выполнен! Теперь /userbot_prompt чтобы задать поведение.")
    spawn(start_userbot_for(m.from_user.id))


@router.message(UserbotStates.waiting_2fa)
async def process_2fa(m: Message, state: FSMContext):
    password = m.text.strip()
    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")
    session_str = data.get("session")

    client = TelegramClient(StringSession(session_str),
                            TELEGRAM_API_ID, TELEGRAM_API_HASH)
    await client.connect()
    try:
        await client.sign_in(password=password)
        new_session = str(client.session)
        await client.disconnect()
        put("userbot_sessions", str(m.from_user.id), new_session)
        await state.clear()
        await m.answer("🎉 Вход с 2FA выполнен!")
        spawn(start_userbot_for(m.from_user.id))
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await m.answer(f"❌ Ошибка 2FA: {e}")


@router.message(Command("userbot_prompt"))
async def cmd_userbot_prompt(m: Message, state: FSMContext):
    if m.from_user.id not in admins:
        await m.answer("Только администраторы.")
        return
    await state.set_state(UserbotStates.waiting_userbot_prompt)
    await m.answer("Отправь промпт для userbot.\n"
                   "Например: «Ты весёлый собеседник. Отвечай коротко.»\n"
                   "Userbot будет следовать этому промпту при ответах.")


@router.message(UserbotStates.waiting_userbot_prompt)
async def process_userbot_prompt(m: Message, state: FSMContext):
    prompt = m.text
    put("userbot_prompts", str(m.from_user.id), prompt)
    await state.clear()
    await m.answer(f"✅ Промпт установлен:\n{prompt}")


@router.message(Command("logout"))
async def cmd_logout(m: Message):
    uid = m.from_user.id
    if uid not in admins:
        await m.answer("Только администраторы.")
        return
    client = userbot_clients.pop(uid, None)
    if client:
        with contextlib.suppress(Exception):
            await client.disconnect()
    put("userbot_sessions", str(uid), None)
    await m.answer("🚪 Выход выполнен.")


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(c: CallbackQuery):
    try:
        member = await bots[MAIN_ID].get_chat_member(CHANNEL_ID, c.from_user.id)
        if member.status in ("member", "administrator", "creator"):
            await c.message.edit_text("✅ Подписка подтверждена! Теперь можешь пользоваться ботом.")
            return
    except Exception:
        pass
    await c.answer("❌ Ты ещё не подписан.", show_alert=True)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_text(m: Message):
    uid = m.from_user.id
    if REQUIRE_SUB and uid not in admins:
        try:
            member = await bots[MAIN_ID].get_chat_member(CHANNEL_ID, uid)
            if member.status not in ("member", "administrator", "creator"):
                await m.answer(f"❗ Подпишись: {CHANNEL_URL}")
                return
        except Exception:
            pass

    if m.from_user.id not in admins and daily_used(uid) >= DAILY_LIMIT:
        await m.answer(f"⏳ Дневной лимит {DAILY_LIMIT} запросов исчерпан.")
        return

    key = (m.bot.id, m.chat.id)
    history = histories.setdefault(key, [])
    history.append({"role": "user", "content": m.text})
    if len(history) > 20:
        history[:] = history[-20:]

    system = "Ты универсальный ассистент. Отвечай кратко и по делу."
    custom = store["uprompts"].get(str(uid))
    if custom:
        system = custom

    model = store["models"].get(str(uid)) or None

    async with ChatActionSender(bot=m.bot, chat_id=m.chat.id, action="typing"):
        try:
            reply = await call_gigachat(system, history, model=model)
        except ApiError as e:
            await m.answer(f"❌ Ошибка GigaChat: {e}")
            return

    daily_inc(uid)
    history.append({"role": "assistant", "content": reply})
    await m.answer(reply)


# ─── Health check для UptimeRobot ───
async def health(request):
    return web.Response(text="OK", status=200)


async def shutdown():
    log.info("Остановка…")
    for uid, client in list(userbot_clients.items()):
        with contextlib.suppress(Exception):
            await client.disconnect()
    userbot_clients.clear()
    for task in list(_tasks):
        task.cancel()
    with contextlib.suppress(Exception):
        await dp.storage.close()
    if http is not None:
        with contextlib.suppress(Exception):
            await http.close()


async def main():
    global http, MAIN_ID
    http = ClientSession()
    await store.load()
    spawn(store.autoflush())

    bot = Bot(token=BOT_TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bots[0] = bot
    MAIN_ID = 0
    me = await bot.get_me()
    usernames[0] = me.username

    dp.include_router(router)

    # Web-сервер для health check (UptimeRobot)
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Health server on port %s", PORT)

    # Запуск userbot для уже сохранённых сессий
    for uid_str in list(store["userbot_sessions"].keys()):
        if store["userbot_sessions"][uid_str]:
            spawn(start_userbot_for(int(uid_str)))

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, lambda: spawn(shutdown()))

    try:
        await dp.start_polling(bot)
    finally:
        await shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Stopped")
