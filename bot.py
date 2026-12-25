import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime
from urllib.parse import quote_plus

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from telethon import TelegramClient, events, functions, types
from telethon.errors import SessionPasswordNeededError, FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import GetHistoryRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("bot")

# ================= CONFIG =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = [
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if x.strip().lstrip("-").isdigit()
]
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "VANYSE3TOPORa@!").strip()
GIGA_CREDS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
GIGA_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip()
TG_API_ID = int(os.getenv("TELEGRAM_API_ID", "0") or 0)
TG_API_HASH = os.getenv("TELEGRAM_API_HASH", "").strip()
ETEHO_BOT = os.getenv("ETEHO_BOT", "@EtehoDroppBot").strip()

# Ограничения для userbot-агента
USERBOT_MAX_MESSAGES_PER_TURN = 3          # максимум сообщений за один ход
USERBOT_IMAGE_COOLDOWN_SEC = 180           # не чаще 1 картинки в 3 минуты
USERBOT_HISTORY_READ_LIMIT = 30            # сколько сообщений читать из чата
USERBOT_ACTION_COOLDOWN_SEC = 1.5          # пауза между сообщениями userbot

DB_PATH = "bot.db"
MAX_HISTORY = 20

# ================= GLOBAL STATE =================
_PENDING_CLIENTS: dict = {}
chat_history: dict = {}
mirror_sessions: dict = {}
authorized_admins: set = set()

# userbot-агенты: {acc_id: {"enabled": bool, "last_img": ts, "task": Task|None}}
userbot_state: dict = {}
# Пользовательские настройки агента: {user_id: {"acc_id": int|None}}
userbot_user_cfg: dict = {}

_last_image_ts: dict = {}  # user_id -> ts (антиспам картинок)


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


# ================= DB =================
def db_init():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            created_at TEXT,
            blocked INTEGER DEFAULT 0,
            requests INTEGER DEFAULT 0
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER,
            phone TEXT,
            name TEXT,
            session TEXT,
            added_at TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )""")
        conn.commit()


def save_user(u):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO users(id, username, first_name, last_name, created_at)
               VALUES(?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 username=excluded.username,
                 first_name=excluded.first_name,
                 last_name=excluded.last_name""",
            (u.id, u.username, u.first_name, u.last_name, datetime.utcnow().isoformat()),
        )
        conn.commit()


def get_user(uid):
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def is_blocked(uid):
    r = get_user(uid)
    return bool(r and r[5] == 1)


def inc_requests(uid):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE users SET requests = requests + 1 WHERE id=?", (uid,))
        conn.commit()


def get_all_users():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, username, first_name, requests FROM users ORDER BY created_at DESC"
        ).fetchall()


def get_accounts():
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()]


def get_account(acc_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
        return dict(r) if r else None


def save_account(owner_id, phone, name, session):
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.execute(
            "INSERT INTO accounts(owner_id, phone, name, session, added_at) VALUES(?,?,?,?,?)",
            (owner_id, phone, name, session, datetime.utcnow().isoformat()),
        )
        conn.commit()
        return c.lastrowid


def delete_account(acc_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM accounts WHERE id=?", (acc_id,))
        conn.commit()


def get_setting(key, default=None):
    with sqlite3.connect(DB_PATH) as conn:
        r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else default


def set_setting(key, value):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        conn.commit()


# ================= GIGACHAT =================
class GigaChatClient:
    OAUTH = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    BASE = "https://gigachat.devices.sberbank.ru/api/v1"

    def __init__(self):
        self.token = None
        self.expires_at = 0.0
        self.session = None

    async def _s(self):
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    async def _token(self):
        if self.token and time.time() < self.expires_at - 60:
            return self.token
        s = await self._s()
        headers = {
            "Authorization": f"Basic {GIGA_CREDS}",
            "RqUID": str(uuid.uuid4()),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        async with s.post(self.OAUTH, headers=headers,
                          data={"scope": GIGA_SCOPE}, ssl=False) as r:
            if r.status != 200:
                raise RuntimeError(f"OAuth {r.status}: {(await r.text())[:200]}")
            j = await r.json()
        self.token = j["access_token"]
        self.expires_at = j["expires_at"] / 1000
        return self.token

    async def chat(self, messages, model="GigaChat-2-Max", timeout=60,
                   functions=None, function_call=None):
        token = await self._token()
        s = await self._s()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = {"model": model, "messages": messages}
        if functions:
            payload["functions"] = functions
        if function_call:
            payload["function_call"] = function_call
        async with s.post(
            f"{self.BASE}/chat/completions",
            headers=headers,
            json=payload,
            ssl=False,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as r:
            if r.status != 200:
                raise RuntimeError(f"GigaChat {r.status}: {(await r.text())[:300]}")
            return await r.json()

    async def download(self, file_id):
        token = await self._token()
        s = await self._s()
        headers = {"Authorization": f"Bearer {token}"}
        async with s.get(f"{self.BASE}/files/{file_id}", headers=headers, ssl=False) as r:
            if r.status != 200:
                raise RuntimeError(f"File {r.status}")
            return await r.read()

    async def generate_image(self, prompt):
        token = await self._token()
        s = await self._s()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        funcs = [{
            "name": "text2image",
            "description": "Генерирует изображение по текстовому описанию",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Описание изображения"}
                },
                "required": ["query"],
            },
        }]
        errors = []

        for model in ("GigaChat-Max", "GigaChat", "GigaChat-2-Max", "GigaChat-2"):
            try:
                payload = {
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "function_call": {"name": "text2image"},
                    "functions": funcs,
                }
                async with s.post(
                    f"{self.BASE}/chat/completions",
                    headers=headers, json=payload, ssl=False,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as r:
                    if r.status != 200:
                        errors.append(f"{model}/fc1: HTTP {r.status} {(await r.text())[:120]}")
                        continue
                    data = await r.json()

                msg = data["choices"][0]["message"]
                fc = msg.get("function_call")

                if fc:
                    try:
                        args = json.loads(fc["arguments"])
                    except Exception:
                        args = {"query": prompt}
                    payload2 = {
                        "model": model,
                        "messages": [
                            {"role": "user", "content": prompt},
                            {"role": "assistant", "content": "", "function_call": fc},
                            {"role": "function", "name": "text2image", "content": json.dumps(args)},
                        ],
                        "function_call": "auto",
                        "functions": funcs,
                    }
                    async with s.post(
                        f"{self.BASE}/chat/completions",
                        headers=headers, json=payload2, ssl=False,
                        timeout=aiohttp.ClientTimeout(total=120),
                    ) as r2:
                        if r2.status != 200:
                            errors.append(f"{model}/fc2: HTTP {r2.status}")
                            continue
                        data2 = await r2.json()
                    att = data2["choices"][0]["message"].get("attachments")
                    if att:
                        return await self.download(att[0]["file_id"])

                att = msg.get("attachments")
                if att:
                    return await self.download(att[0]["file_id"])

                errors.append(f"{model}: нет attachments. content={str(msg.get('content',''))[:80]}")
            except Exception as e:
                errors.append(f"{model}/fc: {e}")

            try:
                payload = {
                    "model": model,
                    "messages": [{"role": "user", "content": f"Нарисуй: {prompt}"}],
                }
                async with s.post(
                    f"{self.BASE}/chat/completions",
                    headers=headers, json=payload, ssl=False,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as r:
                    if r.status != 200:
                        errors.append(f"{model}/direct: HTTP {r.status}")
                        continue
                    data = await r.json()
                msg = data["choices"][0]["message"]
                att = msg.get("attachments")
                if att:
                    return await self.download(att[0]["file_id"])
            except Exception as e:
                errors.append(f"{model}/direct: {e}")

        raise RuntimeError(" | ".join(errors[:6]) or "неизвестная ошибка")


giga = GigaChatClient()


# ================= ИНТЕРНЕТ-КАРТИНКИ =================
async def fetch_image_from_internet(query: str) -> bytes:
    """Пытается найти и скачать картинку из интернета по запросу (DuckDuckGo)."""
    s = aiohttp.ClientSession()
    try:
        # 1) получаем vqd-токен
        q = quote_plus(query)
        async with s.get(
            f"https://duckduckgo.com/?q={q}&iax=images&ia=images",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as r:
            txt = await r.text()
        m = re.search(r'vqd=["\']?([\d-]+)', txt)
        if not m:
            raise RuntimeError("не удалось получить vqd")
        vqd = m.group(1)
        # 2) запрос JSON-результатов
        async with s.get(
            "https://duckduckgo.com/i.js",
            params={"l": "us-en", "o": "json", "q": query, "vqd": vqd, "f": ",,,", "p": "1"},
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://duckduckgo.com/"},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as r:
            if r.status != 200:
                raise RuntimeError(f"ddg {r.status}")
            data = await r.json()
        results = data.get("results") or []
        if not results:
            raise RuntimeError("ничего не найдено")
        # 3) скачиваем первую картинку
        for item in results[:5]:
            url = item.get("image")
            if not url:
                continue
            try:
                async with s.get(
                    url, headers={"User-Agent": "Mozilla/5.0"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as r:
                    if r.status == 200:
                        b = await r.read()
                        if len(b) > 2000 and b[:2] in (b"\xff\xd8", b"\x89P"):
                            return b
            except Exception:
                continue
        raise RuntimeError("не удалось скачать картинку")
    finally:
        await s.close()


# ================= ACCOUNT MANAGER =================
class AccountManager:
    def __init__(self):
        self.clients: dict = {}

    async def get_client(self, session_str):
        c = self.clients.get(session_str)
        if c and c.is_connected():
            return c
        c = TelegramClient(StringSession(session_str), TG_API_ID, TG_API_HASH)
        await c.connect()
        self.clients[session_str] = c
        return c


am = AccountManager()


# ================= USERBOT-АГЕНТ =================
USERBOT_DEFAULT_PROMPT = (
    "Ты — автономный ассистент, управляющий Telegram-аккаунтом пользователя. "
    "Ты можешь вступать в группы, читать историю чатов, писать сообщения, "
    "отправлять картинки. Действуй строго в рамках промта пользователя. "
    "Не спамь, не нарушай ToS. Если не уверен — спроси."
)


def get_userbot_prompt() -> str:
    return get_setting("userbot_prompt", USERBOT_DEFAULT_PROMPT)


def userbot_allowed(acc_id: int) -> bool:
    st = userbot_state.get(acc_id)
    return bool(st and st.get("enabled"))


async def _userbot_typing(client: TelegramClient, entity, seconds: float = 2.0):
    try:
        async with client.action(entity, "typing"):
            await asyncio.sleep(seconds)
    except Exception:
        pass


async def _userbot_resolve_entity(client, target: str):
    t = target.strip()
    try:
        if t.startswith("@"):
            return await client.get_entity(t)
        if t.startswith("+"):
            return await client.get_entity(t)
        if re.fullmatch(r"-?\d+", t):
            return await client.get_entity(int(t))
        return await client.get_entity(t)
    except Exception as e:
        raise RuntimeError(f"не удалось найти {t}: {e}")


async def userbot_action(acc_id: int, action: dict) -> str:
    """Выполняет одно действие агента. Возвращает строку-результат."""
    acc = get_account(acc_id)
    if not acc:
        return "аккаунт не найден"
    client = await am.get_client(acc["session"])
    typ = action.get("type")

    if typ == "join":
        target = action.get("target", "")
        ent = await _userbot_resolve_entity(client, target)
        await client(JoinChannelRequest(ent))
        return f"вступил в {target}"

    if typ == "read_history":
        target = action.get("target", "")
        ent = await _userbot_resolve_entity(client, target)
        limit = int(action.get("limit") or USERBOT_HISTORY_READ_LIMIT)
        msgs = await client.get_messages(ent, limit=min(limit, 50))
        lines = []
        for m in reversed(msgs):
            who = "Я" if m.out else "Он"
            txt = (m.raw_text or "[медиа]")[:200]
            lines.append(f"{who}: {txt}")
        return "\n".join(lines) or "история пуста"

    if typ == "send_message":
        target = action.get("target", "")
        ent = await _userbot_resolve_entity(client, target)
        text = action.get("text", "")
        count = int(action.get("count") or 1)
        count = max(1, min(count, USERBOT_MAX_MESSAGES_PER_TURN))
        sent = 0
        for i in range(count):
            await _userbot_typing(client, ent, seconds=min(3.0, 1.0 + len(text) / 200))
            try:
                await client.send_message(ent, text)
                sent += 1
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)
                await client.send_message(ent, text)
                sent += 1
            except Exception as e:
                return f"ошибка отправки: {e}"
            await asyncio.sleep(USERBOT_ACTION_COOLDOWN_SEC)
        return f"отправлено {sent} сообщений в {target}"

    if typ == "send_image":
        target = action.get("target", "")
        query = action.get("query", "")
        ent = await _userbot_resolve_entity(client, target)
        # антиспам
        now = time.time()
        last = _last_image_ts.get(acc_id, 0)
        if now - last < USERBOT_IMAGE_COOLDOWN_SEC:
            return f"картинки пока нельзя (кулдаун {int(USERBOT_IMAGE_COOLDOWN_SEC - (now-last))}с)"
        try:
            img = await fetch_image_from_internet(query)
        except Exception:
            img = await giga.generate_image(query)
        tmp = f"userbot_img_{uuid.uuid4().hex}.jpg"
        with open(tmp, "wb") as f:
            f.write(img)
        try:
            await client.send_file(ent, tmp, caption=action.get("caption") or query[:200])
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass
        _last_image_ts[acc_id] = now
        return f"отправлена картинка по запросу '{query}' в {target}"

    if typ == "leave":
        target = action.get("target", "")
        ent = await _userbot_resolve_entity(client, target)
        await client.delete_dialog(ent)
        return f"покинул {target}"

    if typ == "dialogs":
        dialogs = await client.get_dialogs(limit=30)
        return "\n".join(f"{d.name} ({getattr(d.entity, 'username', None) or '—'})" for d in dialogs)

    return f"неизвестное действие: {typ}"


USERBOT_TOOLS = [
    {
        "name": "join_chat",
        "description": "Вступить в группу/канал по ссылке или @username",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
        },
    },
    {
        "name": "read_history",
        "description": "Прочитать последние сообщения из чата",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "send_message",
        "description": "Отправить сообщение (можно несколько подряд)",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "text": {"type": "string"},
                "count": {"type": "integer"},
            },
            "required": ["target", "text"],
        },
    },
    {
        "name": "send_image",
        "description": "Найти/сгенерировать и отправить картинку (не злоупотреблять!)",
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "query": {"type": "string"},
                "caption": {"type": "string"},
            },
            "required": ["target", "query"],
        },
    },
    {
        "name": "leave_chat",
        "description": "Покинуть чат",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
        },
    },
    {
        "name": "list_dialogs",
        "description": "Показать список диалогов",
        "parameters": {"type": "object", "properties": {}},
    },
]

# маппинг имя_функции -> тип действия
_TOOL_TO_TYPE = {
    "join_chat": "join",
    "read_history": "read_history",
    "send_message": "send_message",
    "send_image": "send_image",
    "leave_chat": "leave",
    "list_dialogs": "dialogs",
}


async def userbot_agent_turn(acc_id: int, user_text: str, notify_chat_id: int, bot: Bot):
    """
    Один ход агента: получает текст от пользователя, спрашивает GigaChat
    с инструментами, выполняет действия, возвращает ответ.
    """
    acc = get_account(acc_id)
    if not acc:
        return
    client = await am.get_client(acc["session"])
    me = await client.get_me()
    system_prompt = get_userbot_prompt()

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "system", "content": (
            f"Ты управляешь аккаунтом: {me.first_name or ''} {me.last_name or ''} "
            f"(@{me.username or '—'}, id {me.id}). "
            f"Лимиты: не более {USERBOT_MAX_MESSAGES_PER_TURN} сообщений за ход, "
            f"картинки не чаще 1 раза в {USERBOT_IMAGE_COOLDOWN_SEC} сек. "
            "Используй инструменты, когда нужно. Если действие не требуется — просто ответь."
        )},
        {"role": "user", "content": user_text},
    ]

    try:
        await bot.send_chat_action(notify_chat_id, ChatAction.TYPING)
    except Exception:
        pass

    results_log = []
    try:
        for _ in range(4):  # до 4 раундов tool-calling
            res = await giga.chat(
                messages,
                functions=USERBOT_TOOLS,
                function_call="auto",
                timeout=90,
            )
            msg = res["choices"][0]["message"]
            fc = msg.get("function_call")
            if not fc:
                answer = msg.get("content") or "(пусто)"
                results_log.append(f"💬 {answer[:1500]}")
                break
            fname = fc.get("name")
            try:
                args = json.loads(fc.get("arguments") or "{}")
            except Exception:
                args = {}
            action = {"type": _TOOL_TO_TYPE.get(fname, "unknown"), **args}
            try:
                r = await userbot_action(acc_id, action)
            except Exception as e:
                r = f"ошибка: {e}"
            results_log.append(f"⚙️ {fname}: {str(r)[:500]}")
            # добавляем результат в контекст
            messages.append({
                "role": "assistant", "content": "", "function_call": fc
            })
            messages.append({
                "role": "function", "name": fname, "content": json.dumps({"result": r}, ensure_ascii=False)
            })
    except Exception as e:
        results_log.append(f"❌ ошибка агента: {e}")

    text_out = "\n".join(results_log) if results_log else "🤷 агент ничего не сделал"
    for i in range(0, len(text_out), 3500):
        try:
            await bot.send_message(notify_chat_id, text_out[i:i + 3500])
        except Exception:
            pass


# ================= STATES =================
class AdminStates(StatesGroup):
    waiting_password = State()
    broadcast = State()


class UserStates(StatesGroup):
    image_prompt = State()


class AccountStates(StatesGroup):
    phone = State()
    code = State()
    password = State()


class MirrorStates(StatesGroup):
    waiting_token = State()
    waiting_reply = State()


class UserbotStates(StatesGroup):
    waiting_prompt = State()
    waiting_command = State()


# ================= ROUTER =================
router = Router()


def is_admin(uid):
    return uid in ADMIN_IDS or uid in authorized_admins


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
         InlineKeyboardButton(text="👥 Пользователи", callback_data="adm:users")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="adm:broadcast"),
         InlineKeyboardButton(text="🌐 Аккаунты", callback_data="adm:accounts")],
        [InlineKeyboardButton(text="🔍 Создать зеркало", callback_data="adm:mirror")],
        [InlineKeyboardButton(text="🤖 Userbot", callback_data="adm:userbot")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="adm:close")],
    ])


# =====================================================================
# 1. УПРАВЛЯЮЩИЕ КОМАНДЫ
# =====================================================================
@router.message(Command("start"))
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    _PENDING_CLIENTS.pop(m.from_user.id, None)
    save_user(m.from_user)
    await m.answer(
        f"👋 Привет, {esc(m.from_user.first_name)}!\n\n"
        "🤖 AI-бот на GigaChat + Userbot.\n\n"
        "💬 Просто напиши текст — отвечу\n"
        "🖼 /image &lt;описание&gt; — сгенерировать картинку\n"
        "👤 /profile — профиль\n"
        "🔄 /reset — сбросить контекст\n"
        "❓ /help — помощь"
    )


@router.message(Command("help"))
async def cmd_help(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        "📚 <b>Команды</b>\n\n"
        "<b>Чат и картинки:</b>\n"
        "💬 Любой текст — чат с GigaChat\n"
        "🖼 /image &lt;описание&gt; — сгенерировать картинку\n"
        "🔎 /search_image &lt;запрос&gt; — найти картинку в интернете\n"
        "🔄 /reset — сбросить контекст\n"
        "👤 /profile — профиль\n\n"
        "<b>Аккаунты (admin):</b>\n"
        "🔐 /admin — админ-панель\n"
        "📱 /login или /add_account — добавить аккаунт\n"
        "🌐 /accounts — список аккаунтов\n"
        "🗑 /del_account &lt;id&gt; — удалить аккаунт\n"
        "📨 /send &lt;id&gt; &lt;@user&gt; &lt;текст&gt; — отправить сообщение\n"
        "➕ /join &lt;id&gt; &lt;ссылка&gt; — вступить в чат\n"
        "➖ /leave &lt;id&gt; &lt;ссылка&gt; — покинуть чат\n"
        "👤 /me &lt;id&gt; — инфо об аккаунте\n"
        "💬 /dialogs &lt;id&gt; — список диалогов\n\n"
        "<b>Userbot (AI-агент):</b>\n"
        "🧠 /userbot_prompt &lt;текст&gt; — задать промт агента\n"
        "🤖 /userbot on &lt;id&gt; | off &lt;id&gt; — включить/выключить агента\n"
        "⚡ /agent &lt;id&gt; &lt;команда&gt; — выполнить команду агентом\n"
        "🔁 /userbot_status — статус агентов\n\n"
        "<b>Прочее:</b>\n"
        "🔍 /mirror &lt;токен&gt; — зеркало Eteho\n"
        "❌ /cancel — отмена действия"
    )


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    sess = mirror_sessions.pop(m.from_user.id, None)
    if sess:
        try:
            sess["client"].remove_event_handler(sess["handler"])
        except Exception:
            pass
    pc = _PENDING_CLIENTS.pop(m.from_user.id, None)
    if pc:
        try:
            await pc.disconnect()
        except Exception:
            pass
    await m.answer("❌ Отменено")


@router.message(Command("mirror"))
async def cmd_mirror(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    if not get_accounts():
        await m.answer("Сначала добавь аккаунт: /login")
        return
    token = m.text[len("/mirror"):].strip()
    if not token:
        await state.set_state(MirrorStates.waiting_token)
        await m.answer("🔑 Отправь токен для @EtehoDroppBot (или /cancel):")
        return
    await start_mirror_session(m, state, token)


@router.message(Command("reply"))
async def cmd_mirror_reply(m: Message):
    sess = mirror_sessions.get(m.from_user.id)
    if not sess:
        await m.answer("❌ Нет активной сессии зеркала. /mirror")
        return
    text = m.text[len("/reply"):].strip()
    if not text:
        await m.answer("Использование: /reply &lt;текст&gt;")
        return
    try:
        await sess["client"].send_message(sess["eteho"], text)
        await m.answer(f"✅ Отправлено в {ETEHO_BOT}: <code>{esc(text)}</code>")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_admin(m.from_user.id):
        await state.clear()
        await m.answer("✅ Админ-панель", reply_markup=admin_kb())
        return
    await state.set_state(AdminStates.waiting_password)
    await m.answer("🔑 Введите пароль администратора:")


# =====================================================================
# 2. STATE-ХЕНДЛЕРЫ
# =====================================================================
@router.message(AdminStates.waiting_password, F.text & ~F.text.startswith("/"))
async def admin_password(m: Message, state: FSMContext):
    if m.text.strip() == ADMIN_PASSWORD:
        authorized_admins.add(m.from_user.id)
        await state.clear()
        await m.answer("✅ Добро пожаловать!", reply_markup=admin_kb())
    else:
        await state.clear()
        await m.answer("❌ Неверный пароль")


@router.message(AdminStates.broadcast)
async def broadcast_do(m: Message, state: FSMContext):
    if m.text == "/cancel":
        await state.clear()
        await m.answer("❌ Отменено")
        return
    if not m.text and not m.photo:
        await m.answer("❌ Отправь текст или фото")
        return
    users = get_all_users()
    ok = fail = 0
    await m.answer(f"⏳ Рассылка на {len(users)}…")
    for uid, *_ in users:
        try:
            if m.photo:
                await m.bot.send_photo(uid, m.photo[-1].file_id, caption=m.caption or "")
            else:
                await m.bot.send_message(uid, m.text)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await state.clear()
    await m.answer(f"✅ Доставлено: {ok}\nОшибок: {fail}", reply_markup=admin_kb())


@router.message(UserStates.image_prompt, F.text & ~F.text.startswith("/"))
async def image_prompt_input(m: Message, state: FSMContext):
    await state.clear()
    await do_generate_image(m, m.text)


# --- Telethon login: телефон → код → 2FA ---
@router.message(AccountStates.phone, F.text & ~F.text.startswith("/"))
async def acc_phone(m: Message, state: FSMContext):
    phone = m.text.strip()
    if not phone.startswith("+"):
        await m.answer("❌ Номер должен начинаться с +")
        return

    old = _PENDING_CLIENTS.pop(m.from_user.id, None)
    if old:
        try:
            await old.disconnect()
        except Exception:
            pass

    client = TelegramClient(StringSession(), TG_API_ID, TG_API_HASH)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        await state.clear()
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")
        return

    _PENDING_CLIENTS[m.from_user.id] = client
    await state.update_data(phone=phone, phone_code_hash=sent.phone_code_hash)
    await state.set_state(AccountStates.code)
    await m.answer("✅ Код отправлен в Telegram. Введи код:")


@router.message(AccountStates.code, F.text & ~F.text.startswith("/"))
async def acc_code(m: Message, state: FSMContext):
    code = m.text.strip().replace(" ", "")
    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")

    client = _PENDING_CLIENTS.get(m.from_user.id)
    if client is None:
        await m.answer("❌ Сессия потеряна. /login заново.")
        await state.clear()
        return

    try:
        await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
    except SessionPasswordNeededError:
        await state.set_state(AccountStates.password)
        await m.answer("🔒 Введи пароль 2FA:")
        return
    except Exception as e:
        await m.answer(f"❌ Ошибка входа: {esc(str(e)[:300])}")
        return
    await _finish_add(m, state, client)


@router.message(AccountStates.password, F.text & ~F.text.startswith("/"))
async def acc_password(m: Message, state: FSMContext):
    client = _PENDING_CLIENTS.get(m.from_user.id)
    if client is None:
        await m.answer("❌ Сессия потеряна. /login заново.")
        await state.clear()
        return
    try:
        await client.sign_in(password=m.text.strip())
    except Exception as e:
        await m.answer(f"❌ Ошибка 2FA: {esc(str(e)[:300])}")
        return
    await _finish_add(m, state, client)


async def _finish_add(m: Message, state: FSMContext, client: TelegramClient):
    data = await state.get_data()
    phone = data.get("phone", "")
    name = phone
    try:
        me = await client.get_me()
        name = f"{me.first_name or ''} {me.last_name or ''}".strip() or str(me.id)
    except Exception:
        pass
    session_str = client.session.save()
    acc_id = save_account(m.from_user.id, phone, name, session_str)
    am.clients[session_str] = client
    _PENDING_CLIENTS.pop(m.from_user.id, None)
    await state.clear()
    await m.answer(
        f"✅ Аккаунт добавлен!\n"
        f"ID: <code>{acc_id}</code>\n"
        f"Имя: {esc(name)}\n"
        f"Телефон: {esc(phone)}\n\n"
        "Теперь: /mirror &lt;токен&gt; или /userbot on &lt;id&gt;"
    )


# --- Зеркало: ожидание токена ---
@router.message(MirrorStates.waiting_token, F.text & ~F.text.startswith("/"))
async def mirror_token_input(m: Message, state: FSMContext):
    await start_mirror_session(m, state, m.text.strip())


# --- Зеркало: ожидание ответа ---
@router.message(MirrorStates.waiting_reply, F.text)
async def mirror_reply_state(m: Message, state: FSMContext):
    sess = mirror_sessions.get(m.from_user.id)
    if not sess:
        await state.clear()
        await m.answer("Сессия зеркала не активна. /mirror")
        return
    try:
        await sess["client"].send_message(sess["eteho"], m.text)
        await m.answer(f"➡️ → {ETEHO_BOT}: <code>{esc(m.text[:200])}</code>")
    except Exception as e:
        await m.answer(f"❌ Ошибка пересылки: {esc(str(e)[:300])}")


# --- Userbot: ожидание промта ---
@router.message(UserbotStates.waiting_prompt, F.text & ~F.text.startswith("/"))
async def userbot_prompt_input(m: Message, state: FSMContext):
    set_setting("userbot_prompt", m.text.strip())
    await state.clear()
    await m.answer("✅ Промт userbot-агента сохранён.")

# --- Userbot: ожидание команды агенту ---
@router.message(UserbotStates.waiting_command, F.text & ~F.text.startswith("/"))
async def userbot_command_input(m: Message, state: FSMContext):
    data = await state.get_data()
    acc_id = data.get("acc_id")
    await state.clear()
    if not acc_id:
        await m.answer("❌ Аккаунт потерян")
        return
    await m.answer("🤖 Агент думает…")
    await userbot_agent_turn(acc_id, m.text.strip(), m.chat.id, m.bot)


# =====================================================================
# 3. ОБЫЧНЫЕ КОМАНДЫ
# =====================================================================
@router.message(Command("profile"))
async def cmd_profile(m: Message, state: FSMContext):
    save_user(m.from_user)
    u = get_user(m.from_user.id)
    await m.answer(
        f"👤 <b>Профиль</b>\n"
        f"ID: <code>{u[0]}</code>\n"
        f"Username: @{esc(u[1]) if u[1] else '—'}\n"
        f"Имя: {esc(u[2]) if u[2] else '—'}\n"
        f"Запросов: {u[6] or 0}\n"
        f"Статус: {'⛔ Заблокирован' if u[5] else '✅ Активен'}"
    )


@router.message(Command("reset"))
async def cmd_reset(m: Message, state: FSMContext):
    chat_history.pop(m.from_user.id, None)
    await m.answer("🔄 Контекст сброшен")


@router.message(Command("image"))
async def cmd_image(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_blocked(m.from_user.id):
        await m.answer("⛔ Вы заблокированы")
        return
    prompt = m.text[len("/image"):].strip()
    if not prompt:
        await state.set_state(UserStates.image_prompt)
        await m.answer("🖼 Опиши, что нарисовать:")
        return
    await do_generate_image(m, prompt)


async def do_generate_image(m: Message, prompt: str):
    try:
        await m.bot.send_chat_action(m.chat.id, ChatAction.UPLOAD_PHOTO)
        img = await giga.generate_image(prompt)
        await m.answer_photo(
            BufferedInputFile(img, filename="gigachat.jpg"),
            caption=f"🖼 {esc(prompt[:200])}",
        )
        inc_requests(m.from_user.id)
    except Exception as e:
        logger.error("img error: %s", e)
        await m.answer(f"❌ Ошибка: {esc(str(e)[:500])}")


@router.message(Command("search_image"))
async def cmd_search_image(m: Message):
    save_user(m.from_user)
    if is_blocked(m.from_user.id):
        await m.answer("⛔ Вы заблокированы")
        return
    query = m.text[len("/search_image"):].strip()
    if not query:
        await m.answer("Использование: /search_image &lt;запрос&gt;")
        return
    now = time.time()
    last = _last_image_ts.get(m.from_user.id, 0)
    if now - last < 30:
        await m.answer("⏳ Подожди 30 секунд между картинками.")
        return
    await m.bot.send_chat_action(m.chat.id, ChatAction.UPLOAD_PHOTO)
    try:
        img = await fetch_image_from_internet(query)
        await m.answer_photo(
            BufferedInputFile(img, filename="search.jpg"),
            caption=f"🔎 {esc(query[:200])}",
        )
        _last_image_ts[m.from_user.id] = now
        inc_requests(m.from_user.id)
    except Exception as e:
        await m.answer(f"❌ Не удалось найти картинку: {esc(str(e)[:300])}")


@router.message(Command("login"))
@router.message(Command("add_account"))
async def cmd_login(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        await m.answer("⛔ Только администраторы")
        return
    if not TG_API_ID or not TG_API_HASH:
        await m.answer("❌ Не заданы TELEGRAM_API_ID / TELEGRAM_API_HASH")
        return
    await state.set_state(AccountStates.phone)
    await m.answer("📱 Отправь номер в формате +79991234567 (или /cancel):")


@router.message(Command("accounts"))
async def cmd_accounts(m: Message):
    if not is_admin(m.from_user.id):
        return
    accs = get_accounts()
    if not accs:
        await m.answer("Нет аккаунтов. /login")
        return
    txt = "🌐 <b>Аккаунты:</b>\n\n"
    for a in accs:
        st = userbot_state.get(a["id"], {}).get("enabled")
        mark = "🤖" if st else ""
        txt += f"#{a['id']} — {esc(a['name'])} ({esc(a['phone'])}) {mark}\n"
    await m.answer(txt)


@router.message(Command("del_account"))
async def cmd_del_account(m: Message):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("Использование: /del_account &lt;id&gt;")
        return
    delete_account(int(parts[1]))
    await m.answer(f"✅ Аккаунт #{parts[1]} удалён")


@router.message(Command("send"))
async def cmd_send(m: Message):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split(maxsplit=3)
    if len(parts) < 4 or not parts[1].isdigit():
        await m.answer("Использование: /send &lt;id&gt; &lt;@username&gt; &lt;текст&gt;")
        return
    acc = get_account(int(parts[1]))
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    try:
        c = await am.get_client(acc["session"])
        await c.send_message(parts[2], parts[3])
        await m.answer(f"✅ Отправлено от {esc(acc['name'])} → {esc(parts[2])}")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("join"))
async def cmd_join(m: Message):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await m.answer("Использование: /join &lt;id&gt; &lt;ссылка&gt;")
        return
    acc = get_account(int(parts[1]))
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    try:
        c = await am.get_client(acc["session"])
        await c.join_chat(parts[2])
        await m.answer(f"✅ {esc(acc['name'])} вступил в {esc(parts[2])}")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("leave"))
async def cmd_leave(m: Message):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await m.answer("Использование: /leave &lt;id&gt; &lt;ссылка&gt;")
        return
    acc = get_account(int(parts[1]))
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    try:
        c = await am.get_client(acc["session"])
        await c.delete_dialog(parts[2])
        await m.answer(f"✅ {esc(acc['name'])} покинул {esc(parts[2])}")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("me"))
async def cmd_me(m: Message):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("Использование: /me &lt;id&gt;")
        return
    acc = get_account(int(parts[1]))
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    try:
        c = await am.get_client(acc["session"])
        me = await c.get_me()
        await m.answer(
            f"👤 <b>{esc(me.first_name or '')} {esc(me.last_name or '')}</b>\n"
            f"ID: <code>{me.id}</code>\n"
            f"Username: @{esc(me.username) if me.username else '—'}\n"
            f"Phone: {esc(me.phone or acc['phone'])}"
        )
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("dialogs"))
async def cmd_dialogs(m: Message):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("Использование: /dialogs &lt;id&gt;")
        return
    acc = get_account(int(parts[1]))
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    try:
        c = await am.get_client(acc["session"])
        dialogs = await c.get_dialogs(limit=30)
        lines = [f"💬 <b>Чаты {esc(acc['name'])}:</b>\n"]
        for d in dialogs:
            uname = f"@{d.entity.username}" if getattr(d.entity, "username", None) else "—"
            lines.append(f"• {esc(d.name)} ({esc(uname)})")
        await m.answer("\n".join(lines)[:4000])
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


# =====================================================================
# USERBOT КОМАНДЫ
# =====================================================================
@router.message(Command("userbot_prompt"))
async def cmd_userbot_prompt(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        await m.answer("⛔ Только администраторы")
        return
    text = m.text[len("/userbot_prompt"):].strip()
    if not text:
        await state.set_state(UserbotStates.waiting_prompt)
        await m.answer(
            f"🧠 Текущий промт:\n<code>{esc(get_userbot_prompt()[:1000])}</code>\n\n"
            "Отправь новый промт (или /cancel):"
        )
        return
    set_setting("userbot_prompt", text)
    await m.answer("✅ Промт обновлён.")


@router.message(Command("userbot"))
async def cmd_userbot(m: Message):
    if not is_admin(m.from_user.id):
        await m.answer("⛔ Только администраторы")
        return
    parts = m.text.split()
    if len(parts) < 2:
        await m.answer(
            "Использование:\n"
            "/userbot on &lt;id&gt; — включить агента\n"
            "/userbot off &lt;id&gt; — выключить\n"
            "/userbot_status — статус"
        )
        return
    cmd = parts[1].lower()
    if cmd == "status":
        await cmd_userbot_status(m)
        return
    if len(parts) < 3 or not parts[2].isdigit():
        await m.answer("Укажи ID аккаунта: /userbot on &lt;id&gt;")
        return
    acc_id = int(parts[2])
    acc = get_account(acc_id)
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    if cmd == "on":
        userbot_state.setdefault(acc_id, {})["enabled"] = True
        await m.answer(f"🤖 Userbot-агент включён для аккаунта #{acc_id} ({esc(acc['name'])}).")
    elif cmd == "off":
        userbot_state.setdefault(acc_id, {})["enabled"] = False
        await m.answer(f"🛑 Userbot-агент выключен для аккаунта #{acc_id}.")
    else:
        await m.answer("❓ Неизвестная подкоманда. on / off / status")


@router.message(Command("userbot_status"))
async def cmd_userbot_status(m: Message):
    if not is_admin(m.from_user.id):
        return
    accs = get_accounts()
    if not accs:
        await m.answer("Нет аккаунтов.")
        return
    lines = ["🤖 <b>Статус userbot-агентов:</b>\n"]
    for a in accs:
        en = userbot_state.get(a["id"], {}).get("enabled", False)
        lines.append(f"#{a['id']} {esc(a['name'])} — {'🟢 on' if en else '🔴 off'}")
    lines.append(f"\n🧠 Промт: <code>{esc(get_userbot_prompt()[:200])}</code>")
    await m.answer("\n".join(lines))


@router.message(Command("agent"))
async def cmd_agent(m: Message, state: FSMContext):
    """Выполнить команду агентом: /agent <id> <команда>"""
    if not is_admin(m.from_user.id):
        await m.answer("⛔ Только администраторы")
        return
    parts = m.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await m.answer("Использование: /agent &lt;id&gt; &lt;команда&gt;")
        return
    acc_id = int(parts[1])
    acc = get_account(acc_id)
    if not acc:
        await m.answer("❌ Аккаунт не найден")
        return
    if not userbot_allowed(acc_id):
        await m.answer(f"⚠️ Агент для #{acc_id} выключен. Включи: /userbot on {acc_id}")
        return
    command = parts[2].strip()
    await m.answer("🤖 Агент думает…")
    await userbot_agent_turn(acc_id, command, m.chat.id, m.bot)


# ---------- START MIRROR ----------
async def start_mirror_session(m: Message, state: FSMContext, token: str):
    accs = get_accounts()
    if not accs:
        await state.clear()
        await m.answer("❌ Нет аккаунтов. /login")
        return
    acc = accs[-1]
    try:
        client = await am.get_client(acc["session"])
        eteho = await client.get_entity(ETEHO_BOT)

        old = mirror_sessions.pop(m.from_user.id, None)
        if old:
            try:
                old["client"].remove_event_handler(old["handler"])
            except Exception:
                pass

        admin_chat_id = m.chat.id

        async def on_eteho_reply(event):
            text = event.raw_text or "[медиа]"
            try:
                await m.bot.send_message(
                    admin_chat_id,
                    f"📩 <b>{ETEHO_BOT}:</b>\n<code>{esc(text)}</code>",
                )
            except Exception:
                pass

        handler = client.add_event_handler(
            on_eteho_reply, events.NewMessage(incoming=True, from_users=eteho)
        )
        mirror_sessions[m.from_user.id] = {
            "client": client,
            "handler": handler,
            "eteho": eteho,
            "acc_id": acc["id"],
        }
        await client.send_message(eteho, token)
        await state.set_state(MirrorStates.waiting_reply)
        await m.answer(
            f"✅ Токен отправлен в {ETEHO_BOT} с аккаунта {esc(acc['name'])} (#{acc['id']}).\n\n"
            "🔁 Теперь ВСЁ, что ты пишешь (кроме /cancel /reply /mirror /admin /start /help) — "
            "пересылается в Eteho.\n"
            "📩 Ответы Eteho будут приходить сюда.\n\n"
            "Выйти из зеркала: /cancel"
        )
    except Exception as e:
        await state.clear()
        await m.answer(f"❌ Ошибка запуска зеркала: {esc(str(e)[:300])}")


# =====================================================================
# 4. AI-ЧАТ (все пользователи)
# =====================================================================
@router.message(F.text & ~F.text.startswith("/"))
async def ai_chat_handler(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_blocked(m.from_user.id):
        await m.answer("⛔ Вы заблокированы")
        return

    uid = m.from_user.id
    history = chat_history.setdefault(uid, [])
    history.append({"role": "user", "content": m.text})
    if len(history) > MAX_HISTORY:
        history[:] = history[-MAX_HISTORY:]

    await m.bot.send_chat_action(m.chat.id, ChatAction.TYPING)
    try:
        messages = [
            {"role": "system", "content": "Ты полезный ассистент GigaChat. Отвечай кратко."}
        ] + history
        res = await giga.chat(messages)
        answer = res["choices"][0]["message"]["content"]
        history.append({"role": "assistant", "content": answer})
        inc_requests(uid)
        for i in range(0, len(answer), 4000):
            await m.answer(answer[i:i + 4000], parse_mode=None)
    except Exception as e:
        logger.error("chat: %s", e)
        await m.answer(f"❌ Ошибка GigaChat: {esc(str(e)[:300])}")


# ---------- 5. UNKNOWN COMMANDS ----------
@router.message(F.text.startswith("/"))
async def unknown_command(m: Message):
    await m.answer("❓ Неизвестная команда. /help")


# ---------- CALLBACKS (админ-панель) ----------
@router.callback_query(F.data.startswith("adm:"))
async def admin_cb(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("⛔ Нет доступа", show_alert=True)
        return
    action = c.data.split(":", 1)[1]

    if action == "stats":
        with sqlite3.connect(DB_PATH) as conn:
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            blocked = conn.execute("SELECT COUNT(*) FROM users WHERE blocked=1").fetchone()[0]
            reqs = conn.execute("SELECT COALESCE(SUM(requests),0) FROM users").fetchone()[0]
            accs = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        await c.message.edit_text(
            f"📊 <b>Статистика</b>\n\n"
            f"👥 Пользователей: {total}\n"
            f"⛔ Заблокировано: {blocked}\n"
            f"✅ Активных: {total - blocked}\n"
            f"📨 Запросов: {reqs}\n"
            f"🌐 Аккаунтов: {accs}",
            reply_markup=admin_kb(),
        )

    elif action == "users":
        users = get_all_users()
        lines = [f"👥 <b>Пользователи ({len(users)}):</b>\n"]
        for uid, uname, fname, reqs in users[:80]:
            lines.append(
                f"<code>{uid}</code> — @{esc(uname) if uname else '—'} — "
                f"{esc(fname) if fname else '—'} ({reqs})"
            )
        if len(users) > 80:
            lines.append(f"\n… ещё {len(users) - 80}")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Назад", callback_data="adm:panel")]
        ])
        txt = "\n".join(lines)[:3800]
        try:
            await c.message.edit_text(txt, reply_markup=kb)
        except Exception:
            await c.message.answer(txt, reply_markup=kb)

    elif action == "panel":
        await c.message.edit_text("✅ Админ-панель", reply_markup=admin_kb())

    elif action == "broadcast":
        await state.set_state(AdminStates.broadcast)
        await c.message.answer("📢 Отправь текст/фото для рассылки (или /cancel):")
        await c.answer()

    elif action == "accounts":
        accs = get_accounts()
        if not accs:
            txt = "🌐 <b>Аккаунты</b>\n\nПусто. /login — добавить"
        else:
            txt = "🌐 <b>Аккаунты:</b>\n\n"
            for a in accs:
                txt += f"#{a['id']} — {esc(a['name'])} ({esc(a['phone'])})\n"
            txt += (
                "\n/login — добавить\n"
                "/del_account &lt;id&gt;\n"
                "/send &lt;id&gt; &lt;@user&gt; &lt;текст&gt;\n"
                "/join &lt;id&gt; &lt;ссылка&gt;\n"
                "/leave &lt;id&gt; &lt;ссылка&gt;\n"
                "/me &lt;id&gt;\n"
                "/dialogs &lt;id&gt;\n\n"
                "🤖 /userbot on &lt;id&gt;"
            )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Назад", callback_data="adm:panel")]
        ])
        try:
            await c.message.edit_text(txt, reply_markup=kb)
        except Exception:
            await c.message.answer(txt, reply_markup=kb)

    elif action == "mirror":
        if not get_accounts():
            await c.answer("Сначала /login", show_alert=True)
            return
        await state.set_state(MirrorStates.waiting_token)
        await c.message.answer("🔑 Отправь токен для @EtehoDroppBot (или /cancel):")
        await c.answer()

    elif action == "userbot":
        accs = get_accounts()
        if not accs:
            await c.answer("Сначала /login", show_alert=True)
            return
        lines = ["🤖 <b>Userbot-агенты</b>\n"]
        for a in accs:
            en = userbot_state.get(a["id"], {}).get("enabled", False)
            lines.append(f"#{a['id']} {esc(a['name'])} — {'🟢 on' if en else '🔴 off'}")
        lines.append(
            "\nКоманды:\n"
            "/userbot_prompt — задать промт\n"
            "/userbot on &lt;id&gt;\n"
            "/userbot off &lt;id&gt;\n"
            "/agent &lt;id&gt; &lt;команда&gt;"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Назад", callback_data="adm:panel")]
        ])
        try:
            await c.message.edit_text("\n".join(lines), reply_markup=kb)
        except Exception:
            await c.message.answer("\n".join(lines), reply_markup=kb)

    elif action == "close":
        authorized_admins.discard(c.from_user.id)
        try:
            await c.message.delete()
        except Exception:
            pass
        await c.answer("Закрыто")

    else:
        await c.answer()


# ================= MAIN =================
from aiohttp import web


async def start_health_server():
    """Мини-HTTP-сервер для Render health-check."""
    port = int(os.getenv("PORT", "10000"))

    async def health(request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server on 0.0.0.0:%s", port)


async def main():
    db_init()
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        logger.warning("delete_webhook: %s", e)

    await start_health_server()

    logger.info("Бот запущен. Админы: %s", ADMIN_IDS)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
