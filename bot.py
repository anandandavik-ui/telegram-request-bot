import asyncio
import csv
import html
import io
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, BufferedInputFile,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
    ErrorEvent
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
except ValueError:
    ADMIN_ID = 0

try:
    TIMEZONE_OFFSET_HOURS = int(os.getenv("TIMEZONE_OFFSET", "3").strip() or "3")
except ValueError:
    TIMEZONE_OFFSET_HOURS = 3

SPAM_COOLDOWN_SECONDS = 120
SLOT_TIMES = ["10:00", "12:00", "14:00", "16:00", "18:00"]
DAYS_AHEAD = 7

DEFAULT_SETTINGS = {
    "services": "Консультация, Ремонт, Другое",
    "prices_text": "💼 <b>Услуги и цены</b>\n\n• Консультация — 1 000 ₽\n• Ремонт — от 2 000 ₽\n• Другое — по договорённости",
    "contacts_text": "📞 <b>Контакты</b>\n\nТелефон: +7 999 000-00-00\nTelegram: @ваш_ник\nАдрес: укажите здесь",
    "welcome_text": "👋 Здравствуйте! Я помогу быстро оставить заявку. Выберите действие в меню ниже.",
    "photo_file_id": "",
    "start_photo_file_id": "",
    "consent_text": "Нажимая «Согласен», вы даёте согласие на обработку персональных данных.",
    "morning_sent_date": "",
    "backup_sent_date": "",
    "services_header": "Выберите услугу:",
}

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]

_last_request_time = {}
BOT_USERNAME = ""
BOT_INSTANCE = None

_menu_msgs = {}   # chat_id -> message_id (текущее меню/экран)
_has_rkb = {}     # chat_id -> bool (показана ли Reply-клавиатура)


def normalize_ru_phone(raw: str, from_contact: bool = False):
    if not raw:
        return None
    s = raw.strip()
    digits = "".join(c for c in s if c.isdigit())

    if from_contact:
        if len(digits) == 11 and digits[0] in ("7", "8") and digits[1] == "9":
            return f"+7 {digits[1:4]} {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
        return None

    if not (s.startswith("8") or s.startswith("+7") or s.startswith("7")):
        return None
    if len(digits) != 11:
        return None
    if digits[0] not in ("7", "8"):
        return None
    if digits[1] != "9":
        return None
    return f"+7 {digits[1:4]} {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def init_db():
    conn = sqlite3.connect("requests.db")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            name TEXT,
            phone TEXT,
            service TEXT,
            appointment_date TEXT,
            appointment_time TEXT,
            comment TEXT,
            admin_note TEXT DEFAULT '',
            status TEXT DEFAULT 'new',
            consent INTEGER DEFAULT 0,
            reminder_sent INTEGER DEFAULT 0,
            review_sent INTEGER DEFAULT 0,
            review_score INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER,
            text TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    migrations = [
        ("appointment_date", "TEXT"),
        ("appointment_time", "TEXT"),
        ("admin_note", "TEXT DEFAULT ''"),
        ("consent", "INTEGER DEFAULT 0"),
        ("reminder_sent", "INTEGER DEFAULT 0"),
        ("review_sent", "INTEGER DEFAULT 0"),
        ("review_score", "INTEGER DEFAULT 0"),
    ]
    for col, typedef in migrations:
        try:
            conn.execute(f"ALTER TABLE requests ADD COLUMN {col} {typedef}")
        except sqlite3.OperationalError:
            pass
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    legacy = conn.execute(
        "SELECT id, admin_note FROM requests WHERE admin_note IS NOT NULL AND admin_note != ''"
    ).fetchall()
    for req_id, old_note in legacy:
        exists = conn.execute(
            "SELECT COUNT(*) FROM notes WHERE request_id=? AND text=?",
            (req_id, old_note)
        ).fetchone()[0]
        if not exists:
            conn.execute(
                "INSERT INTO notes (request_id, text) VALUES (?, ?)",
                (req_id, old_note)
            )
    if legacy:
        conn.execute("UPDATE requests SET admin_note='' WHERE admin_note IS NOT NULL AND admin_note != ''")

    conn.commit()
    conn.close()


def get_setting(key, default=""):
    conn = sqlite3.connect("requests.db")
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    if row:
        return row[0]
    return DEFAULT_SETTINGS.get(key, default)


def set_setting(key, value):
    conn = sqlite3.connect("requests.db")
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value)
    )
    conn.commit()
    conn.close()


def get_services():
    raw = get_setting("services", "Консультация, Ремонт, Другое")
    return [s.strip() for s in raw.split(",") if s.strip()]


def get_last_request(user_id):
    conn = sqlite3.connect("requests.db")
    row = conn.execute(
        "SELECT name, phone FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (user_id,)
    ).fetchone()
    conn.close()
    return row


def get_client_history(user_id):
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, service, status, appointment_date, appointment_time, created_at "
        "FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 20",
        (user_id,)
    ).fetchall()
    conn.close()
    return rows


def get_client_requests(user_id):
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, service, appointment_date, appointment_time, status "
        "FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 10",
        (user_id,)
    ).fetchall()
    conn.close()
    return rows


def get_request_full(req_id):
    conn = sqlite3.connect("requests.db")
    row = conn.execute(
        "SELECT id, name, phone, service, appointment_date, appointment_time, status, user_id "
        "FROM requests WHERE id=?",
        (req_id,)
    ).fetchone()
    conn.close()
    return row


def add_note(req_id, text):
    conn = sqlite3.connect("requests.db")
    conn.execute(
        "INSERT INTO notes (request_id, text) VALUES (?, ?)",
        (req_id, text)
    )
    conn.commit()
    conn.close()


def get_notes(req_id):
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, text, created_at FROM notes WHERE request_id=? ORDER BY id",
        (req_id,)
    ).fetchall()
    conn.close()
    return rows


def save_request(user_id, username, name, phone, service, appointment_date, appointment_time, comment):
    conn = sqlite3.connect("requests.db")
    cur = conn.execute(
        "INSERT INTO requests "
        "(user_id, username, name, phone, service, appointment_date, appointment_time, comment, status, consent) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', 1)",
        (user_id, username, name, phone, service, appointment_date, appointment_time, comment)
    )
    req_id = cur.lastrowid
    conn.commit()
    conn.close()
    return req_id


def set_status(req_id, status):
    conn = sqlite3.connect("requests.db")
    conn.execute("UPDATE requests SET status=? WHERE id=?", (status, req_id))
    conn.commit()
    conn.close()


def get_request_user(req_id):
    conn = sqlite3.connect("requests.db")
    row = conn.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)).fetchone()
    conn.close()
    return row[0] if row else 0


def is_slot_taken(date_str, time_str):
    conn = sqlite3.connect("requests.db")
    row = conn.execute(
        "SELECT COUNT(*) FROM requests "
        "WHERE appointment_date=? AND appointment_time=? AND status != 'rejected'",
        (date_str, time_str)
    ).fetchone()
    conn.close()
    return row[0] > 0


def get_available_dates():
    today = (datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET_HOURS)).date()
    return [today + timedelta(days=i) for i in range(DAYS_AHEAD)]


def format_date_button(d, today):
    if d == today:
        return f"Сегодня, {d.day} {MONTHS[d.month-1]}"
    if d == today + timedelta(days=1):
        return f"Завтра, {d.day} {MONTHS[d.month-1]}"
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month-1]}"


def get_available_times(date_str):
    local_now = datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET_HOURS)
    today_date = local_now.date()
    chosen_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    result = []
    for t in SLOT_TIMES:
        if is_slot_taken(date_str, t):
            continue
        if chosen_date == today_date:
            hh, mm = map(int, t.split(":"))
            slot_dt = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if slot_dt <= local_now + timedelta(minutes=30):
                continue
        result.append(t)
    return result


def build_ics(req_id, name, service, d_str, t_str):
    try:
        dt_start = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H:%M")
    except Exception:
        return None
    dt_end = dt_start + timedelta(hours=1)
    fmt = "%Y%m%dT%H%M%S"
    now = datetime.utcnow().strftime(fmt) + "Z"
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//ZayavkiBot//RU\r\n"
        "CALSCALE:GREGORIAN\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:req{req_id}@zayavki-bot\r\n"
        f"DTSTAMP:{now}\r\n"
        f"DTSTART:{dt_start.strftime(fmt)}\r\n"
        f"DTEND:{dt_end.strftime(fmt)}\r\n"
        f"SUMMARY:{service}\r\n"
        f"DESCRIPTION:Заявка №{req_id} — {name}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    return ics.encode("utf-8")


def main_kb():
    rows = [
        [InlineKeyboardButton(text="📝 Оставить заявку", callback_data="new_request")],
        [
            InlineKeyboardButton(text="💼 Услуги и цены", callback_data="prices"),
            InlineKeyboardButton(text="📞 Контакты", callback_data="contacts"),
        ],
        [InlineKeyboardButton(text="📋 Мои записи", callback_data="my_requests")],
        [InlineKeyboardButton(text="❓ Помощь", callback_data="help")],
    ]
    if BOT_USERNAME:
        rows.insert(-1, [InlineKeyboardButton(
            text="📤 Поделиться ботом",
            url=f"https://t.me/share/url?url=https://t.me/{BOT_USERNAME}"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏠 В меню", callback_data="menu")]
    ])


def services_kb():
    services = get_services()
    kb = [[InlineKeyboardButton(text=s, callback_data=f"svc:{i}")] for i, s in enumerate(services)]
    kb.append([
        InlineKeyboardButton(text="← Назад", callback_data="back:main"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def name_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True, one_time_keyboard=True
    )


def phone_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Отправить мой номер", request_contact=True)],
            [KeyboardButton(text="← Назад"), KeyboardButton(text="❌ Отмена")],
        ],
        resize_keyboard=True, one_time_keyboard=True
    )


def date_kb():
    today = (datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET_HOURS)).date()
    kb = []
    for d in get_available_dates():
        kb.append([InlineKeyboardButton(
            text=format_date_button(d, today),
            callback_data=f"date:{d.isoformat()}"
        )])
    kb.append([
        InlineKeyboardButton(text="← Назад", callback_data="back:service"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def time_kb(date_str):
    times = get_available_times(date_str)
    if not times:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="← Другая дата", callback_data="back:date")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel")],
        ])
    kb = [[InlineKeyboardButton(text=t, callback_data=f"time:{date_str}:{t}")] for t in times]
    kb.append([
        InlineKeyboardButton(text="← Другая дата", callback_data="back:date"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def comment_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пропустить", callback_data="skip_comment")],
        [
            InlineKeyboardButton(text="← Назад", callback_data="back:time"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
        ],
    ])


def confirm_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Согласен и подтвердить", callback_data="confirm")],
        [
            InlineKeyboardButton(text="← Назад", callback_data="back:comment"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"),
        ],
    ])


def returning_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, использовать", callback_data="returning_yes")],
        [InlineKeyboardButton(text="✏️ Ввести заново", callback_data="returning_no")],
    ])


class Form(StatesGroup):
    returning = State()
    name = State()
    phone = State()
    service = State()
    date = State()
    time = State()
    comment = State()
    confirm = State()


class AdminForm(StatesGroup):
    edit_prices = State()
    edit_contacts = State()
    edit_services = State()
    edit_welcome = State()
    edit_consent = State()
    note = State()
    start_photo = State()


dp = Dispatcher()


def is_admin(user_id):
    return ADMIN_ID and user_id == ADMIN_ID


async def typing(chat_id: int, bot: Bot):
    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass


async def safe_delete_msg(bot: Bot, chat_id: int, message_id: int):
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def safe_delete(message: Message):
    if not message:
        return
    try:
        await message.delete()
    except Exception:
        pass


async def track_temp(state: FSMContext, message_id: int):
    data = await state.get_data()
    ids = data.get("temp_ids", [])
    if message_id not in ids:
        ids.append(message_id)
    await state.update_data(temp_ids=ids)


async def clear_temp(bot: Bot, chat_id: int, state: FSMContext, keep_id: int = None):
    data = await state.get_data()
    ids = data.get("temp_ids", [])
    for mid in ids:
        if keep_id and mid == keep_id:
            continue
        await safe_delete_msg(bot, chat_id, mid)
    await state.update_data(temp_ids=[])


async def hide_reply_kb(bot: Bot, chat_id: int):
    if _has_rkb.pop(chat_id, False):
        try:
            rm = await bot.send_message(chat_id, " ", reply_markup=ReplyKeyboardRemove())
            await asyncio.sleep(0.25)
            await safe_delete_msg(bot, chat_id, rm.message_id)
        except Exception:
            pass


async def delete_menu(bot: Bot, chat_id: int):
    mid = _menu_msgs.pop(chat_id, None)
    if mid:
        await safe_delete_msg(bot, chat_id, mid)


async def show_main_menu(bot: Bot, chat_id: int, state: FSMContext, text: str = None):
    await clear_temp(bot, chat_id, state)
    await delete_menu(bot, chat_id)
    await hide_reply_kb(bot, chat_id)

    welcome = text or get_setting("welcome_text")
    photo_id = get_setting("start_photo_file_id")
    if photo_id:
        try:
            msg = await bot.send_photo(
                chat_id, photo=photo_id, caption=welcome,
                reply_markup=main_kb(), parse_mode="HTML"
            )
            _menu_msgs[chat_id] = msg.message_id
            return msg
        except Exception:
            pass
    msg = await bot.send_message(chat_id, welcome, reply_markup=main_kb())
    _menu_msgs[chat_id] = msg.message_id
    return msg


async def set_menu_text(bot: Bot, chat_id: int, callback: CallbackQuery, text: str, reply_markup=None):
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
    except Exception:
        await delete_menu(bot, chat_id)
        msg = await bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode="HTML")
        _menu_msgs[chat_id] = msg.message_id


@dp.message(Command("start"))
async def start(message: Message, state: FSMContext, bot: Bot):
    await safe_delete(message)
    await clear_temp(bot, message.chat.id, state)
    await state.clear()
    await state.set_state(None)
    await show_main_menu(bot, message.chat.id, state)


@dp.message(Command("cancel"))
async def cancel_cmd(message: Message, state: FSMContext, bot: Bot):
    await safe_delete(message)
    await clear_temp(bot, message.chat.id, state)
    await state.clear()
    await state.set_state(None)
    await show_main_menu(
        bot, message.chat.id, state,
        text="❌ Отменено.\n\n" + get_setting("welcome_text")
    )


@dp.callback_query(F.data == "cancel")
async def cancel_btn(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.clear()
    await state.set_state(None)
    await callback.answer("Отменено")
    await show_main_menu(
        bot, chat_id, state,
        text="❌ Отменено.\n\n" + get_setting("welcome_text")
    )


@dp.callback_query(F.data == "menu")
async def menu_cb(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await callback.answer()
    await show_main_menu(bot, chat_id, state)


@dp.callback_query(F.data == "new_request")
async def new_request(callback: CallbackQuery, state: FSMContext, bot: Bot):
    current = await state.get_state()
    if current is not None:
        await callback.answer("Сначала завершите или отмените текущую заявку (/cancel)", show_alert=True)
        return
    user_id = callback.from_user.id
    now_ts = datetime.now(timezone.utc).timestamp()
    last = _last_request_time.get(user_id, 0)
    if now_ts - last < SPAM_COOLDOWN_SECONDS:
        wait = int(SPAM_COOLDOWN_SECONDS - (now_ts - last))
        await callback.answer(f"Подождите {wait} сек", show_alert=True)
        return

    chat_id = callback.message.chat.id
    await delete_menu(bot, chat_id)

    last_req = get_last_request(user_id)
    if last_req:
        name, phone = last_req
        await state.set_state(Form.returning)
        await state.update_data(prev_name=name, prev_phone=phone, temp_ids=[])
        msg = await bot.send_message(
            chat_id,
            f"Здравствуйте, {html.escape(name)}! Использовать ваши данные?\n"
            f"👤 {html.escape(name)}\n📞 {html.escape(phone)}",
            reply_markup=returning_kb()
        )
        await track_temp(state, msg.message_id)
        await callback.answer()
        return

    await state.set_state(Form.name)
    await state.update_data(temp_ids=[])
    msg = await bot.send_message(chat_id, "Как вас зовут?", reply_markup=name_kb())
    _has_rkb[chat_id] = True
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(Form.returning, F.data == "returning_yes")
async def returning_yes(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    data = await state.get_data()
    await clear_temp(bot, chat_id, state)
    await state.update_data(name=data["prev_name"], phone=data["prev_phone"])
    await state.set_state(Form.service)
    msg = await bot.send_message(chat_id, get_setting("services_header"), reply_markup=services_kb())
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(Form.returning, F.data == "returning_no")
async def returning_no(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.set_state(Form.name)
    msg = await bot.send_message(chat_id, "Как вас зовут?", reply_markup=name_kb())
    _has_rkb[chat_id] = True
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.message(Form.name)
async def get_name(message: Message, state: FSMContext, bot: Bot):
    chat_id = message.chat.id
    if message.text == "❌ Отмена":
        await safe_delete(message)
        await clear_temp(bot, chat_id, state)
        await state.clear()
        await state.set_state(None)
        await show_main_menu(bot, chat_id, state, text="❌ Отменено.\n\n" + get_setting("welcome_text"))
        return

    if not message.text:
        await safe_delete(message)
        return
    name = message.text.strip()
    if len(name) < 2:
        await safe_delete(message)
        await clear_temp(bot, chat_id, state)
        msg = await message.answer(
            "Напишите имя, минимум 2 символа.\n\nКак вас зовут?",
            reply_markup=name_kb()
        )
        _has_rkb[chat_id] = True
        await track_temp(state, msg.message_id)
        return

    await safe_delete(message)
    await clear_temp(bot, chat_id, state)
    await state.update_data(name=name)
    await state.set_state(Form.phone)
    msg = await message.answer(
        "📞 Отправьте номер кнопкой ниже или напишите его в чат:",
        reply_markup=phone_kb()
    )
    _has_rkb[chat_id] = True
    await track_temp(state, msg.message_id)


@dp.message(Form.phone)
async def get_phone(message: Message, state: FSMContext, bot: Bot):
    chat_id = message.chat.id
    if message.text == "❌ Отмена":
        await safe_delete(message)
        await clear_temp(bot, chat_id, state)
        await state.clear()
        await state.set_state(None)
        await show_main_menu(bot, chat_id, state, text="❌ Отменено.\n\n" + get_setting("welcome_text"))
        return
    if message.text == "← Назад":
        await safe_delete(message)
        await clear_temp(bot, chat_id, state)
        await state.set_state(Form.name)
        msg = await message.answer("Как вас зовут?", reply_markup=name_kb())
        _has_rkb[chat_id] = True
        await track_temp(state, msg.message_id)
        return

    from_contact = bool(message.contact and message.contact.phone_number)
    raw_phone = message.contact.phone_number if from_contact else (message.text or "")
    phone = normalize_ru_phone(raw_phone, from_contact=from_contact)

    await safe_delete(message)

    if not phone:
        await clear_temp(bot, chat_id, state)
        msg = await bot.send_message(
            chat_id,
            "❌ Неверный номер. Попробуйте ещё раз:\n\n"
            "📞 Отправьте номер кнопкой ниже или напишите его в чат:",
            reply_markup=phone_kb()
        )
        _has_rkb[chat_id] = True
        await track_temp(state, msg.message_id)
        return

    await clear_temp(bot, chat_id, state)
    await hide_reply_kb(bot, chat_id)
    await state.update_data(phone=phone)
    await state.set_state(Form.service)
    msg = await bot.send_message(
        chat_id,
        "✅ Номер сохранён.\n\n" + get_setting("services_header"),
        reply_markup=services_kb()
    )
    await track_temp(state, msg.message_id)


@dp.callback_query(Form.service, F.data.startswith("svc:"))
async def get_service(callback: CallbackQuery, state: FSMContext, bot: Bot):
    idx = int(callback.data.split(":")[1])
    services = get_services()
    if idx >= len(services):
        await callback.answer("Услуга не найдена")
        return
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.update_data(service=services[idx])
    await state.set_state(Form.date)
    msg = await bot.send_message(chat_id, "Выберите дату:", reply_markup=date_kb())
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(Form.date, F.data.startswith("date:"))
async def get_date(callback: CallbackQuery, state: FSMContext, bot: Bot):
    date_str = callback.data.split(":", 1)[1]
    times = get_available_times(date_str)
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)

    if not times:
        msg = await bot.send_message(
            chat_id,
            "На эту дату нет свободных слотов. Выберите другую.",
            reply_markup=date_kb()
        )
        await track_temp(state, msg.message_id)
        await callback.answer()
        return

    await state.update_data(appointment_date=date_str)
    await state.set_state(Form.time)
    msg = await bot.send_message(
        chat_id,
        f"Выберите время на {date_str}:",
        reply_markup=time_kb(date_str)
    )
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(Form.time, F.data.startswith("time:"))
async def get_time(callback: CallbackQuery, state: FSMContext, bot: Bot):
    parts = callback.data.split(":")
    date_str, time_str = parts[1], parts[2]
    if is_slot_taken(date_str, time_str):
        await callback.answer("Этот слот уже заняли. Выберите другой.", show_alert=True)
        return
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.update_data(appointment_time=time_str)
    await state.set_state(Form.comment)
    msg = await bot.send_message(
        chat_id,
        "Комментарий? Если нет — нажмите «Пропустить».",
        reply_markup=comment_kb()
    )
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(Form.comment, F.data == "skip_comment")
async def skip_comment(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.update_data(comment="-")
    await show_confirm(bot, chat_id, state)
    await callback.answer()


@dp.message(Form.comment)
async def get_comment(message: Message, state: FSMContext, bot: Bot):
    chat_id = message.chat.id
    if not message.text:
        await safe_delete(message)
        return
    comment = message.text.strip() or "-"
    await safe_delete(message)
    await clear_temp(bot, chat_id, state)
    await state.update_data(comment=comment)
    await show_confirm(bot, chat_id, state)


async def show_confirm(bot: Bot, chat_id: int, state: FSMContext):
    data = await state.get_data()
    await state.set_state(Form.confirm)
    consent = get_setting("consent_text")
    text = (
        "Проверьте заявку:\n\n"
        f"👤 Имя: {html.escape(data['name'])}\n"
        f"📞 Телефон: {html.escape(data['phone'])}\n"
        f"💼 Услуга: {html.escape(data['service'])}\n"
        f"📅 Дата: {data['appointment_date']}\n"
        f"🕒 Время: {data['appointment_time']}\n"
        f"💬 Комментарий: {html.escape(data['comment'])}\n\n"
        f"⚠️ {html.escape(consent)}\n\n"
        "Подтвердить?"
    )
    msg = await bot.send_message(chat_id, text, reply_markup=confirm_kb())
    await track_temp(state, msg.message_id)


@dp.callback_query(Form.confirm, F.data == "confirm")
async def confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    user_id = callback.from_user.id
    username = callback.from_user.username or ""
    chat_id = callback.message.chat.id

    if is_slot_taken(data["appointment_date"], data["appointment_time"]):
        await callback.answer("Слот только что заняли. Выберите другой.", show_alert=True)
        await clear_temp(bot, chat_id, state)
        await state.set_state(Form.date)
        msg = await bot.send_message(chat_id, "Выберите дату:", reply_markup=date_kb())
        await track_temp(state, msg.message_id)
        return

    req_id = save_request(
        user_id, username,
        data["name"], data["phone"], data["service"],
        data["appointment_date"], data["appointment_time"], data["comment"]
    )
    _last_request_time[user_id] = datetime.now(timezone.utc).timestamp()

    await clear_temp(bot, chat_id, state, keep_id=callback.message.message_id)
    await state.clear()
    await state.set_state(None)

    final_text = f"✅ Заявка №{req_id} принята! Мы свяжемся с вами."
    final_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📅 Добавить в календарь", callback_data=f"cal:{req_id}")],
        [InlineKeyboardButton(text="🏠 В меню", callback_data="menu")],
    ])
    try:
        await callback.message.edit_text(final_text, reply_markup=final_kb)
        _menu_msgs[chat_id] = callback.message.message_id
    except Exception:
        await safe_delete_msg(bot, chat_id, callback.message.message_id)
        msg = await bot.send_message(chat_id, final_text, reply_markup=final_kb)
        _menu_msgs[chat_id] = msg.message_id

    await callback.answer("Заявка принята")

    if ADMIN_ID:
        conn = sqlite3.connect("requests.db")
        prev_count = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE user_id=? AND id != ?",
            (user_id, req_id)
        ).fetchone()[0]
        last_prev = conn.execute(
            "SELECT service FROM requests WHERE user_id=? AND id != ? ORDER BY id DESC LIMIT 1",
            (user_id, req_id)
        ).fetchone()
        conn.close()

        crm = ""
        if prev_count > 0:
            last_service = last_prev[0] if last_prev else "—"
            crm = (
                f"\n📊 Клиент уже обращался: {prev_count} раз(а), "
                f"последняя услуга: {html.escape(last_service)}"
            )
        user_line = f"@{username}" if username else f"ID {user_id}"
        digits = "".join(c for c in data['phone'] if c.isdigit())

        admin_text = (
            f"🔔 <b>Новая заявка #{req_id}</b>\n\n"
            f"👤 <b>Имя:</b> {html.escape(data['name'])}\n"
            f"📞 <b>Телефон:</b> {html.escape(data['phone'])}\n"
            f"💼 <b>Услуга:</b> {html.escape(data['service'])}\n"
            f"📅 <b>Дата:</b> {data['appointment_date']}\n"
            f"🕒 <b>Время:</b> {data['appointment_time']}\n"
            f"💬 <b>Комментарий:</b> {html.escape(data['comment'])}\n"
            f"👤 <b>Клиент:</b> {html.escape(user_line)}"
            f"{crm}"
        )
        admin_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Написать клиенту", url=f"tg://user?id={user_id}")],
            [
                InlineKeyboardButton(text="📋 Скопировать номер", callback_data=f"copy_phone:{req_id}"),
                InlineKeyboardButton(text="🟢 WhatsApp", url=f"https://wa.me/{digits}"),
            ],
            [
                InlineKeyboardButton(text="💼 В работу", callback_data=f"adm:take:{req_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm:reject:{req_id}"),
            ],
            [
                InlineKeyboardButton(text="📝 + Заметка", callback_data=f"adm:note:{req_id}"),
                InlineKeyboardButton(text="📋 Заметки", callback_data=f"adm:notes:{req_id}"),
            ],
            [InlineKeyboardButton(text="📊 История", callback_data=f"adm:hist:{user_id}")],
        ])
        await bot.send_message(ADMIN_ID, admin_text, reply_markup=admin_kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("copy_phone:"))
async def copy_phone(callback: CallbackQuery):
    req_id = int(callback.data.split(":")[1])
    row = get_request_full(req_id)
    if not row:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    await callback.message.answer(
        f"📞 Номер клиента #{req_id}:\n<code>{html.escape(row[2])}</code>",
        parse_mode="HTML"
    )
    await callback.answer("Номер отправлен — нажмите, чтобы скопировать")


@dp.callback_query(F.data.startswith("cal:"))
async def calendar_ics(callback: CallbackQuery):
    req_id = int(callback.data.split(":")[1])
    row = get_request_full(req_id)
    if not row or row[7] != callback.from_user.id:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    data = build_ics(row[0], row[1], row[3], row[4], row[5])
    if not data:
        await callback.answer("Не удалось создать файл", show_alert=True)
        return
    file = BufferedInputFile(data, filename=f"zayavka_{req_id}.ics")
    await callback.message.answer_document(file, caption="📅 Файл для календаря")
    await callback.answer("Файл отправлен")


@dp.callback_query(F.data == "my_requests")
async def my_requests(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    user_id = callback.from_user.id
    rows = get_client_requests(user_id)
    if not rows:
        await callback.answer("У вас пока нет заявок", show_alert=True)
        return
    icons = {"new": "🆕", "taken": "🛠", "done": "✅", "rejected": "❌"}
    lines = ["📋 <b>Ваши заявки:</b>"]
    kb = []
    for r in rows:
        icon = icons.get(r[4], "•")
        lines.append(
            f"{icon} <b>#{r[0]}</b> | {html.escape(r[1])}\n"
            f"   {r[2] or '-'} {r[3] or ''}"
        )
        if r[4] in ("new", "taken"):
            kb.append([InlineKeyboardButton(
                text=f"❌ Отменить #{r[0]}",
                callback_data=f"cancel_req:{r[0]}"
            )])
    kb.append([InlineKeyboardButton(text="🏠 В меню", callback_data="menu")])
    await set_menu_text(bot, chat_id, callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))
    await callback.answer()


@dp.callback_query(F.data.startswith("cancel_req:"))
async def cancel_req(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    req_id = int(callback.data.split(":")[1])
    row = get_request_full(req_id)
    if not row or row[7] != callback.from_user.id:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if row[6] not in ("new", "taken"):
        await callback.answer("Эту заявку уже нельзя отменить", show_alert=True)
        return
    set_status(req_id, "rejected")
    await callback.answer("Заявка отменена")
    if ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"❌ <b>Клиент отменил заявку #{req_id}</b>\n"
                f"👤 {html.escape(row[1])} | 📞 {html.escape(row[2])}\n"
                f"💼 {html.escape(row[3])} | {row[4] or '-'} {row[5] or ''}",
                parse_mode="HTML"
            )
        except Exception:
            pass
    # Обновляем список заявок
    user_id = callback.from_user.id
    rows = get_client_requests(user_id)
    icons = {"new": "🆕", "taken": "🛠", "done": "✅", "rejected": "❌"}
    lines = ["📋 <b>Ваши заявки:</b>"]
    kb = []
    for r in rows:
        icon = icons.get(r[4], "•")
        lines.append(
            f"{icon} <b>#{r[0]}</b> | {html.escape(r[1])}\n"
            f"   {r[2] or '-'} {r[3] or ''}"
        )
        if r[4] in ("new", "taken"):
            kb.append([InlineKeyboardButton(
                text=f"❌ Отменить #{r[0]}",
                callback_data=f"cancel_req:{r[0]}"
            )])
    kb.append([InlineKeyboardButton(text="🏠 В меню", callback_data="menu")])
    await set_menu_text(bot, chat_id, callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb))


@dp.callback_query(F.data == "back:main")
async def back_main(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.clear()
    await state.set_state(None)
    await callback.answer()
    await show_main_menu(bot, chat_id, state)


@dp.callback_query(F.data == "back:service")
async def back_service(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.set_state(Form.service)
    msg = await bot.send_message(chat_id, get_setting("services_header"), reply_markup=services_kb())
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(F.data == "back:date")
async def back_date(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.set_state(Form.date)
    msg = await bot.send_message(chat_id, "Выберите дату:", reply_markup=date_kb())
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(F.data == "back:time")
async def back_time(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    data = await state.get_data()
    date_str = data.get("appointment_date")
    await clear_temp(bot, chat_id, state)
    if not date_str:
        await state.set_state(Form.date)
        msg = await bot.send_message(chat_id, "Выберите дату:", reply_markup=date_kb())
        await track_temp(state, msg.message_id)
        await callback.answer()
        return
    await state.set_state(Form.time)
    msg = await bot.send_message(
        chat_id,
        f"Выберите время на {date_str}:",
        reply_markup=time_kb(date_str)
    )
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(F.data == "back:comment")
async def back_comment(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await clear_temp(bot, chat_id, state)
    await state.set_state(Form.comment)
    msg = await bot.send_message(
        chat_id,
        "Комментарий? Если нет — нажмите «Пропустить».",
        reply_markup=comment_kb()
    )
    await track_temp(state, msg.message_id)
    await callback.answer()


@dp.callback_query(F.data == "prices")
async def prices(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    photo_id = get_setting("photo_file_id")
    text = get_setting("prices_text")
    if photo_id:
        await delete_menu(bot, chat_id)
        try:
            msg = await bot.send_photo(
                chat_id, photo=photo_id, caption=text,
                reply_markup=back_to_menu_kb(), parse_mode="HTML"
            )
            _menu_msgs[chat_id] = msg.message_id
        except Exception:
            await set_menu_text(bot, chat_id, callback, text, back_to_menu_kb())
    else:
        await set_menu_text(bot, chat_id, callback, text, back_to_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "contacts")
async def contacts(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await set_menu_text(bot, chat_id, callback, get_setting("contacts_text"), back_to_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "help")
async def help_cb(callback: CallbackQuery, state: FSMContext, bot: Bot):
    chat_id = callback.message.chat.id
    await set_menu_text(
        bot, chat_id, callback,
        "Нажмите «📝 Оставить заявку» и ответьте на вопросы.\n"
        "Чтобы прервать заполнение — /cancel.",
        back_to_menu_kb()
    )
    await callback.answer()


@dp.message(StateFilter(Form.service, Form.date, Form.time, Form.confirm, Form.returning))
async def wrong_input(message: Message):
    await safe_delete(message)


@dp.callback_query(F.data.startswith("adm:"))
async def admin_action(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа")
        return
    parts = callback.data.split(":")
    action = parts[1]

    if action == "take":
        req_id = int(parts[2])
        set_status(req_id, "taken")
        row = get_request_full(req_id)
        user_id = row[7] if row else 0
        digits = "".join(c for c in (row[2] if row else "") if c.isdigit())
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Написать клиенту", url=f"tg://user?id={user_id}")],
            [
                InlineKeyboardButton(text="📋 Скопировать номер", callback_data=f"copy_phone:{req_id}"),
                InlineKeyboardButton(text="🟢 WhatsApp", url=f"https://wa.me/{digits}"),
            ],
            [InlineKeyboardButton(text="✅ Закрыть заявку", callback_data=f"adm:close:{req_id}")],
            [
                InlineKeyboardButton(text="📝 + Заметка", callback_data=f"adm:note:{req_id}"),
                InlineKeyboardButton(text="📋 Заметки", callback_data=f"adm:notes:{req_id}"),
            ],
        ])
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await callback.answer("Заявка взята в работу")
        if user_id:
            try:
                await bot.send_message(user_id, f"💼 Ваша заявка №{req_id} взята в работу.")
            except Exception:
                pass

    elif action == "close":
        req_id = int(parts[2])
        set_status(req_id, "done")
        row = get_request_full(req_id)
        user_id = row[7] if row else 0
        digits = "".join(c for c in (row[2] if row else "") if c.isdigit())
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Написать клиенту", url=f"tg://user?id={user_id}")],
            [
                InlineKeyboardButton(text="📋 Скопировать номер", callback_data=f"copy_phone:{req_id}"),
                InlineKeyboardButton(text="🟢 WhatsApp", url=f"https://wa.me/{digits}"),
            ],
            [InlineKeyboardButton(text="✅ Заявка закрыта", callback_data="noop")],
            [
                InlineKeyboardButton(text="📝 + Заметка", callback_data=f"adm:note:{req_id}"),
                InlineKeyboardButton(text="📋 Заметки", callback_data=f"adm:notes:{req_id}"),
            ],
        ])
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await callback.answer("Заявка закрыта ✅")
        if user_id:
            try:
                await bot.send_message(user_id, f"✅ Ваша заявка №{req_id} закрыта. Спасибо, что обратились!")
            except Exception:
                pass

    elif action == "reject":
        req_id = int(parts[2])
        set_status(req_id, "rejected")
        row = get_request_full(req_id)
        user_id = row[7] if row else 0
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отклонено", callback_data="noop")],
        ])
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await callback.answer("Отмечено: отклонено")
        if user_id:
            try:
                await bot.send_message(user_id, f"❌ К сожалению, заявка №{req_id} отклонена. Свяжитесь с нами, если это ошибка.")
            except Exception:
                pass

    elif action == "note":
        req_id = int(parts[2])
        current = await state.get_state()
        if current == AdminForm.note.state:
            await callback.answer("Вы уже вводите заметку. Напишите текст в чат.", show_alert=True)
            return
        await state.set_state(AdminForm.note)
        await state.update_data(note_req_id=req_id)
        await callback.message.answer(
            f"Введите заметку к заявке #{req_id} (она добавится в список):"
        )
        await callback.answer()

    elif action == "notes":
        req_id = int(parts[2])
        notes = get_notes(req_id)
        if not notes:
            await callback.answer("Заметок пока нет", show_alert=True)
            return
        lines = [f"📋 <b>Заметки к заявке #{req_id}:</b>"]
        for nid, text, created in notes:
            lines.append(f"#{nid} [{created}] {html.escape(text)}")
        await callback.message.answer("\n".join(lines), parse_mode="HTML")
        await callback.answer()

    elif action == "hist":
        user_id = int(parts[2])
        history = get_client_history(user_id)
        if not history:
            await callback.answer("История пуста")
            return
        lines = [f"📊 <b>История клиента ID {user_id}:</b>"]
        for h in history[:15]:
            lines.append(
                f"#{h[0]} | {html.escape(h[1] or '-')} | {h[2]} | "
                f"{h[3] or '-'} {h[4] or ''} | {h[5]}"
            )
        await callback.message.answer("\n".join(lines), parse_mode="HTML")
        await callback.answer()


@dp.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery):
    await callback.answer("Статус уже обновлён")


@dp.message(AdminForm.note)
async def save_note(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if message.text and message.text.startswith("/"):
        await state.clear()
        await state.set_state(None)
        await message.answer("Ввод заметки отменён. Отправьте команду ещё раз.")
        return
    data = await state.get_data()
    req_id = data.get("note_req_id")
    note = (message.text or "").strip()[:500]
    await state.clear()
    await state.set_state(None)
    if not req_id or not note:
        await message.answer("Заметка отменена (пустой текст).")
        return
    add_note(req_id, note)
    total = len(get_notes(req_id))
    await message.answer(f"✅ Заметка сохранена к заявке #{req_id}. Всего заметок: {total}")


@dp.message(Command("admin"))
async def admin_list(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, name, phone, service, appointment_date, appointment_time, status "
        "FROM requests ORDER BY id DESC LIMIT 10"
    ).fetchall()
    conn.close()
    if not rows:
        await message.answer("Заявок пока нет.")
        return
    icons = {"new": "🆕", "taken": "🛠", "done": "✅", "rejected": "❌"}
    lines = ["📋 <b>Последние заявки:</b>"]
    for r in rows:
        icon = icons.get(r[6], "•")
        lines.append(
            f"{icon} <b>#{r[0]}</b> | {html.escape(r[1])} | {html.escape(r[2])}\n"
            f"   {html.escape(r[3])} | {r[4] or '-'} {r[5] or ''}"
        )
        notes = get_notes(r[0])
        for nid, text, created in notes:
            lines.append(f"   📝 #{nid} [{created}] {html.escape(text)}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("active"))
async def active_list(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, name, phone, service, appointment_date, appointment_time, status "
        "FROM requests WHERE status IN ('new','taken') ORDER BY id DESC LIMIT 20"
    ).fetchall()
    conn.close()
    if not rows:
        await message.answer("🎉 Активных заявок нет — все обработаны!")
        return
    icons = {"new": "🆕", "taken": "🛠"}
    lines = ["🔥 <b>Активные заявки:</b>"]
    for r in rows:
        icon = icons.get(r[6], "•")
        lines.append(
            f"{icon} <b>#{r[0]}</b> | {html.escape(r[1])} | {html.escape(r[2])}\n"
            f"   {html.escape(r[3])} | {r[4] or '-'} {r[5] or ''}"
        )
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stats"))
async def stats_cmd(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    conn = sqlite3.connect("requests.db")
    total = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    new = conn.execute("SELECT COUNT(*) FROM requests WHERE status='new'").fetchone()[0]
    taken = conn.execute("SELECT COUNT(*) FROM requests WHERE status='taken'").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM requests WHERE status='done'").fetchone()[0]
    rejected = conn.execute("SELECT COUNT(*) FROM requests WHERE status='rejected'").fetchone()[0]
    today_str = (datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET_HOURS)).date().isoformat()
    today_count = conn.execute(
        "SELECT COUNT(*) FROM requests WHERE date(created_at) = ?", (today_str,)
    ).fetchone()[0]
    conn.close()
    text = (
        f"📊 <b>Статистика</b>\n\n"
        f"Всего: <b>{total}</b>\n"
        f"🆕 Новых: {new}\n"
        f"🛠 В работе: {taken}\n"
        f"✅ Закрыто: {done}\n"
        f"❌ Отклонено: {rejected}\n"
        f"📅 Сегодня: {today_count}"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("export"))
async def export_cmd(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, created_at, user_id, username, name, phone, service, "
        "appointment_date, appointment_time, comment, admin_note, status, consent "
        "FROM requests ORDER BY id"
    ).fetchall()
    conn.close()
    if not rows:
        await message.answer("Заявок нет.")
        return
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "id", "created_at", "user_id", "username", "name", "phone", "service",
        "appointment_date", "appointment_time", "comment", "admin_note", "status", "consent"
    ])
    for r in rows:
        writer.writerow(r)
    data = buf.getvalue().encode("utf-8-sig")
    file = BufferedInputFile(
        data,
        filename=f"requests_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    )
    await message.answer_document(file, caption=f"Экспорт заявок: {len(rows)} шт.")


@dp.message(Command("backup"))
async def backup_cmd(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    try:
        with open("requests.db", "rb") as f:
            data = f.read()
    except Exception as e:
        await message.answer(f"Не удалось прочитать базу: {e}")
        return
    file = BufferedInputFile(
        data,
        filename=f"requests_backup_{datetime.now().strftime('%Y%m%d_%H%M')}.db"
    )
    await message.answer_document(file, caption="🗄 Резервная копия базы")


@dp.message(Command("settings"))
async def settings_cmd(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    text = (
        f"⚙️ <b>Настройки</b>\n\n"
        f"<b>Услуги:</b> {html.escape(get_setting('services'))}\n"
        f"<b>Фото цен:</b> {'есть' if get_setting('photo_file_id') else 'нет'}\n"
        f"<b>Фото /start:</b> {'есть' if get_setting('start_photo_file_id') else 'нет'}\n\n"
        f"Команды:\n"
        f"/admin — последние 10 заявок\n"
        f"/active — только активные заявки\n"
        f"/stats — статистика\n"
        f"/export — выгрузка CSV\n"
        f"/backup — резервная копия базы\n"
        f"/edit_services — список услуг через запятую\n"
        f"/edit_prices — текст цен\n"
        f"/edit_contacts — контакты\n"
        f"/edit_welcome — приветствие\n"
        f"/edit_consent — текст согласия\n"
        f"/set_photo — фото для «Услуги и цены»\n"
        f"/del_photo — удалить фото цен\n"
        f"/set_start_photo — фото при /start\n"
        f"/del_start_photo — удалить фото /start"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("edit_services"))
async def edit_services_cmd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminForm.edit_services)
    await message.answer("Отправьте список услуг через запятую.\nНапример: Стрижка, Борода, Комплекс")


@dp.message(AdminForm.edit_services)
async def save_services(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    value = (message.text or "").strip()
    if not value:
        await message.answer("Пустое значение. Попробуйте ещё раз.")
        return
    set_setting("services", value)
    await state.clear()
    await state.set_state(None)
    await message.answer("✅ Услуги обновлены.")


@dp.message(Command("edit_prices"))
async def edit_prices_cmd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminForm.edit_prices)
    await message.answer("Отправьте новый текст для «Услуги и цены». Поддерживается HTML (<b>, <i>).")


@dp.message(AdminForm.edit_prices)
async def save_prices(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    value = (message.text or "").strip()
    if not value:
        await message.answer("Пустое значение.")
        return
    set_setting("prices_text", value)
    await state.clear()
    await state.set_state(None)
    await message.answer("✅ Текст цен обновлён.")


@dp.message(Command("edit_contacts"))
async def edit_contacts_cmd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminForm.edit_contacts)
    await message.answer("Отправьте новый текст для «Контакты». Поддерживается HTML.")


@dp.message(AdminForm.edit_contacts)
async def save_contacts(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    value = (message.text or "").strip()
    if not value:
        await message.answer("Пустое значение.")
        return
    set_setting("contacts_text", value)
    await state.clear()
    await state.set_state(None)
    await message.answer("✅ Контакты обновлены.")


@dp.message(Command("edit_welcome"))
async def edit_welcome_cmd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminForm.edit_welcome)
    await message.answer("Отправьте новый текст приветствия (после /start).")


@dp.message(AdminForm.edit_welcome)
async def save_welcome(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    value = (message.text or "").strip()
    if not value:
        await message.answer("Пустое значение.")
        return
    set_setting("welcome_text", value)
    await state.clear()
    await state.set_state(None)
    await message.answer("✅ Приветствие обновлено.")


@dp.message(Command("edit_consent"))
async def edit_consent_cmd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminForm.edit_consent)
    await message.answer("Отправьте новый текст согласия на обработку данных.")


@dp.message(AdminForm.edit_consent)
async def save_consent(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    value = (message.text or "").strip()
    if not value:
        await message.answer("Пустое значение.")
        return
    set_setting("consent_text", value)
    await state.clear()
    await state.set_state(None)
    await message.answer("✅ Текст согласия обновлён.")


@dp.message(Command("set_photo"))
async def set_photo_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("Отправьте фото для раздела «Услуги и цены».")


@dp.message(F.photo, StateFilter(None))
async def save_photo(message: Message):
    if not is_admin(message.from_user.id):
        return
    file_id = message.photo[-1].file_id
    set_setting("photo_file_id", file_id)
    await message.answer("✅ Фото сохранено. Оно появится в разделе «Услуги и цены».")


@dp.message(Command("del_photo"))
async def del_photo_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    set_setting("photo_file_id", "")
    await message.answer("🗑 Фото удалено.")


@dp.message(Command("set_start_photo"))
async def set_start_photo_cmd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminForm.start_photo)
    await message.answer("Отправьте фото, которое будет показываться при /start.")


@dp.message(F.photo, AdminForm.start_photo)
async def save_start_photo(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    file_id = message.photo[-1].file_id
    set_setting("start_photo_file_id", file_id)
    await state.clear()
    await state.set_state(None)
    await message.answer("✅ Фото /start сохранено.")


@dp.message(Command("del_start_photo"))
async def del_start_photo_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    set_setting("start_photo_file_id", "")
    await message.answer("🗑 Фото /start удалено.")


async def send_db_backup(bot: Bot):
    if not ADMIN_ID:
        return
    try:
        with open("requests.db", "rb") as f:
            data = f.read()
    except Exception:
        return
    file = BufferedInputFile(
        data,
        filename=f"auto_backup_{datetime.now().strftime('%Y%m%d')}.db"
    )
    try:
        await bot.send_document(ADMIN_ID, file, caption="🗄 Автобэкап базы")
    except Exception:
        pass


async def process_reminders(bot: Bot):
    local_now = datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET_HOURS)

    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, user_id, service, appointment_date, appointment_time "
        "FROM requests "
        "WHERE status IN ('new','taken') AND reminder_sent=0 "
        "AND appointment_date IS NOT NULL AND appointment_time IS NOT NULL"
    ).fetchall()
    conn.close()

    for r in rows:
        req_id, user_id, service, d_str, t_str = r
        try:
            appointment = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        delta = appointment - local_now
        if timedelta(minutes=55) <= delta <= timedelta(minutes=65):
            try:
                await bot.send_message(
                    user_id,
                    f"🔔 Напоминание: сегодня в {t_str} у вас «{service}».\n"
                    f"Если планы изменились — просто ответьте нам."
                )
            except Exception:
                pass
            conn = sqlite3.connect("requests.db")
            conn.execute("UPDATE requests SET reminder_sent=1 WHERE id=?", (req_id,))
            conn.commit()
            conn.close()

    conn = sqlite3.connect("requests.db")
    review_rows = conn.execute(
        "SELECT id, user_id, service, appointment_date, appointment_time "
        "FROM requests "
        "WHERE status IN ('taken','done') AND review_sent=0 "
        "AND appointment_date IS NOT NULL AND appointment_time IS NOT NULL"
    ).fetchall()
    conn.close()
    for r in review_rows:
        req_id, user_id, service, d_str, t_str = r
        try:
            appointment = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if local_now >= appointment + timedelta(days=1):
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=str(i), callback_data=f"review:{req_id}:{i}") for i in (1, 2, 3, 4, 5)]
            ])
            try:
                await bot.send_message(
                    user_id,
                    f"⭐ Оцените обслуживание по заявке №{req_id} («{service}») от 1 до 5:",
                    reply_markup=kb
                )
            except Exception:
                pass
            conn = sqlite3.connect("requests.db")
            conn.execute("UPDATE requests SET review_sent=1 WHERE id=?", (req_id,))
            conn.commit()
            conn.close()

    today_str = local_now.date().isoformat()

    if get_setting("morning_sent_date", "") != today_str and local_now.hour >= 9:
        conn = sqlite3.connect("requests.db")
        rows = conn.execute(
            "SELECT name, phone, service, appointment_time "
            "FROM requests WHERE appointment_date=? AND status != 'rejected' "
            "ORDER BY appointment_time",
            (today_str,)
        ).fetchall()
        conn.close()
        if rows:
            lines = [f"☀️ <b>Записи на сегодня ({today_str}):</b>"]
            for r in rows:
                lines.append(
                    f"🕒 {r[3]} — {html.escape(r[0])} ({html.escape(r[2])}), {html.escape(r[1])}"
                )
            try:
                await bot.send_message(ADMIN_ID, "\n".join(lines), parse_mode="HTML")
            except Exception:
                pass
        set_setting("morning_sent_date", today_str)

    if get_setting("backup_sent_date", "") != today_str and local_now.hour >= 3:
        await send_db_backup(bot)
        set_setting("backup_sent_date", today_str)


@dp.callback_query(F.data.startswith("review:"))
async def review_cb(callback: CallbackQuery, bot: Bot):
    parts = callback.data.split(":")
    req_id = int(parts[1])
    score = int(parts[2])
    conn = sqlite3.connect("requests.db")
    conn.execute("UPDATE requests SET review_score=? WHERE id=?", (score, req_id))
    conn.commit()
    conn.close()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer(f"Спасибо за оценку! Вы поставили {score}/5 ⭐")
    await callback.answer("Спасибо!")
    if ADMIN_ID:
        stars = "⭐" * score
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⭐ Клиент оценил заявку #{req_id}: {score}/5 {stars}"
            )
        except Exception:
            pass


@dp.errors()
async def errors_handler(event: ErrorEvent):
    if ADMIN_ID and BOT_INSTANCE:
        try:
            await BOT_INSTANCE.send_message(
                ADMIN_ID,
                f"⚠️ Ошибка в боте:\n{type(event.exception).__name__}: {event.exception}"
            )
        except Exception:
            pass
    return True


async def reminder_loop(bot: Bot):
    while True:
        try:
            await process_reminders(bot)
        except Exception as e:
            print(f"Reminder error: {e}")
        await asyncio.sleep(60)


async def main():
    global BOT_USERNAME, BOT_INSTANCE
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")
    init_db()
    bot = Bot(token=TOKEN)
    BOT_INSTANCE = bot
    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username or ""
    except Exception:
        BOT_USERNAME = ""
    asyncio.create_task(reminder_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
