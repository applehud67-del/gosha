"""
Гоша АИ — Telegram-бот на aiogram 3. Работает с любым OpenAI-совместимым API
(DeepSeek, Groq, Google Gemini, OpenRouter и т. д.).

Установка:
    pip install "aiogram>=3.4" openai

Переменные окружения:
    BOT_TOKEN          — токен от @BotFather
    LLM_API_KEY        — ключ выбранного сервиса (можно и DEEPSEEK_API_KEY)
    LLM_BASE_URL       — адрес API, по умолчанию https://api.deepseek.com
    LLM_MODEL          — название модели, по умолчанию deepseek-chat
    DB_PATH            — (необязательно) путь к базе; на Railway берётся из Volume

Запуск:
    python main.py

Команды:
    /start    — приветствие
    /profile  — профиль: аватарка, ник, юзернейм, ID, время с Гошей
    /promt    — задать свой промт для Гоши (бот его запомнит)
    /cleaner  — Гоша забывает диалог, чат стирается у обоих, счётчик времени обнуляется
"""

import asyncio
import html
import logging
import os
import sqlite3
import time
from collections import defaultdict

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message
from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncOpenAI,
    AuthenticationError,
    RateLimitError,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com")
# На Railway при подключённом Volume путь берётся автоматически, и база не пропадает при деплое
DB_PATH = os.getenv(
    "DB_PATH",
    os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "gosha.db"),
)

MODEL = os.getenv("LLM_MODEL", "deepseek-chat")
MAX_HISTORY = 20         # сколько последних сообщений помнить на пользователя
TG_LIMIT = 4096          # лимит длины сообщения в Telegram
MAX_PROMPT_LEN = 4000    # максимальная длина пользовательского промта
SESSION_GAP = 10 * 60    # пауза (сек), после которой «сессия» считается оконченной

DEFAULT_PROMPT = (
    "Ты — Гоша, дружелюбный и умный ИИ-ассистент в Telegram. "
    "Отвечай на языке пользователя, понятно и по делу."
)

logging.basicConfig(level=logging.INFO)

client = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
dp.message.filter(F.chat.type == "private")  # бот работает только в личке

locks = defaultdict(asyncio.Lock)  # запросы одного пользователя идут по очереди


# ───────────────────────────── База данных ─────────────────────────────

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id       INTEGER PRIMARY KEY,
        custom_prompt TEXT,
        total_seconds INTEGER NOT NULL DEFAULT 0,
        last_active   REAL
    );
    CREATE TABLE IF NOT EXISTS history (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        role    TEXT NOT NULL,
        content TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id);
    CREATE TABLE IF NOT EXISTS messages (
        chat_id    INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    );
    """
)
db.commit()


def track_activity(user_id: int) -> None:
    """Прибавляет к счётчику время между сообщениями, если пауза короткая."""
    now = time.time()
    db.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
    (last,) = db.execute(
        "SELECT last_active FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    delta = now - last if last else 0
    if delta > SESSION_GAP:
        delta = 0
    db.execute(
        "UPDATE users SET total_seconds = total_seconds + ?, last_active = ? "
        "WHERE user_id = ?",
        (int(delta), now, user_id),
    )
    db.commit()


def get_total_seconds(user_id: int) -> int:
    row = db.execute(
        "SELECT total_seconds FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row[0] if row else 0


def get_custom_prompt(user_id: int) -> str | None:
    row = db.execute(
        "SELECT custom_prompt FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row[0] if row else None


def set_custom_prompt(user_id: int, prompt: str) -> None:
    db.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
    db.execute("UPDATE users SET custom_prompt = ? WHERE user_id = ?", (prompt, user_id))
    db.commit()


def get_history(user_id: int) -> list[dict]:
    rows = db.execute(
        "SELECT role, content FROM ("
        "  SELECT id, role, content FROM history WHERE user_id = ? "
        "  ORDER BY id DESC LIMIT ?"
        ") ORDER BY id",
        (user_id, MAX_HISTORY),
    ).fetchall()
    return [{"role": role, "content": content} for role, content in rows]


def add_history(user_id: int, role: str, content: str) -> None:
    db.execute(
        "INSERT INTO history(user_id, role, content) VALUES (?, ?, ?)",
        (user_id, role, content),
    )
    db.commit()


def remember_message(chat_id: int, message_id: int) -> None:
    db.execute(
        "INSERT OR IGNORE INTO messages(chat_id, message_id) VALUES (?, ?)",
        (chat_id, message_id),
    )
    db.commit()


def pop_messages(chat_id: int) -> list[int]:
    rows = db.execute(
        "SELECT message_id FROM messages WHERE chat_id = ? ORDER BY message_id",
        (chat_id,),
    ).fetchall()
    db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
    db.commit()
    return [r[0] for r in rows]


def reset_dialog(user_id: int) -> None:
    """Стирает историю и обнуляет счётчик времени. Промт пользователя остаётся."""
    db.execute("DELETE FROM history WHERE user_id = ?", (user_id,))
    db.execute(
        "UPDATE users SET total_seconds = 0, last_active = NULL WHERE user_id = ?",
        (user_id,),
    )
    db.commit()


# ───────────────────────────── Вспомогательное ─────────────────────────────


class TrackMiddleware(BaseMiddleware):
    """Запоминает ID каждого входящего сообщения и считает время с Гошей."""

    async def __call__(self, handler, event: Message, data):
        if event.from_user:
            remember_message(event.chat.id, event.message_id)
            track_activity(event.from_user.id)
        return await handler(event, data)


dp.message.outer_middleware(TrackMiddleware())


async def send(message: Message, text: str, **kwargs) -> Message:
    """Отправляет сообщение и запоминает его ID (чтобы /cleaner мог его стереть)."""
    sent = await message.answer(text, **kwargs)
    remember_message(sent.chat.id, sent.message_id)
    return sent


def split_text(text: str, limit: int = TG_LIMIT):
    """Режет длинный ответ на части, стараясь резать по переносам строк."""
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        yield text[:cut]
        text = text[cut:].lstrip("\n")
    if text:
        yield text


def format_duration(seconds: int) -> str:
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {secs} с"
    return f"{secs} с"


async def typing_loop(chat_id: int):
    """Показывает «печатает...», пока идёт запрос к API."""
    try:
        while True:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass


def build_system_prompt(user_id: int) -> str:
    custom = get_custom_prompt(user_id)
    if custom:
        return f"Тебя зовут Гоша. {custom}"
    return DEFAULT_PROMPT


# ───────────────────────────── Команды ─────────────────────────────


class PromptState(StatesGroup):
    waiting = State()


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await send(
        message,
        "Привет! Я Гоша АИ 🤖\n"
        "Просто напиши мне вопрос, и я отвечу.\n\n"
        "/profile — твой профиль\n"
        "/promt — задать мне свой промт\n"
        "/cleaner — забыть диалог и стереть чат",
    )


@dp.message(Command("cleaner"))
async def cmd_cleaner(message: Message, state: FSMContext):
    chat_id = message.chat.id
    await state.clear()

    ids = pop_messages(chat_id)
    reset_dialog(message.from_user.id)

    # Telegram разрешает удалять до 100 сообщений за раз
    # и только те, которым меньше 48 часов
    for i in range(0, len(ids), 100):
        try:
            await bot.delete_messages(chat_id, ids[i : i + 100])
        except TelegramAPIError:
            logging.exception("Не удалось удалить часть сообщений")

    await send(message, "Готово! Я всё забыл, а чат почистил 🧹")


@dp.message(Command("profile"))
async def cmd_profile(message: Message):
    user = message.from_user
    username = f"@{html.escape(user.username)}" if user.username else "—"
    caption = (
        "👤 <b>Профиль</b>\n\n"
        f"<b>Ник:</b> {html.escape(user.full_name)}\n"
        f"<b>Юзернейм:</b> {username}\n"
        f"<b>ID:</b> <code>{user.id}</code>\n"
        f"<b>Время с Гошей:</b> {format_duration(get_total_seconds(user.id))}"
    )

    photos = await bot.get_user_profile_photos(user.id, limit=1)
    if photos.total_count:
        file_id = photos.photos[0][-1].file_id  # самая большая версия аватарки
        sent = await message.answer_photo(
            file_id, caption=caption, parse_mode=ParseMode.HTML
        )
        remember_message(sent.chat.id, sent.message_id)
    else:
        await send(message, caption, parse_mode=ParseMode.HTML)


@dp.message(Command("promt", "prompt"))
async def cmd_promt(message: Message, state: FSMContext):
    await state.set_state(PromptState.waiting)
    await send(message, "Напишите промт для Гоши, чтобы он делал всё, что вы хотите")


@dp.message(PromptState.waiting, F.text)
async def save_prompt(message: Message, state: FSMContext):
    set_custom_prompt(message.from_user.id, message.text.strip()[:MAX_PROMPT_LEN])
    await state.clear()
    await send(message, "Промт получил и запомнил ✅ Теперь Гоша будет следовать ему.")


# ───────────────────────────── Диалог с DeepSeek ─────────────────────────────


@dp.message(F.text, ~F.text.startswith("/"))
async def handle_text(message: Message):
    user_id = message.from_user.id

    async with locks[user_id]:
        messages = [
            {"role": "system", "content": build_system_prompt(user_id)},
            *get_history(user_id),
            {"role": "user", "content": message.text},
        ]

        typing_task = asyncio.create_task(typing_loop(message.chat.id))
        try:
            response = await client.chat.completions.create(
                model=MODEL, messages=messages, temperature=0.7
            )
            answer = response.choices[0].message.content or "Пустой ответ 🤷"
            add_history(user_id, "user", message.text)
            add_history(user_id, "assistant", answer)
        except AuthenticationError:
            logging.exception("Неверный ключ API")
            answer = "Неверный ключ API, проверь LLM_API_KEY."
        except RateLimitError:
            logging.exception("Лимит запросов")
            answer = "Слишком много запросов или закончился бесплатный лимит, подожди немного."
        except APIConnectionError:
            logging.exception("Нет связи с API")
            answer = "Нет связи с сервисом нейросети, попробуй позже."
        except APIStatusError as e:
            logging.exception("Ошибка API")
            if e.status_code == 402:
                answer = "На балансе сервиса нейросети закончились деньги."
            else:
                answer = f"Сервис нейросети вернул ошибку {e.status_code}."
        except Exception:
            logging.exception("Ошибка при запросе к нейросети")
            answer = "Что-то пошло не так, попробуй ещё раз позже."
        finally:
            typing_task.cancel()

    for part in split_text(answer):
        await send(message, part)


async def main():
    if not BOT_TOKEN or not LLM_API_KEY:
        raise SystemExit("Задай BOT_TOKEN и LLM_API_KEY в переменных окружения")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
