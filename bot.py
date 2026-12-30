import asyncio
import os
import sqlite3

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int((os.getenv("ADMIN_ID", "0").strip() or "0"))

SERVICES = ["Консультация", "Ремонт", "Другое"]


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
            comment TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


def save_request(user_id, username, name, phone, service, comment):
    conn = sqlite3.connect("requests.db")
    conn.execute(
        "INSERT INTO requests (user_id, username, name, phone, service, comment) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, username, name, phone, service, comment)
    )
    conn.commit()
    conn.close()


def main_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Оставить заявку", callback_data="new_request")],
        [InlineKeyboardButton(text="Помощь", callback_data="help")],
    ])


def services_kb():
    buttons = []
    for i, service in enumerate(SERVICES):
        buttons.append([
            InlineKeyboardButton(text=service, callback_data=f"svc:{i}")
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def confirm_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Подтвердить", callback_data="confirm"),
            InlineKeyboardButton(text="Отмена", callback_data="cancel"),
        ]
    ])


class Form(StatesGroup):
    name = State()
    phone = State()
    service = State()
    comment = State()
    confirm = State()


dp = Dispatcher()


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "Здравствуйте! Я помогу оставить заявку. Нажмите кнопку ниже.",
        reply_markup=main_kb()
    )


@dp.callback_query(F.data == "new_request")
async def new_request(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Form.name)
    await callback.message.answer("Как вас зовут?")
    await callback.answer()


@dp.message(Form.name)
async def get_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Напишите имя, минимум 2 символа.")
        return
    await state.update_data(name=name)
    await state.set_state(Form.phone)
    await message.answer("Телефон для связи?")


@dp.message(Form.phone)
async def get_phone(message: Message, state: FSMContext):
    phone = (message.text or "").strip()
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) < 5:
        await message.answer("Похоже, это не телефон. Напишите номер ещё раз.")
        return
    await state.update_data(phone=phone)
    await state.set_state(Form.service)
    await message.answer("Выберите услугу:", reply_markup=services_kb())


@dp.callback_query(Form.service, F.data.startswith("svc:"))
async def get_service(callback: CallbackQuery, state: FSMContext):
    idx = int(callback.data.split(":")[1])
    service = SERVICES[idx]
    await state.update_data(service=service)
    await state.set_state(Form.comment)
    await callback.message.answer("Комментарий? Если нет — напишите «-».")
    await callback.answer()


@dp.message(Form.comment)
async def get_comment(message: Message, state: FSMContext):
    comment = (message.text or "").strip() or "-"
    await state.update_data(comment=comment)

    data = await state.get_data()
    await state.set_state(Form.confirm)

    text = (
        "Проверьте заявку:\n\n"
        f"Имя: {data['name']}\n"
        f"Телефон: {data['phone']}\n"
        f"Услуга: {data['service']}\n"
        f"Комментарий: {comment}\n\n"
        "Подтвердить?"
    )
    await message.answer(text, reply_markup=confirm_kb())


@dp.callback_query(Form.confirm, F.data == "confirm")
async def confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()

    save_request(
        callback.from_user.id,
        callback.from_user.username or "",
        data["name"],
        data["phone"],
        data["service"],
        data["comment"]
    )

    await state.clear()
    await callback.message.answer(
        "Заявка принята. Мы свяжемся с вами.",
        reply_markup=main_kb()
    )

    if ADMIN_ID:
        await bot.send_message(
            ADMIN_ID,
            "Новая заявка:\n"
            f"Имя: {data['name']}\n"
            f"Телефон: {data['phone']}\n"
            f"Услуга: {data['service']}\n"
            f"Комментарий: {data['comment']}\n"
            f"Пользователь: @{callback.from_user.username or callback.from_user.id}"
        )

    await callback.answer()


@dp.callback_query(Form.confirm, F.data == "cancel")
async def cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer("Отменено.", reply_markup=main_kb())
    await callback.answer()


@dp.callback_query(F.data == "help")
async def help_cb(callback: CallbackQuery):
    await callback.message.answer(
        "Нажмите «Оставить заявку» и ответьте на вопросы. "
        "Администратор получит уведомление."
    )
    await callback.answer()


@dp.message(Command("admin"))
async def admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Нет доступа.")
        return

    conn = sqlite3.connect("requests.db")
    rows = conn.execute(
        "SELECT id, name, phone, service, comment, created_at "
        "FROM requests ORDER BY id DESC LIMIT 10"
    ).fetchall()
    conn.close()

    if not rows:
        await message.answer("Заявок пока нет.")
        return

    lines = ["Последние заявки:"]
    for r in rows:
        lines.append(
            f"#{r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]} | {r[5]}"
        )
    await message.answer("\n".join(lines))


async def main():
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")
    init_db()
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
