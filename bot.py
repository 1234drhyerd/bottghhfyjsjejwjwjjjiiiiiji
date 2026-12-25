import asyncio
import html
import json
import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime
from typing import Optional

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command, CommandStart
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
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

from render_table import (
    render_secret_table_image,
    render_ai_table,
    render_users_table,
    render_accounts_table,
)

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
DB_PATH = "bot.db"
MAX_HISTORY = 20

# ================= GLOBAL =================
_PENDING_CLIENTS: dict = {}   # uid -> живой TelethonClient во время логина
chat_history: dict = {}
mirror_sessions: dict = {}
authorized_admins: set = set()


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
        async with s.post(self.OAUTH, headers=headers, data={"scope": GIGA_SCOPE}, ssl=False) as r:
            if r.status != 200:
                raise RuntimeError(f"OAuth {r.status}: {await r.text()}")
            j = await r.json()
        self.token = j["access_token"]
        self.expires_at = j["expires_at"] / 1000
        return self.token

    async def chat(self, messages, model="GigaChat-2-Max", timeout=60):
        token = await self._token()
        s = await self._s()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with s.post(
            f"{self.BASE}/chat/completions",
            headers=headers,
            json={"model": model, "messages": messages},
            ssl=False,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as r:
            if r.status != 200:
                raise RuntimeError(f"GigaChat {r.status}: {(await r.text())[:300]}")
            return await r.json()

    async def download(self, file_id):
        token = await self._token()
        s = await self._s()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/jpg"}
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
            "description": "Генерирует изображение",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }]
        last_err = None
        for model in ("GigaChat-2-Max", "GigaChat-Max", "GigaChat"):
            try:
                payload = {
                    "model": model,
                    "messages": [{"role": "user", "content": f"Нарисуй: {prompt}"}],
                    "function_call": "auto",
                    "functions": funcs,
                }
                async with s.post(
                    f"{self.BASE}/chat/completions",
                    headers=headers,
                    json=payload,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as r:
                    if r.status != 200:
                        last_err = (await r.text())[:200]
                        continue
                    data = await r.json()
                msg = data["choices"][0]["message"]
                if "function_call" in msg:
                    fc = msg["function_call"]
                    try:
                        args = json.loads(fc["arguments"])
                    except Exception:
                        args = {"query": prompt}
                    payload2 = {
                        "model": model,
                        "messages": [
                            {"role": "user", "content": f"Нарисуй: {prompt}"},
                            {"role": "assistant", "content": "", "function_call": fc},
                            {"role": "function", "name": "text2image", "content": json.dumps(args)},
                        ],
                        "function_call": "auto",
                        "functions": funcs,
                    }
                    async with s.post(
                        f"{self.BASE}/chat/completions",
                        headers=headers,
                        json=payload2,
                        ssl=False,
                        timeout=aiohttp.ClientTimeout(total=120),
                    ) as r2:
                        if r2.status != 200:
                            last_err = (await r2.text())[:200]
                            continue
                        data2 = await r2.json()
                    att = data2["choices"][0]["message"].get("attachments")
                    if att:
                        return await self.download(att[0]["file_id"])
                att = msg.get("attachments")
                if att:
                    return await self.download(att[0]["file_id"])
            except Exception as e:
                last_err = str(e)
                logger.warning("img %s: %s", model, e)
        raise RuntimeError(f"Не удалось: {last_err}")

    async def generate_table_rows(self, topic):
        prompt = (
            f"Сгенерируй таблицу по теме: {topic}. "
            'Верни СТРОГО JSON-массив из 6 пар: '
            '[{"key":"КОРОТКИЙ_КЛЮЧ","value":"Значение до 20 символов"}]. '
            "Только JSON, без пояснений."
        )
        res = await self.chat([{"role": "user", "content": prompt}])
        content = res["choices"][0]["message"]["content"].strip()
        start = content.find("[")
        end = content.rfind("]")
        if start != -1 and end != -1:
            arr = json.loads(content[start:end + 1])
            rows = []
            for item in arr[:8]:
                k = str(item.get("key", "KEY")).upper()[:12]
                v = str(item.get("value", "..."))
                rows.append((k, v))
            if rows:
                return rows
        lines = [l.strip() for l in content.splitlines() if l.strip()][:6]
        return [(f"ITEM{i+1}", l[:20]) for i, l in enumerate(lines)]


giga = GigaChatClient()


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


# ================= STATES =================
class AdminStates(StatesGroup):
    waiting_password = State()
    broadcast = State()


class UserStates(StatesGroup):
    image_prompt = State()
    table_topic = State()
    render_input = State()


class AccountStates(StatesGroup):
    phone = State()
    code = State()
    password = State()


class MirrorStates(StatesGroup):
    waiting_token = State()
    waiting_reply = State()


# ================= ROUTER =================
router = Router()


def is_admin(uid):
    return uid in ADMIN_IDS or uid in authorized_admins


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
         InlineKeyboardButton(text="👥 Пользователи", callback_data="adm:users")],
        [InlineKeyboardButton(text="🖼 Рендер пользователей", callback_data="adm:render_users"),
         InlineKeyboardButton(text="🖼 Рендер аккаунтов", callback_data="adm:render_accounts")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="adm:broadcast"),
         InlineKeyboardButton(text="🌐 Аккаунты", callback_data="adm:accounts")],
        [InlineKeyboardButton(text="🖼 Рендер секретов (как скрин)", callback_data="adm:render_secrets")],
        [InlineKeyboardButton(text="🔍 Создать зеркало", callback_data="adm:mirror")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="adm:close")],
    ])


def build_secrets_rows():
    return [
        ("ADMIN_IDS", str(ADMIN_IDS[0]) if ADMIN_IDS else "—"),
        ("ADMIN_PASSWORD", ADMIN_PASSWORD),
        ("BOT_TOKEN", BOT_TOKEN),
        ("GIGACHAT_CREDENTIALS", GIGA_CREDS),
        ("TELEGRAM_API_HASH", TG_API_HASH),
        ("TELEGRAM_API_ID", str(TG_API_ID) if TG_API_ID else "—"),
    ]


# ================= GLOBAL /cancel =================
@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    sess = mirror_sessions.pop(m.from_user.id, None)
    if sess:
        try:
            sess["client"].remove_event_handler(sess["handler"])
        except Exception:
            pass
    # закрыть pending клиент если был
    pc = _PENDING_CLIENTS.pop(m.from_user.id, None)
    if pc:
        try:
            await pc.disconnect()
        except Exception:
            pass
    await m.answer("❌ Отменено")


# ================= BASIC =================
@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    save_user(m.from_user)
    await m.answer(
        f"👋 Привет, {esc(m.from_user.first_name)}!\n\n"
        "🤖 AI-бот на GigaChat.\n\n"
        "💬 Просто напиши текст — отвечу\n"
        "🖼 /image &lt;описание&gt; — картинка\n"
        "📊 /table &lt;тема&gt; — ИИ создаст таблицу и отрисует как на скрине\n"
        "🧱 /render — своя таблица KEY=VALUE\n"
        "🔄 /reset — очистить историю\n"
        "👤 /profile — профиль\n"
        "❓ /help — помощь"
    )


@router.message(Command("help"))
async def cmd_help(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        "📚 <b>Команды:</b>\n\n"
        "💬 Любой текст — чат с GigaChat\n"
        "🖼 /image &lt;описание&gt; — картинка\n"
        "📊 /table &lt;тема&gt; — ИИ-таблица\n"
        "🧱 /render — своя таблица\n"
        "🔄 /reset — сброс контекста\n"
        "👤 /profile — профиль\n"
        "🔐 /admin — админ-панель\n"
        "❌ /cancel — отмена"
    )


@router.message(Command("profile"))
async def cmd_profile(m: Message, state: FSMContext):
    await state.clear()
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
    await state.clear()
    chat_history.pop(m.from_user.id, None)
    await m.answer("🔄 История чата очищена")


# ================= IMAGE =================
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
        logger.error("img: %s", e)
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("image"))
async def cmd_image(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_blocked(m.from_user.id):
        await m.answer("⛔ Вы заблокированы")
        return
    prompt = m.text[len("/image"):].strip()
    if not prompt:
        await state.set_state(UserStates.image_prompt)
        await m.answer("🖼 Опишите, что нарисовать:")
        return
    await do_generate_image(m, prompt)


@router.message(UserStates.image_prompt, F.text & ~F.text.startswith("/"))
async def image_prompt_input(m: Message, state: FSMContext):
    await state.clear()
    await do_generate_image(m, m.text)


# ================= RENDER =================
async def do_render_custom_table(m: Message, raw_text: str):
    rows = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            rows.append((k.strip().upper()[:12], v.strip()))
        else:
            rows.append((f"KEY{len(rows)+1}", line[:24]))
    if not rows:
        await m.answer("❌ Нет строк для таблицы")
        return
    try:
        await m.bot.send_chat_action(m.chat.id, ChatAction.UPLOAD_PHOTO)
        img_bytes = render_secret_table_image(rows)
        await m.answer_photo(
            BufferedInputFile(img_bytes, filename="table_render.png"),
            caption="🖼 Таблица отрендерена",
        )
        inc_requests(m.from_user.id)
    except Exception as e:
        await m.answer(f"❌ Ошибка рендера: {esc(str(e)[:300])}")


@router.message(Command("render"))
async def cmd_render(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_blocked(m.from_user.id):
        await m.answer("⛔ Вы заблокированы")
        return
    arg = m.text[len("/render"):].strip()
    if not arg:
        await state.set_state(UserStates.render_input)
        await m.answer(
            "🧱 Отправьте строки <code>KEY=VALUE</code> (каждая с новой строки):"
        )
        return
    await do_render_custom_table(m, arg)


@router.message(UserStates.render_input, F.text & ~F.text.startswith("/"))
async def render_input_handler(m: Message, state: FSMContext):
    await state.clear()
    await do_render_custom_table(m, m.text)


async def do_ai_table(m: Message, topic: str):
    await m.bot.send_chat_action(m.chat.id, ChatAction.TYPING)
    try:
        rows = await giga.generate_table_rows(topic)
        img_bytes = render_ai_table(rows, topic)
        await m.answer_photo(
            BufferedInputFile(img_bytes, filename="ai_table.png"),
            caption=f"📊 Таблица: <b>{esc(topic[:120])}</b>",
        )
        inc_requests(m.from_user.id)
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


@router.message(Command("table"))
async def cmd_table(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_blocked(m.from_user.id):
        await m.answer("⛔ Вы заблокированы")
        return
    topic = m.text[len("/table"):].strip()
    if not topic:
        await state.set_state(UserStates.table_topic)
        await m.answer("📊 Введите тему таблицы:")
        return
    await do_ai_table(m, topic)


@router.message(UserStates.table_topic, F.text & ~F.text.startswith("/"))
async def table_topic_handler(m: Message, state: FSMContext):
    await state.clear()
    await do_ai_table(m, m.text)


# ================= ADMIN =================
@router.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    save_user(m.from_user)
    if is_admin(m.from_user.id):
        await state.clear()
        await m.answer("✅ Админ-панель", reply_markup=admin_kb())
        return
    await state.set_state(AdminStates.waiting_password)
    await m.answer("🔑 Введите пароль администратора:")


@router.message(AdminStates.waiting_password, F.text & ~F.text.startswith("/"))
async def admin_password(m: Message, state: FSMContext):
    if m.text.strip() == ADMIN_PASSWORD:
        authorized_admins.add(m.from_user.id)
        await state.clear()
        await m.answer("✅ Добро пожаловать!", reply_markup=admin_kb())
    else:
        await state.clear()
        await m.answer("❌ Неверный пароль")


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
                f"<code>{uid}</code> — @{esc(uname) if uname else '—'} — {esc(fname) if fname else '—'} ({reqs})"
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

    elif action == "render_users":
        users = get_all_users()
        png = render_users_table(users)
        await c.message.answer_photo(
            BufferedInputFile(png, filename="users_table.png"),
            caption=f"👥 Пользователи ({len(users)})",
        )
        await c.answer()

    elif action == "render_accounts":
        accs = get_accounts()
        png = render_accounts_table(accs)
        await c.message.answer_photo(
            BufferedInputFile(png, filename="accounts_table.png"),
            caption=f"🌐 Аккаунты ({len(accs)})",
        )
        await c.answer()

    elif action == "render_secrets":
        rows = build_secrets_rows()
        png = render_secret_table_image(rows)
        await c.message.answer_photo(
            BufferedInputFile(png, filename="secrets_like_screenshot.png"),
            caption="🖼 Рендер Secrets",
        )
        await c.answer()

    elif action == "broadcast":
        await state.set_state(AdminStates.broadcast)
        await c.message.answer("📢 Отправьте текст или фото для рассылки (или /cancel):")
        await c.answer()

    elif action == "accounts":
        accs = get_accounts()
        if not accs:
            txt = "🌐 <b>Аккаунты</b>\n\nПусто.\n\n/add_account — добавить"
        else:
            txt = "🌐 <b>Аккаунты:</b>\n\n"
            for a in accs:
                txt += f"#{a['id']} — {esc(a['name'])} ({esc(a['phone'])})\n"
            txt += (
                "\nКоманды:\n"
                "/add_account — добавить\n"
                "/del_account &lt;id&gt;\n"
                "/send &lt;id&gt; &lt;@username&gt; &lt;текст&gt;\n"
                "/join &lt;id&gt; &lt;ссылка&gt;\n"
                "/leave &lt;id&gt; &lt;ссылка&gt;\n"
                "/me &lt;id&gt;\n"
                "/dialogs &lt;id&gt;"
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
            await c.answer("Сначала добавьте аккаунт: /add_account", show_alert=True)
            return
        await state.set_state(MirrorStates.waiting_token)
        await c.message.answer(
            "🔑 Отправьте токен для @EtehoDroppBot (или /cancel):\n"
            "Ответы Eteho придут сюда. Отвечать: /reply &lt;текст&gt;"
        )
        await c.answer()

    elif action == "close":
        authorized_admins.discard(c.from_user.id)
        try:
            await c.message.delete()
        except Exception:
            pass
        await c.answer("Закрыто")

    else:
        await c.answer()


@router.message(AdminStates.broadcast)
async def broadcast_do(m: Message, state: FSMContext):
    if m.text == "/cancel":
        await state.clear()
        await m.answer("❌ Рассылка отменена")
        return
    if not m.text and not m.photo:
        await m.answer("❌ Отправьте текст или фото")
        return

    users = get_all_users()
    ok = fail = 0
    await m.answer(f"⏳ Рассылка на {len(users)} получателей…")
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
    await m.answer(f"✅ Готово!\nДоставлено: {ok}\nОшибок: {fail}", reply_markup=admin_kb())


# ================= ACCOUNT MANAGER =================
@router.message(Command("add_account"))
async def cmd_add_account(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    if not TG_API_ID or not TG_API_HASH:
        await m.answer("❌ Не заданы TELEGRAM_API_ID / TELEGRAM_API_HASH")
        return
    await state.set_state(AccountStates.phone)
    await m.answer("📱 Отправьте номер телефона в формате +79991234567 (или /cancel):")


@router.message(AccountStates.phone, F.text & ~F.text.startswith("/"))
async def acc_phone(m: Message, state: FSMContext):
    phone = m.text.strip()
    if not phone.startswith("+"):
        await m.answer("❌ Номер должен начинаться с +")
        return

    # Закрыть предыдущий pending если был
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

    # ГЛАВНОЕ: сохраняем ЖИВОЙ клиент
    _PENDING_CLIENTS[m.from_user.id] = client
    await state.update_data(
        phone=phone,
        phone_code_hash=sent.phone_code_hash,
    )
    await state.set_state(AccountStates.code)
    await m.answer("✅ Код отправлен в Telegram. Введите код:")


@router.message(AccountStates.code, F.text & ~F.text.startswith("/"))
async def acc_code(m: Message, state: FSMContext):
    code = m.text.strip().replace(" ", "")
    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")

    client = _PENDING_CLIENTS.get(m.from_user.id)
    if client is None:
        await m.answer("❌ Сессия потеряна. Пройди /add_account заново.")
        await state.clear()
        return

    try:
        await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
    except SessionPasswordNeededError:
        # 2FA
        await state.set_state(AccountStates.password)
        await m.answer("🔒 Введите пароль 2FA:")
        return
    except Exception as e:
        await m.answer(f"❌ Ошибка входа: {esc(str(e)[:300])}")
        return

    await _finish_add(m, state, client)


@router.message(AccountStates.password, F.text & ~F.text.startswith("/"))
async def acc_password(m: Message, state: FSMContext):
    client = _PENDING_CLIENTS.get(m.from_user.id)
    if client is None:
        await m.answer("❌ Сессия потеряна. Пройди /add_account заново.")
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

    # Сохраняем в БД
    acc_id = save_account(m.from_user.id, phone, name, session_str)

    # Кэшируем клиент в am
    am.clients[session_str] = client

    # Чистим pending
    _PENDING_CLIENTS.pop(m.from_user.id, None)

    await state.clear()
    await m.answer(
        f"✅ Аккаунт добавлен!\n"
        f"ID: <code>{acc_id}</code>\n"
        f"Имя: {esc(name)}\n"
        f"Телефон: {esc(phone)}"
    )


@router.message(Command("accounts"))
async def cmd_accounts(m: Message):
    if not is_admin(m.from_user.id):
        return
    accs = get_accounts()
    if not accs:
        await m.answer("Нет аккаунтов. /add_account")
        return
    txt = "🌐 <b>Аккаунты:</b>\n\n"
    for a in accs:
        txt += f"#{a['id']} — {esc(a['name'])} ({esc(a['phone'])})\n"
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


# ================= MIRROR =================
@router.message(Command("mirror"))
async def cmd_mirror(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    if not get_accounts():
        await m.answer("Сначала добавьте аккаунт: /add_account")
        return
    token = m.text[len("/mirror"):].strip()
    if not token:
        await state.set_state(MirrorStates.waiting_token)
        await m.answer("🔑 Отправьте токен для @EtehoDroppBot (или /cancel):")
        return
    await start_mirror_session(m, state, token)


@router.message(MirrorStates.waiting_token, F.text & ~F.text.startswith("/"))
async def mirror_token_input(m: Message, state: FSMContext):
    await start_mirror_session(m, state, m.text.strip())


async def start_mirror_session(m: Message, state: FSMContext, token: str):
    accs = get_accounts()
    if not accs:
        await state.clear()
        await m.answer("❌ Нет аккаунтов. /add_account")
        return
    acc = accs[-1]
    try:
        client = await am.get_client(acc["session"])
        eteho = await client.get_entity(ETEHO_BOT)

        # Убираем старый handler если был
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
                    f"📩 <b>Ответ от {ETEHO_BOT}:</b>\n<code>{esc(text)}</code>\n\n"
                    f"Ответить: /reply &lt;текст&gt; (напр. /reply 655428)",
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
            f"✅ Токен отправлен в {ETEHO_BOT} с аккаунта {esc(acc['name'])} (#{acc['id']}).\n"
            "Все ответы Eteho будут приходить сюда.\n"
            "Отвечайте <code>/reply &lt;текст&gt;</code> или просто пришлите код."
        )
    except Exception as e:
        await state.clear()
        await m.answer(f"❌ Ошибка запуска зеркала: {esc(str(e)[:300])}")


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


@router.message(MirrorStates.waiting_reply, F.text & ~F.text.startswith("/"))
async def mirror_reply_state(m: Message, state: FSMContext):
    sess = mirror_sessions.get(m.from_user.id)
    if not sess:
        await state.clear()
        await m.answer("Сессия зеркала не активна. /mirror")
        return
    try:
        await sess["client"].send_message(sess["eteho"], m.text.strip())
        await m.answer(f"✅ Отправлено в {ETEHO_BOT}: <code>{esc(m.text.strip())}</code>")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {esc(str(e)[:300])}")


# ================= AI CHAT (все пользователи) =================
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
        # Отправляем plain text (без HTML-парсинга)
        for i in range(0, len(answer), 4000):
            await m.answer(answer[i:i + 4000], parse_mode=None)
    except Exception as e:
        logger.error("chat: %s", e)
        await m.answer(f"❌ Ошибка GigaChat: {esc(str(e)[:300])}")


# ================= MAIN =================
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
    logger.info("Бот запущен. Админы: %s", ADMIN_IDS)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
