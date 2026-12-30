import asyncio
import html
import os
import sqlite3

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
except ValueError:
    ADMIN_ID = 0

SERVICES = ["Консультация", "Ремонт", "Другое"]

PRICES_TEXT = (
    "💼 <b>Услуги и цены</b>\n\n"
    "• Консультация — 1 000 ₽\n"
    "• Ремонт — от 2 000 ₽\n"
    "• Другое — по договорённости\n\n"
    "Нажмите «Оставить заявку», чтобы мы связались с вами."
)

CONTACTS_TEXT = (
    "📞 <b>Контакты</b>\n\n"
    "Телефон: +7 999 000-00-00\n"
    "Telegram: @ваш_ник\n"
    "Адрес: укажите здесь"
)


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
            preferred_time TEXT,
            comment TEXT,
            status TEXT DEFAULT 'new',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    for col, default in [
        ("preferred_time", "TEXT"),
        ("status", "TEXT DEFAULT 'new'"),
    ]:
        try:
            conn.execute(f"ALTER TABLE requests ADD COLUMN {col} {default}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    conn.close()


def save_request(user_id, username, name, phone, service, preferred_time, comment):
    conn = sqlite3.connect("requests.db")
    cur = conn.execute(
        "INSERT INTO requests "
        "(user_id, username, name, phone, service, preferred_time, comment, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'new')",
        (user_id, username, name, phone, service, preferred_time, comment)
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


def get_request(req_id):
    conn = sqlite3.connect("requests.db")
    row = conn.execute(
        "SELECT user_id, name, phone, service FROM requests WHERE id=?",
        (req_id,)
    ).fetchone()
    conn.close()
    return row


def main_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Оставить заявку", callback_data="new_request")],
        [
            InlineKeyboardButton(text="💼 Услуги и цены", callback_data="prices"),
            InlineKeyboardButton(text="📞 Контакты", callback_data="contacts"),
        ],
        [InlineKeyboardButton(text="❓ Помощь", callback_data="help")],
    ])


def services_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=s, callback_data=f"svc:{i}")]
        for i, s in enumerate(SERVICES)
    ])


def phone_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True
    )


def skip_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пропустить", callback_data="skip_comment")]
    ])


def confirm_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Подтвердить", callback_data="confirm"),
            InlineKeyboardButton(text="✏️ Отмена", callback_data="cancel"),
        ]
    ])


class Form(StatesGroup):
    name = State()
    phone = State()
    service = State()
    time = State()
    comment = State()
    confirm = State()


dp = Dispatcher()


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "👋 Здравствуйте! Я помогу быстро оставить заявку. "
        "Выберите действие в меню ниже.",
        reply_markup=main_kb()
    )


@dp.message(Command("cancel"))
async def cancel_cmd(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Заполнение отменено. Вы снова в главном меню.",
        reply_markup=ReplyKeyboardRemove()
    )
    await message.answer("Выберите действие:", reply_markup=main_kb())


@dp.callback_query(F.data == "new_request")
async def new_request(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Form.name)
    await callback.message.answer(
        "Как вас зовут?",
        reply_markup=ReplyKeyboardRemove()
    )
    await callback.answer()


@dp.message(Form.name)
async def get_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Напишите имя, минимум 2 символа.")
        return
    await state.update_data(name=name)
    await state.set_state(Form.phone)
    await message.answer(
        "Отправьте номер кнопкой ниже или напишите вручную:",
        reply_markup=phone_kb()
    )


@dp.message(Form.phone)
async def get_phone(message: Message, state: FSMContext):
    if message.contact and message.contact.phone_number:
        phone = message.contact.phone_number
    else:
        phone = (message.text or "").strip()
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) < 5:
        await message.answer("Похоже, это не телефон. Напишите номер ещё раз.")
        return
    await state.update_data(phone=phone)
    await state.set_state(Form.service)    
    await message.answer("✅ Номер сохранён.", reply_markup=ReplyKeyboardRemove())
    await message.answer("Выберите услугу:", reply_markup=services_kb())


@dp.callback_query(Form.service, F.data.startswith("svc:"))
async def get_service(callback: CallbackQuery, state: FSMContext):
    idx = int(callback.data.split(":")[1])
    await state.update_data(service=SERVICES[idx])
    await state.set_state(Form.time)
    await callback.message.answer(
        "Когда вам удобно? Напишите, например: «завтра в 15:00» или «в любое время»."
    )
    await callback.answer()


@dp.message(Form.time)
async def get_time(message: Message, state: FSMContext):
    t = (message.text or "").strip()
    if len(t) < 2:
        await message.answer("Напишите удобное время или «любое».")
        return
    await state.update_data(preferred_time=t)
    await state.set_state(Form.comment)
    await message.answer(
        "Комментарий? Если нет — нажмите «Пропустить» или напишите «-».",
        reply_markup=skip_kb()
    )


@dp.callback_query(Form.comment, F.data == "skip_comment")
async def skip_comment(callback: CallbackQuery, state: FSMContext):
    await state.update_data(comment="-")
    await ask_confirm(callback.message, state)
    await callback.answer()


@dp.message(Form.comment)
async def get_comment(message: Message, state: FSMContext):
    comment = (message.text or "").strip() or "-"
    await state.update_data(comment=comment)
    await ask_confirm(message, state)


async def ask_confirm(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.set_state(Form.confirm)
    text = (
        "Проверьте заявку:\n\n"
        f"👤 Имя: {data['name']}\n"
        f"📞 Телефон: {data['phone']}\n"
        f"💼 Услуга: {data['service']}\n"
        f"🕒 Время: {data['preferred_time']}\n"
        f"💬 Комментарий: {data['comment']}\n\n"
        "Подтвердить?"
    )
    await message.answer(text, reply_markup=confirm_kb())


@dp.callback_query(Form.confirm, F.data == "confirm")
async def confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    req_id = save_request(
        callback.from_user.id,
        callback.from_user.username or "",
        data["name"],
        data["phone"],
        data["service"],
        data["preferred_time"],
        data["comment"]
    )
    await state.clear()
    await callback.message.answer(
        "✅ Заявка принята! Мы свяжемся с вами в ближайшее время.",
        reply_markup=main_kb()
    )

    if ADMIN_ID:
        user_id = callback.from_user.id
        uname = callback.from_user.username
        user_line = f"@{uname}" if uname else f"ID {user_id}"
        admin_text = (
            f"🔔 <b>Новая заявка #{req_id}</b>\n\n"
            f"👤 <b>Имя:</b> {html.escape(data['name'])}\n"
            f"📞 <b>Телефон:</b> {html.escape(data['phone'])}\n"
            f"💼 <b>Услуга:</b> {html.escape(data['service'])}\n"
            f"🕒 <b>Время:</b> {html.escape(data['preferred_time'])}\n"
            f"💬 <b>Комментарий:</b> {html.escape(data['comment'])}\n"
            f"👤 <b>Клиент:</b> {html.escape(user_line)}"
        )
        admin_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Написать клиенту", url=f"tg://user?id={user_id}")],
            [
                InlineKeyboardButton(text="✅ В работу", callback_data=f"adm:take:{req_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm:reject:{req_id}"),
            ],
        ])
        await bot.send_message(
            ADMIN_ID,
            admin_text,
            reply_markup=admin_kb,
            parse_mode="HTML"
        )
    await callback.answer()


@dp.callback_query(Form.confirm, F.data == "cancel")
async def cancel_form(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer("Отменено.", reply_markup=main_kb())
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:"))
async def admin_action(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа")
        return
    parts = callback.data.split(":")
    action, req_id = parts[1], int(parts[2])
    row = get_request(req_id)
    if not row:
        await callback.answer("Заявка не найдена")
        return
    user_id = row[0]

    if action == "take":
        set_status(req_id, "taken")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Написать клиенту", url=f"tg://user?id={user_id}")],
            [InlineKeyboardButton(text="🛠 В работе", callback_data="noop")],
        ])
        await callback.message.edit_reply_markup(reply_markup=kb)
        await callback.answer("Отмечено: в работе")
    elif action == "reject":
        set_status(req_id, "rejected")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отклонено", callback_data="noop")],
        ])
        await callback.message.edit_reply_markup(reply_markup=kb)
        await callback.answer("Отмечено: отклонено")


@dp.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery):
    await callback.answer("Статус уже обновлён")


@dp.callback_query(F.data == "prices")
async def prices(callback: CallbackQuery):
    await callback.message.answer(PRICES_TEXT, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "contacts")
async def contacts(callback: CallbackQuery):
    await callback.message.answer(CONTACTS_TEXT, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "help")
async def help_cb(callback: CallbackQuery):
    await callback.message.answer(
        "Нажмите «📝 Оставить заявку» и ответьте на вопросы. "
        "Чтобы прервать заполнение, отправьте /cancel."
    )
    await callback.answer()


@dp.message(Command("admin"))
async def admin_list(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Нет доступа.")
        return
    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, name, phone, service, preferred_time, status, created_at "
        "FROM requests ORDER BY id DESC LIMIT 10"
    ).fetchall()
    conn.close()
    if not rows:
        await message.answer("Заявок пока нет.")
        return
    icons = {"new": "🆕", "taken": "🛠", "rejected": "❌"}
    lines = ["📋 <b>Последние заявки:</b>"]
    for r in rows:
        icon = icons.get(r[5], "•")
        lines.append(
            f"{icon} <b>#{r[0]}</b> | {html.escape(r[1])} | {html.escape(r[2])}\n"
            f"   {html.escape(r[3])} | {html.escape(r[4])} | {r[6]}"
        )
    await message.answer("\n".join(lines), parse_mode="HTML")


async def main():
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")
    init_db()
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
