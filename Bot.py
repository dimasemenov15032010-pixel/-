import asyncio
import html
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
import os

# ─────────────────────────────────────────────────────────────
# НАСТРОЙКИ (берутся из .env — см. .env.example)
# ─────────────────────────────────────────────────────────────
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY")
ADMIN_GROUP_ID = os.getenv("ADMIN_GROUP_ID")

# ВАЖНО: на Bothost persistent-хранилище — это /app/data (сохраняется между
# перезапусками контейнера). Всё, что лежит вне этой папки, пересоздаётся
# с нуля при каждом рестарте/redeploy — поэтому база должна жить именно тут.
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "accounts.db"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не найден. Заполни файл .env (см. .env.example).")

if not ENCRYPTION_KEY:
    raise RuntimeError(
        "ENCRYPTION_KEY не найден. Сгенерируй его командой:\n"
        "python3 -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"\n"
        "и вставь результат в .env как ENCRYPTION_KEY=..."
    )

if not ADMIN_GROUP_ID:
    raise RuntimeError(
        "ADMIN_GROUP_ID не найден. Узнай ID своей группы (см. README.md) "
        "и вставь его в .env как ADMIN_GROUP_ID=-100xxxxxxxxxx"
    )

ADMIN_GROUP_ID = int(ADMIN_GROUP_ID)

MSK = ZoneInfo("Europe/Moscow")
WARNING_DAYS_LEFT = 2  # за сколько дней до истечения слать предупреждение
TELEGRAM_MAX_LEN = 4096

fernet = Fernet(ENCRYPTION_KEY.encode())


def encrypt(value: str) -> str:
    return fernet.encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    try:
        return fernet.decrypt(value.encode()).decode()
    except InvalidToken:
        return "⚠️ не удалось расшифровать (неверный ключ)"


logging.basicConfig(level=logging.INFO)
router = Router()

router.message.filter(F.chat.id == ADMIN_GROUP_ID)
router.callback_query.filter(F.message.chat.id == ADMIN_GROUP_ID)

# ─────────────────────────────────────────────────────────────
# СПРАВОЧНИК СЕРВЕРОВ (номер -> название)
# ─────────────────────────────────────────────────────────────
SERVERS = {
    1: "Ред", 2: "Грин", 3: "Блю", 4: "Йеллоу", 5: "Оранж",
    6: "Пурпл", 7: "Лайм", 8: "Пинк", 9: "Черри", 10: "Блэк",
    11: "Индиго", 12: "Уайт", 13: "Маджента", 14: "Кримсон", 15: "Голд",
    16: "Азур", 17: "Платинум", 18: "Аква", 19: "Грей", 20: "Айс",
    21: "Чилли", 22: "Чоко", 23: "Москва", 24: "Спб", 25: "Уфа",
    26: "Сочи", 27: "Казань", 28: "Самара", 29: "Ростов", 30: "Анапа",
    31: "Екб", 32: "Краснодар", 33: "Арзамас", 34: "Новосибирск", 35: "Грозный",
    36: "Саратов", 37: "Омск", 38: "Иркутск", 39: "Волгоград", 40: "Воронеж",
    41: "Белгород", 42: "Махачкала", 43: "Владикавказ", 44: "Владивосток", 45: "Калининград",
    46: "Челябинск", 47: "Красноярск", 48: "Чебоксары", 49: "Хабаровск", 50: "Пермь",
    51: "Тула", 52: "Рязань", 53: "Мурманск", 54: "Пенза", 55: "Курск",
    56: "Архангельск", 57: "Оренбург", 58: "Киров", 59: "Кемерово", 60: "Тюмень",
    61: "Тольятти", 62: "Иваново", 63: "Ставрополь", 64: "Смоленск", 65: "Псков",
    66: "Брянск", 67: "Орёл", 68: "Ярославль", 69: "Барнаул", 70: "Липецк",
    71: "Ульяновск", 72: "Якутск", 73: "Тамбов", 74: "Братск", 75: "Астрахань",
    76: "Чита", 77: "Кострома", 78: "Владимир", 79: "Калуга", 80: "Новгород",
    81: "Таганрог", 82: "Вологда", 83: "Тверь", 84: "Томск", 85: "Ижевск",
    86: "Сургут", 87: "Подольск", 88: "Магадан", 89: "Череповец", 90: "Норильск",
    91: "Астана", 92: "Ташкент", 93: "Минск",
}

_NAME_TO_NUMBER = {name.strip().lower(): number for number, name in SERVERS.items()}
# Чтобы и «Орёл», и «Орел» распознавались одинаково
for _num, _name in SERVERS.items():
    if "ё" in _name.lower():
        _NAME_TO_NUMBER[_name.strip().lower().replace("ё", "е")] = _num


def resolve_server(identifier: str):
    identifier = identifier.strip().lstrip("#№")

    if identifier.isdigit():
        number = int(identifier)
        name = SERVERS.get(number)
        if name:
            return number, name
        return None

    low = identifier.lower()
    number = _NAME_TO_NUMBER.get(low) or _NAME_TO_NUMBER.get(low.replace("ё", "е"))
    if number:
        return number, SERVERS[number]

    return None


def _split_credentials_token(token: str):
    """Разбивает слитную запись вида login:pass, login;pass или login|pass на (login, password)."""
    for sep in (":", ";", "|"):
        if sep in token:
            login, password = token.split(sep, 1)
            login, password = login.strip(), password.strip()
            if login and password:
                return login, password
    return None


def parse_addacc_entries(raw_body: str):
    """Разбирает тело команды /addacc (одна или несколько строк).

    Поддерживаемые форматы:
    1) Сервер указан в каждой строке:
       /addacc 93 Nick_One pass1
       /addacc
       93 Nick_One pass1
       23 Nick_Two:pass2
    2) Сервер указан один раз (на первой строке или отдельно), а ниже пары логин/пароль:
       /addacc 93
       Nick_One pass1
       Nick_Two:pass2
       или:
       /addacc 93 Nick_One pass1
       Nick_Two pass2

    Возвращает (valid_entries, errors):
      - valid_entries: список кортежей (server_number, server_name, login, password)
      - errors: список строк с описанием ошибок по строкам
    """
    lines = [line.strip() for line in raw_body.splitlines() if line.strip()]
    valid_entries = []
    errors = []
    default_server = None  # (server_number, server_name)

    for idx, line in enumerate(lines, start=1):
        tokens = line.split()
        if not tokens:
            continue

        # Случай 1: в строке ровно 1 токен
        if len(tokens) == 1:
            srv = resolve_server(tokens[0])
            if srv:
                default_server = srv
                continue

            creds = _split_credentials_token(tokens[0])
            if creds:
                if default_server is None:
                    errors.append(
                        f"Строка {idx} («{line}»): не указан сервер (укажи сервер в начале строки или отдельной строкой выше)."
                    )
                else:
                    valid_entries.append((default_server[0], default_server[1], creds[0], creds[1]))
                continue

            errors.append(f"Строка {idx} («{line}»): не удалось распознать сервер или пару логин:пароль.")
            continue

        # Случай 2: в строке 2 токена — либо «Сервер логин:пароль», либо «логин пароль» для текущего сервера
        if len(tokens) == 2:
            srv = resolve_server(tokens[0])
            creds = _split_credentials_token(tokens[1])
            if srv and creds:
                default_server = srv
                valid_entries.append((srv[0], srv[1], creds[0], creds[1]))
                continue

            if default_server is not None and not srv:
                valid_entries.append((default_server[0], default_server[1], tokens[0], tokens[1]))
                continue

            if srv and not creds:
                errors.append(f"Строка {idx} («{line}»): указан сервер «{tokens[0]}» и логин, но нет пароля.")
            else:
                errors.append(
                    f"Строка {idx} («{line}»): не указан сервер (или сервер «{tokens[0]}» не найден)."
                )
            continue

        # Случай 3: 3 и более токенов — «Сервер логин пароль»
        srv_token, login, password = tokens[0], tokens[1], " ".join(tokens[2:])
        srv = resolve_server(srv_token)
        if not srv:
            errors.append(
                f"Строка {idx} («{line}»): сервер «{srv_token}» не найден (проверь название или номер 1–{max(SERVERS)})."
            )
            continue

        default_server = srv
        valid_entries.append((srv[0], srv[1], login, password))

    return valid_entries, errors

# ─────────────────────────────────────────────────────────────
# КЛАВИАТУРА СПИСКА СЕРВЕРОВ — постраничная, по 16 серверов на страницу
# ─────────────────────────────────────────────────────────────
SERVERS_PER_PAGE = 16
_SORTED_SERVERS = sorted(SERVERS.items())
TOTAL_PAGES = (len(_SORTED_SERVERS) - 1) // SERVERS_PER_PAGE + 1


def build_server_page_keyboard(page: int, counts_by_server: Optional[dict] = None) -> InlineKeyboardMarkup:
    page = max(0, min(page, TOTAL_PAGES - 1))
    start = page * SERVERS_PER_PAGE
    end = start + SERVERS_PER_PAGE
    page_servers = _SORTED_SERVERS[start:end]
    counts = counts_by_server or {}

    buttons = []
    for number, name in page_servers:
        cnt = counts.get(number, 0)
        label = f"{name} #{number} ({cnt})" if cnt > 0 else f"{name} #{number}"
        buttons.append(InlineKeyboardButton(text=label, callback_data=f"server:{number}:{page}"))

    rows = [buttons[i: i + 2] for i in range(0, len(buttons), 2)]

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀ Назад", callback_data=f"page:{page - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{TOTAL_PAGES}", callback_data="noop"))
    if page < TOTAL_PAGES - 1:
        nav_row.append(InlineKeyboardButton(text="Вперёд ▶", callback_data=f"page:{page + 1}"))
    rows.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)

# ─────────────────────────────────────────────────────────────
# БАЗА ДАННЫХ (полностью асинхронная, через aiosqlite)
#
# Держим ОДНО общее соединение на всё время жизни бота вместо
# open/close на каждый запрос — это и быстрее, и не блокирует
# event loop синхронным I/O, как было раньше с sqlite3.
# ─────────────────────────────────────────────────────────────
db: Optional[aiosqlite.Connection] = None


async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row

    # WAL заметно снижает блокировки при параллельных чтениях/записях
    await db.execute("PRAGMA journal_mode=WAL")

    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL,
            server_number INTEGER NOT NULL,
            login TEXT NOT NULL,
            password TEXT NOT NULL
        )
        """
    )
    # Индекс под самый частый запрос: WHERE owner_id = ? AND server_number = ?
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_accounts_owner_server "
        "ON accounts (owner_id, server_number)"
    )

    # Миграция: добавляем колонку-метку "есть игровая валюта", если её ещё нет
    try:
        await db.execute("ALTER TABLE accounts ADD COLUMN has_currency INTEGER NOT NULL DEFAULT 0")
        await db.commit()
    except Exception:
        pass  # колонка уже есть — это нормально при повторном запуске

    # Учёт домов: либо ссылка на существующий аккаунт (account_id),
    # либо самостоятельная запись с логином/паролем (login/password).
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS houses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            account_id INTEGER,
            server_number INTEGER NOT NULL,
            login TEXT,
            password TEXT,
            owner_name TEXT,
            days_paid INTEGER NOT NULL,
            added_at TEXT NOT NULL
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_houses_chat_server "
        "ON houses (chat_id, server_number)"
    )

    # Хранит id закреплённого сообщения-сводки по домам для каждого чата
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS house_config (
            chat_id INTEGER PRIMARY KEY,
            message_id INTEGER NOT NULL
        )
        """
    )

    # Учёт спавнов: ссылка на аккаунт и название места спавна
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS spawns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            server_number INTEGER NOT NULL,
            location TEXT NOT NULL,
            UNIQUE(chat_id, account_id)
        )
        """
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_spawns_chat_server "
        "ON spawns (chat_id, server_number)"
    )
    await db.commit()


async def add_account(chat_id: int, server_number: int, login: str, password: str) -> int:
    cur = await db.execute(
        "INSERT INTO accounts (owner_id, server_number, login, password) VALUES (?, ?, ?, ?)",
        (chat_id, server_number, encrypt(login), encrypt(password)),
    )
    await db.commit()
    return cur.lastrowid


async def add_accounts_bulk(chat_id: int, entries: list) -> list:
    """Добавляет сразу несколько аккаунтов и возвращает список кортежей
    (acc_id, server_number, server_name, login)."""
    added = []
    for server_number, server_name, login, password in entries:
        cur = await db.execute(
            "INSERT INTO accounts (owner_id, server_number, login, password) VALUES (?, ?, ?, ?)",
            (chat_id, server_number, encrypt(login), encrypt(password)),
        )
        added.append((cur.lastrowid, server_number, server_name, login))
    await db.commit()
    return added


async def get_accounts_stats(chat_id: int) -> dict:
    """Возвращает статистику актуальных аккаунтов для чата:
    общее количество, свободные (не привязанные к домам), с валютой 💰 и распределение по серверам."""
    cur = await db.execute(
        """
        SELECT server_number, COUNT(*) AS cnt, SUM(CASE WHEN has_currency = 1 THEN 1 ELSE 0 END) AS cur_cnt
        FROM accounts
        WHERE owner_id = ?
        GROUP BY server_number
        """,
        (chat_id,),
    )
    rows = await cur.fetchall()

    counts_by_server = {r["server_number"]: r["cnt"] for r in rows}
    total = sum(counts_by_server.values())
    with_currency = sum((r["cur_cnt"] or 0) for r in rows)

    cur_free = await db.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM accounts
        WHERE owner_id = ?
          AND id NOT IN (
              SELECT account_id FROM houses WHERE chat_id = ? AND account_id IS NOT NULL
          )
        """,
        (chat_id, chat_id),
    )
    free_row = await cur_free.fetchone()
    free = free_row["cnt"] if free_row else total

    return {
        "total": total,
        "free": free,
        "with_currency": with_currency,
        "counts_by_server": counts_by_server,
    }


def format_list_header(stats: dict) -> str:
    return (
        f"📊 <b>Актуальных аккаунтов: {stats['total']}</b> "
        f"(свободных: {stats['free']}, с 💰: {stats['with_currency']})\n"
        f"🖥 Серверов с аккаунтами: <b>{len(stats['counts_by_server'])}</b> из <b>{len(SERVERS)}</b>\n\n"
        f"Выбери сервер:"
    )


async def get_servers_with_any_data(chat_id: int) -> set:
    """Возвращает множество номеров серверов, на которых в этом чате есть хотя бы
    один аккаунт в таблице accounts ИЛИ самостоятельная запись дома в таблице houses."""
    cur_acc = await db.execute(
        "SELECT DISTINCT server_number FROM accounts WHERE owner_id = ?",
        (chat_id,),
    )
    acc_rows = await cur_acc.fetchall()

    cur_house = await db.execute(
        "SELECT DISTINCT server_number FROM houses WHERE chat_id = ?",
        (chat_id,),
    )
    house_rows = await cur_house.fetchall()

    return {r["server_number"] for r in acc_rows} | {r["server_number"] for r in house_rows}


async def update_account(chat_id: int, acc_id: int, login: str, password: str) -> bool:
    cur = await db.execute(
        "UPDATE accounts SET login = ?, password = ? WHERE id = ? AND owner_id = ?",
        (encrypt(login), encrypt(password), acc_id, chat_id),
    )
    await db.commit()
    return cur.rowcount > 0


async def get_account_by_id(chat_id: int, acc_id: int):
    cur = await db.execute(
        "SELECT id, server_number, login, password, has_currency FROM accounts WHERE id = ? AND owner_id = ?",
        (acc_id, chat_id),
    )
    return await cur.fetchone()


async def delete_account(chat_id: int, acc_id: int) -> bool:
    cur = await db.execute(
        "DELETE FROM accounts WHERE id = ? AND owner_id = ?", (acc_id, chat_id)
    )
    await db.commit()
    return cur.rowcount > 0


async def get_accounts_for_server(chat_id: int, server_number: int):
    cur = await db.execute(
        """
        SELECT id, server_number, login, password, has_currency
        FROM accounts
        WHERE owner_id = ? AND server_number = ?
        ORDER BY id
        """,
        (chat_id, server_number),
    )
    rows = await cur.fetchall()
    return rows


async def toggle_account_currency(chat_id: int, acc_id: int):
    """Переключает метку 💰 у аккаунта. Возвращает новое состояние (bool) или None, если аккаунт не найден."""
    account = await get_account_by_id(chat_id, acc_id)
    if not account:
        return None
    new_value = 0 if account["has_currency"] else 1
    await db.execute(
        "UPDATE accounts SET has_currency = ? WHERE id = ? AND owner_id = ?",
        (new_value, acc_id, chat_id),
    )
    await db.commit()
    return bool(new_value)


# ─────────────────────────────────────────────────────────────
# УЧЁТ СПАВНОВ
# ─────────────────────────────────────────────────────────────
async def upsert_spawn(chat_id: int, account_id: int, server_number: int, location: str) -> bool:
    """Добавляет аккаунт в список спавнов или обновляет место спавна.
    Возвращает True, если запись уже существовала и была обновлена."""
    cur = await db.execute(
        "SELECT id FROM spawns WHERE chat_id = ? AND account_id = ?",
        (chat_id, account_id),
    )
    existed = await cur.fetchone() is not None

    await db.execute(
        """
        INSERT INTO spawns (chat_id, account_id, server_number, location)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(chat_id, account_id) DO UPDATE SET
            server_number = excluded.server_number,
            location = excluded.location
        """,
        (chat_id, account_id, server_number, location),
    )
    await db.commit()
    return existed


async def get_spawns(chat_id: int):
    cur = await db.execute(
        """
        SELECT id, account_id, server_number, location
        FROM spawns
        WHERE chat_id = ?
        ORDER BY server_number, id
        """,
        (chat_id,),
    )
    return await cur.fetchall()


async def get_spawn_by_account_id(chat_id: int, account_id: int):
    cur = await db.execute(
        "SELECT id, account_id, server_number, location FROM spawns WHERE chat_id = ? AND account_id = ?",
        (chat_id, account_id),
    )
    return await cur.fetchone()


async def delete_spawn(chat_id: int, account_id: int) -> bool:
    cur = await db.execute(
        "DELETE FROM spawns WHERE chat_id = ? AND account_id = ?",
        (chat_id, account_id),
    )
    await db.commit()
    return cur.rowcount > 0


# ─────────────────────────────────────────────────────────────
# УЧЁТ ДОМОВ
# ─────────────────────────────────────────────────────────────
async def upsert_house(chat_id, account_id, server_number, login, password, owner_name, days_paid):
    now_iso = datetime.now(MSK).isoformat()

    existing_id = None
    if account_id is not None:
        cur = await db.execute(
            "SELECT id FROM houses WHERE chat_id = ? AND account_id = ?",
            (chat_id, account_id),
        )
        row = await cur.fetchone()
        if row:
            existing_id = row["id"]
    elif login is not None:
        # Fernet-шифрование не детерминировано, поэтому сравниваем расшифрованные значения
        cur = await db.execute(
            "SELECT id, login FROM houses WHERE chat_id = ? AND server_number = ? "
            "AND account_id IS NULL AND login IS NOT NULL",
            (chat_id, server_number),
        )
        rows = await cur.fetchall()
        for r in rows:
            if decrypt(r["login"]) == login:
                existing_id = r["id"]
                break

    if existing_id:
        await db.execute(
            "UPDATE houses SET owner_name = ?, days_paid = ?, added_at = ? WHERE id = ?",
            (owner_name, days_paid, now_iso, existing_id),
        )
        await db.commit()
        return existing_id, True  # обновили (продлили оплату)

    enc_login = encrypt(login) if login is not None else None
    enc_password = encrypt(password) if password is not None else None
    cur = await db.execute(
        """
        INSERT INTO houses (chat_id, account_id, server_number, login, password, owner_name, days_paid, added_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (chat_id, account_id, server_number, enc_login, enc_password, owner_name, days_paid, now_iso),
    )
    await db.commit()
    return cur.lastrowid, False  # создали новую запись


async def get_houses(chat_id: int):
    cur = await db.execute(
        """
        SELECT id, account_id, server_number, login, password, owner_name, days_paid, added_at
        FROM houses
        WHERE chat_id = ?
        ORDER BY server_number, id
        """,
        (chat_id,),
    )
    return await cur.fetchall()


async def get_linked_account_ids(chat_id: int):
    cur = await db.execute(
        "SELECT account_id FROM houses WHERE chat_id = ? AND account_id IS NOT NULL",
        (chat_id,),
    )
    rows = await cur.fetchall()
    return {r["account_id"] for r in rows}


async def get_house_message_id(chat_id: int):
    cur = await db.execute(
        "SELECT message_id FROM house_config WHERE chat_id = ?", (chat_id,)
    )
    row = await cur.fetchone()
    return row["message_id"] if row else None


async def set_house_message_id(chat_id: int, message_id: int):
    await db.execute(
        "INSERT INTO house_config (chat_id, message_id) VALUES (?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET message_id = excluded.message_id",
        (chat_id, message_id),
    )
    await db.commit()


async def delete_house(chat_id: int, house_id: int) -> bool:
    cur = await db.execute(
        "DELETE FROM houses WHERE id = ? AND chat_id = ?", (house_id, chat_id)
    )
    await db.commit()
    return cur.rowcount > 0


async def edit_house_days(chat_id: int, house_id: int, new_days: int) -> bool:
    """Продлевает/меняет оплату дома по его уникальному номеру, сбрасывая
    точку отсчёта на текущий момент (МСК)."""
    now_iso = datetime.now(MSK).isoformat()
    cur = await db.execute(
        "UPDATE houses SET days_paid = ?, added_at = ? WHERE id = ? AND chat_id = ?",
        (new_days, now_iso, house_id, chat_id),
    )
    await db.commit()
    return cur.rowcount > 0


async def get_house_by_id(chat_id: int, house_id: int):
    cur = await db.execute(
        "SELECT id, account_id, server_number, login, password, owner_name, days_paid, added_at "
        "FROM houses WHERE id = ? AND chat_id = ?",
        (house_id, chat_id),
    )
    return await cur.fetchone()


def compute_days_left(added_at_iso: str, days_paid: int) -> int:
    added = datetime.fromisoformat(added_at_iso)
    if added.tzinfo is None:
        added = added.replace(tzinfo=MSK)
    added_date = added.astimezone(MSK).date()
    today_date = datetime.now(MSK).date()
    elapsed_days = (today_date - added_date).days
    return days_paid - elapsed_days


async def get_accounts_by_ids(chat_id: int, acc_ids: set):
    """Пакетно достаёт несколько аккаунтов по id одним запросом (вместо N отдельных)."""
    if not acc_ids:
        return {}
    placeholders = ",".join("?" for _ in acc_ids)
    cur = await db.execute(
        f"SELECT id, login, password FROM accounts WHERE owner_id = ? AND id IN ({placeholders})",
        (chat_id, *acc_ids),
    )
    rows = await cur.fetchall()
    return {r["id"]: r for r in rows}


async def build_house_message_text(chat_id: int) -> str:
    houses = await get_houses(chat_id)
    if not houses:
        return "🏠 <b>Учёт домов</b>\n\nПока пусто. Добавь запись через /house."

    linked_ids = {h["account_id"] for h in houses if h["account_id"] is not None}
    linked_accounts = await get_accounts_by_ids(chat_id, linked_ids)

    now_str = datetime.now(MSK).strftime("%d.%m.%Y %H:%M МСК")
    lines = [f"🏠 <b>Учёт домов</b> <i>(обновлено: {now_str})</i>"]
    current_server = None
    omitted = 0

    for idx, h in enumerate(houses):
        chunk = []
        if h["server_number"] != current_server:
            current_server = h["server_number"]
            server_name = SERVERS.get(current_server, "Неизвестный сервер")
            chunk.append(f"\n<b>{html.escape(server_name)} #{current_server}</b>")

        days_left = compute_days_left(h["added_at"], h["days_paid"])
        if days_left < 0:
            status = f"⛔ просрочено на {abs(days_left)} дн."
        elif days_left <= 3:
            status = f"⚠️ осталось {days_left} дн."
        else:
            status = f"осталось {days_left} дн."

        if h["account_id"] is not None:
            linked_account = linked_accounts.get(h["account_id"])
            if linked_account:
                login_plain = html.escape(decrypt(linked_account["login"]))
                password_plain = html.escape(decrypt(linked_account["password"]))
                label = f"🏠№{h['id']} | <code>{login_plain}</code> / <code>{password_plain}</code>"
            else:
                label = f"🏠№{h['id']} (аккаунт №{h['account_id']}, удалён)"
            if h["owner_name"]:
                label += f" | Владелец: {html.escape(h['owner_name'])}"
        else:
            login_plain = html.escape(decrypt(h["login"])) if h["login"] else "—"
            password_plain = html.escape(decrypt(h["password"])) if h["password"] else "—"
            label = f"🏠№{h['id']} | <code>{login_plain}</code> / <code>{password_plain}</code>"
            if h["owner_name"]:
                label += f" | Владелец: {html.escape(h['owner_name'])}"

        chunk.append(f"• {label} | {status}")

        # Защита от лимита Telegram в 4096 символов (оставляем запас под финальную строку)
        candidate = "\n".join(lines + chunk)
        if len(candidate) > TELEGRAM_MAX_LEN - 120:
            omitted = len(houses) - idx
            break

        lines.extend(chunk)

    if omitted > 0:
        lines.append(
            f"\n⚠️ <i>Скрыто ещё {omitted} дом(ов): достигнут лимит Telegram (4096 символов).</i>"
        )

    return "\n".join(lines)


async def refresh_house_message(bot: Bot, chat_id: int) -> bool:
    """Обновляет сводное сообщение по домам. Возвращает True при успехе."""
    text = await build_house_message_text(chat_id)
    message_id = await get_house_message_id(chat_id)

    if message_id:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML")
            return True
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return True
            # сообщение удалено/недоступно/слишком старое — отправим новое ниже
            logging.warning(f"Не удалось отредактировать сообщение домов (msg_id={message_id}): {e}")

    sent = await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    await set_house_message_id(chat_id, sent.message_id)

    # Если создали новое сводное сообщение — пробуем автоматически закрепить его,
    # чтобы старый закреп не оставался «замороженным» в шапке группы.
    try:
        await bot.pin_chat_message(chat_id=chat_id, message_id=sent.message_id, disable_notification=True)
    except Exception as e:
        logging.info(f"Не удалось автоматически закрепить новое сообщение домов в чате {chat_id}: {e}")

    return True


async def get_house_chat_ids():
    cur = await db.execute("SELECT DISTINCT chat_id FROM houses")
    rows = await cur.fetchall()
    return [r["chat_id"] for r in rows]


async def run_daily_house_update(bot: Bot, send_warnings: bool = True) -> bool:
    """Обновляет сводные сообщения и (если send_warnings=True) шлёт предупреждения
    об истекающей оплате. Возвращает True, если все сводки успешно обновлены."""
    all_refreshed = True
    for chat_id in await get_house_chat_ids():
        try:
            await refresh_house_message(bot, chat_id)
        except Exception as e:
            all_refreshed = False
            logging.exception(f"Не удалось обновить сводку домов для чата {chat_id}: {e}")

        if not send_warnings:
            continue

        for h in await get_houses(chat_id):
            days_left = compute_days_left(h["added_at"], h["days_paid"])
            if days_left != WARNING_DAYS_LEFT:
                continue

            server_name = SERVERS.get(h["server_number"], "Неизвестный сервер")
            if h["account_id"] is not None:
                detail = f"аккаунт №{h['account_id']}"
                if h["owner_name"]:
                    detail += f", владелец {html.escape(h['owner_name'])}"
            else:
                login_plain = html.escape(decrypt(h["login"])) if h["login"] else "—"
                detail = f"логин <code>{login_plain}</code>"
                if h["owner_name"]:
                    detail += f", владелец {html.escape(h['owner_name'])}"

            warning_text = (
                f"⚠️ <b>Скоро истекает оплата дома!</b>\n"
                f"🏠№{h['id']} | {server_name} #{h['server_number']}\n"
                f"{detail}\n"
                f"Осталось: {days_left} дн. Продли через /house."
            )
            try:
                await bot.send_message(chat_id, warning_text, parse_mode="HTML")
            except Exception as e:
                logging.warning(f"Не удалось отправить предупреждение по дому №{h['id']}: {e}")

    return all_refreshed


async def build_admin_mentions(bot: Bot, chat_id: int) -> str:
    """Собирает упоминания всех админов чата (не ботов). Обычных участников
    группы Telegram не даёт боту перечислить без спец-прав — это защита
    приватности на стороне Telegram, поэтому упоминаем именно админов."""
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except Exception as e:
        logging.warning(f"Не удалось получить список админов чата {chat_id}: {e}")
        return ""

    mentions = []
    for admin in admins:
        user = admin.user
        if user.is_bot:
            continue
        name = html.escape(user.first_name or "Пользователь")
        mentions.append(f'<a href="tg://user?id={user.id}">{name}</a>')
    return " ".join(mentions)


async def run_urgent_house_reminders(bot: Bot):
    """Вызывается каждые 4 часа: для домов с оплатой меньше WARNING_DAYS_LEFT
    дней шлёт сообщение с упоминанием админов, чтобы поторопить с оплатой."""
    for chat_id in await get_house_chat_ids():
        urgent = [
            h for h in await get_houses(chat_id)
            if compute_days_left(h["added_at"], h["days_paid"]) < WARNING_DAYS_LEFT
        ]
        if not urgent:
            continue

        lines = ["🚨 <b>Срочно оплатите эти дома:</b>"]
        for h in urgent:
            server_name = SERVERS.get(h["server_number"], "Неизвестный сервер")
            days_left = compute_days_left(h["added_at"], h["days_paid"])
            status = f"⛔ просрочено на {abs(days_left)} дн." if days_left < 0 else f"⚠️ осталось {days_left} дн."

            if h["account_id"] is not None:
                detail = f"аккаунт №{h['account_id']}"
                if h["owner_name"]:
                    detail += f", владелец {html.escape(h['owner_name'])}"
            else:
                login_plain = html.escape(decrypt(h["login"])) if h["login"] else "—"
                detail = f"логин <code>{login_plain}</code>"
                if h["owner_name"]:
                    detail += f", владелец {html.escape(h['owner_name'])}"

            lines.append(f"🏠№{h['id']} | {server_name} #{h['server_number']} | {detail} | {status}")

        mentions = await build_admin_mentions(bot, chat_id)
        if mentions:
            lines.append(f"\n{mentions}")

        try:
            await bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML")
        except Exception as e:
            logging.warning(f"Не удалось отправить срочное напоминание в чат {chat_id}: {e}")


async def house_urgent_reminder_scheduler(bot: Bot):
    """Фоновый цикл: раз в 4 часа проверяет дома с истекающей оплатой."""
    while True:
        await asyncio.sleep(4 * 60 * 60)
        try:
            await run_urgent_house_reminders(bot)
        except Exception as e:
            logging.exception(f"Ошибка в срочных напоминаниях по домам: {e}")


async def house_daily_scheduler(bot: Bot):
    """Фоновый цикл: просыпается каждые 60 секунд и проверяет смену даты по МСК.
    В отличие от одного суточного sleep(86400), не боится сетевых сбоев в 00:00
    (автоматически повторит попытку через минуту) и не сбивается при долгой работе."""
    last_refreshed_date = datetime.now(MSK).date()
    last_warned_date = last_refreshed_date

    while True:
        await asyncio.sleep(60)
        try:
            today = datetime.now(MSK).date()
            if today > last_refreshed_date:
                should_warn = today > last_warned_date
                ok = await run_daily_house_update(bot, send_warnings=should_warn)
                if should_warn:
                    # Предупреждения отправляем не чаще одного раза в день, даже если сводка потребует повтора
                    last_warned_date = today
                if ok:
                    last_refreshed_date = today
                    logging.info(f"Ежедневное обновление домов за {today} успешно выполнено.")
        except Exception as e:
            logging.exception(f"Ошибка в ежедневном обновлении домов: {e}")


# ─────────────────────────────────────────────────────────────
# КОМАНДЫ
# ─────────────────────────────────────────────────────────────
@router.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer("📖 Выбери раздел:", reply_markup=build_help_sections_keyboard())


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer("📖 Выбери раздел:", reply_markup=build_help_sections_keyboard())


# ─────────────────────────────────────────────────────────────
# СПРАВКА (/help) — двухуровневое меню: раздел → команды раздела
# ─────────────────────────────────────────────────────────────
HELP_SECTIONS = {
    "accounts": {
        "title": "👤 Аккаунты",
        "commands": {
            "addacc": (
                "/addacc",
                "<b>Добавить аккаунт (по одному или списком)</b>\n\n"
                "1️⃣ <b>Один аккаунт:</b>\n"
                "<code>/addacc 93 Nick_One pass123</code>\n"
                "или <code>/addacc Минск Nick_One:pass123</code>\n\n"
                "2️⃣ <b>Списком (разные серверы в каждой строке):</b>\n"
                "<code>/addacc\n"
                "93 Nick_One pass1\n"
                "92 Nick_Two:pass2</code>\n\n"
                "3️⃣ <b>Списком на один сервер:</b>\n"
                "<code>/addacc 93\n"
                "Nick_One pass1\n"
                "Nick_Two:pass2</code>"
            ),
            "list": (
                "/list",
                "<b>Список серверов и статистика</b>\n\n"
                f"/list или /panel — показывает общее количество актуальных аккаунтов "
                f"и все {len(SERVERS)} серверов кнопками с постраничной навигацией."
            ),
            "accedit": (
                "/accedit",
                "<b>Изменить логин и пароль</b>\n\n"
                "/accedit номер_аккаунта новый_логин новый_пароль\n"
                "Пример: /accedit 10 Mirak_Lox miraklox123"
            ),
            "accdel": (
                "/accdel",
                "<b>Удалить аккаунт</b>\n\n"
                "/accdel номер_аккаунта\n"
                "Пример: /accdel 5\n\n"
                "Перед удалением бот спросит подтверждение."
            ),
            "search": (
                "/search (/найти)",
                "<b>Поиск на сервере</b>\n\n"
                "/search СерверИлиНомер (или /найти СерверИлиНомер)\n"
                "Пример: /search 93 или /найти минск\n\n"
                "Не показывает аккаунты, уже учтённые как дома."
            ),
            "empty": (
                "/empty (/пустые)",
                "<b>Сервера без аккаунтов</b>\n\n"
                "/empty (или /пустые, /noservers) — выводит список всех серверов, "
                "на которых пока нет ни одного аккаунта вообще."
            ),
            "accmark": (
                "/accmark",
                "<b>Метка 💰 — есть валюта</b>\n\n"
                "/accmark номер_аккаунта\n"
                "Пример: /accmark 3\n\n"
                "Повторный вызов снимает метку."
            ),
        },
    },
    "houses": {
        "title": "🏠 Дома",
        "commands": {
            "house": (
                "/house",
                "<b>Добавить дом в учёт</b>\n\n"
                "Формат 1 (привязка к аккаунту):\n"
                "/house номер_аккаунта дни владелец\n\n"
                "Формат 2 (отдельная запись):\n"
                "/house сервер ник пароль дни владелец\n\n"
                "Повторный вызов с тем же аккаунтом/логином продлевает оплату (сбрасывает счётчик дней)."
            ),
            "hedit": (
                "/hedit",
                "<b>Изменить/продлить оплату</b>\n\n"
                "/hedit номер_дома дни\n"
                "Пример: /hedit 5 30"
            ),
            "hdel": (
                "/hdel",
                "<b>Удалить дом из списка</b>\n\n"
                "/hdel номер_дома\n"
                "Пример: /hdel 5\n\n"
                "Перед удалением бот спросит подтверждение."
            ),
            "hrefresh": (
                "/hrefresh",
                "<b>Обновить сводку домов вручную</b>\n\n"
                "/hrefresh — принудительно пересчитывает дни оплаты и обновляет закреплённое сообщение."
            ),
        },
    },
    "spawns": {
        "title": "📍 Спавны",
        "commands": {
            "spawn": (
                "/spawn",
                "<b>Добавить аккаунт в список спавнов</b>\n\n"
                "/spawn номер_аккаунта название_места\n"
                "Пример: /spawn 12 Батырево банк\n\n"
                "Повторный вызов для того же аккаунта обновит название места."
            ),
            "spawns": (
                "/spawns",
                "<b>Список всех спавнов</b>\n\n"
                "/spawns — показывает все добавленные аккаунты с сервером, ником, паролем и местом спавна."
            ),
            "spawndel": (
                "/spawndel",
                "<b>Убрать аккаунт из спавнов</b>\n\n"
                "/spawndel номер_аккаунта\n"
                "Пример: /spawndel 12\n\n"
                "Сам аккаунт из базы не удаляется — убирается только из списка спавнов."
            ),
        },
    },
}

HELP_INFO_TEXT = (
    "<b>ℹ️ Как это работает</b>\n\n"
    "Дни оплаты дома автоматически списываются каждый день ровно в 00:00 по МСК, "
    "сводное сообщение по всем домам бот обновляет сам (также можно обновить вручную через /hrefresh).\n\n"
    f"За {WARNING_DAYS_LEFT} дня до истечения бот пришлёт предупреждение в чат.\n\n"
    "Если осталось меньше 2 дней (или оплата уже просрочена) — бот дополнительно "
    "упоминает администраторов группы каждые 4 часа, пока не продлите.\n\n"
    "После первого /house бот пришлёт сводное сообщение и попробует закрепить его сам "
    "(если у него есть права админа на закрепление; иначе закрепи вручную)."
)


def build_help_sections_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=section["title"], callback_data=f"help:section:{key}")]
        for key, section in HELP_SECTIONS.items()
    ]
    rows.append([InlineKeyboardButton(text="ℹ️ Как это работает", callback_data="help:info")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_help_section_keyboard(section_key: str) -> InlineKeyboardMarkup:
    section = HELP_SECTIONS[section_key]
    buttons = [
        InlineKeyboardButton(text=label, callback_data=f"help:cmd:{section_key}:{cmd_key}")
        for cmd_key, (label, _) in section["commands"].items()
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text="◀ Назад", callback_data="help:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_help_back_keyboard(section_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀ Назад", callback_data=f"help:section:{section_key}")]]
    )


def build_help_root_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀ Назад", callback_data="help:root")]]
    )


@router.callback_query(F.data == "help:root")
async def help_root(callback: CallbackQuery):
    await callback.message.edit_text("📖 Выбери раздел:", reply_markup=build_help_sections_keyboard())
    await callback.answer()


@router.callback_query(F.data == "help:info")
async def help_info(callback: CallbackQuery):
    await callback.message.edit_text(HELP_INFO_TEXT, parse_mode="HTML", reply_markup=build_help_root_back_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("help:section:"))
async def help_section(callback: CallbackQuery):
    section_key = callback.data.split(":")[2]
    section = HELP_SECTIONS.get(section_key)
    if not section:
        await callback.answer()
        return

    await callback.message.edit_text(
        f"{section['title']}\nВыбери команду:",
        reply_markup=build_help_section_keyboard(section_key),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("help:cmd:"))
async def help_command(callback: CallbackQuery):
    _, _, section_key, cmd_key = callback.data.split(":")
    section = HELP_SECTIONS.get(section_key)
    if not section:
        await callback.answer()
        return

    entry = section["commands"].get(cmd_key)
    if not entry:
        await callback.answer()
        return

    _, text = entry
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=build_help_back_keyboard(section_key))
    await callback.answer()


@router.message(Command("addacc"))
async def cmd_addacc(message: Message):
    # Отделяем саму команду (/addacc или /addacc@BotName) от остального текста, сохраняя переносы строк
    raw_body = re.sub(r"^/\S+[ \t]*", "", message.text or "", count=1).strip()

    usage_text = (
        "Неверный формат.\n\n"
        "<b>1) Один аккаунт:</b>\n"
        "<code>/addacc Минск Lite_Rework MyPass123</code>\n"
        "или <code>/addacc 93 Lite_Rework:MyPass123</code>\n\n"
        "<b>2) Списком (сервер в каждой строке):</b>\n"
        "<code>/addacc\n"
        "93 Nick_One pass1\n"
        "92 Nick_Two:pass2</code>\n\n"
        "<b>3) Списком на один сервер:</b>\n"
        "<code>/addacc 93\n"
        "Nick_One pass1\n"
        "Nick_Two:pass2</code>"
    )

    if not raw_body:
        await message.answer(usage_text, parse_mode="HTML")
        return

    valid_entries, errors = parse_addacc_entries(raw_body)

    if not valid_entries:
        err_block = "\n".join(f"• {html.escape(e)}" for e in errors)
        await message.answer(
            f"❌ Не удалось добавить аккаунты:\n{err_block}\n\n{usage_text}",
            parse_mode="HTML",
        )
        return

    added = await add_accounts_bulk(message.chat.id, valid_entries)

    if len(added) == 1 and not errors:
        acc_id, server_number, server_name, login = added[0]
        await message.answer(
            f"✅ Аккаунт добавлен ({message.from_user.full_name}).\n"
            f"Сервер: {server_name} #{server_number}\n"
            f"Логин: {login}\n"
            f"Уникальный номер аккаунта: {acc_id}"
        )
        return

    lines = [
        f"✅ <b>Добавлено аккаунтов: {len(added)}</b> ({html.escape(message.from_user.full_name)})"
    ]
    for acc_id, server_number, server_name, login in added:
        lines.append(
            f"• №{acc_id} | {html.escape(server_name)} #{server_number} | <code>{html.escape(login)}</code>"
        )

    if errors:
        lines.append(f"\n⚠️ <b>Пропущено строк с ошибками ({len(errors)}):</b>")
        for err in errors:
            lines.append(f"• {html.escape(err)}")

    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("accedit"))
async def cmd_accedit(message: Message):
    args = message.text.split(maxsplit=3)[1:]

    if len(args) < 3 or not args[0].strip().isdigit():
        await message.answer(
            "Неверный формат.\n"
            "Используй: /accedit номер_аккаунта новый_логин новый_пароль\n"
            "Например: /accedit 3 Lite_Rework NewPass456"
        )
        return

    acc_id = int(args[0].strip())
    new_login, new_password = args[1], args[2]

    existing = await get_account_by_id(message.chat.id, acc_id)
    if not existing:
        await message.answer("Аккаунт с таким номером не найден в этой группе.")
        return

    await update_account(message.chat.id, acc_id, new_login, new_password)

    server_name = SERVERS.get(existing["server_number"], "Неизвестный сервер")
    await message.answer(
        f"✏️ Аккаунт №{acc_id} обновлён ({message.from_user.full_name}).\n"
        f"Сервер: {server_name} #{existing['server_number']}\n"
        f"Новый логин: {new_login}"
    )


@router.message(Command("accmark"))
async def cmd_accmark(message: Message):
    args = message.text.split(maxsplit=1)[1:]

    if not args or not args[0].strip().isdigit():
        await message.answer("Используй: /accmark номер_аккаунта\nНапример: /accmark 3")
        return

    acc_id = int(args[0].strip())
    new_state = await toggle_account_currency(message.chat.id, acc_id)

    if new_state is None:
        await message.answer("Аккаунт с таким номером не найден в этой группе.")
        return

    if new_state:
        await message.answer(f"💰 Аккаунт №{acc_id} помечен: есть игровая валюта.")
    else:
        await message.answer(f"Аккаунт №{acc_id}: метка 💰 снята.")


@router.message(Command("accdel"))
async def cmd_accdel(message: Message):
    args = message.text.split(maxsplit=1)[1:]

    if not args or not args[0].strip().isdigit():
        await message.answer("Используй: /accdel номер_аккаунта\nНапример: /accdel 3")
        return

    acc_id = int(args[0].strip())
    existing = await get_account_by_id(message.chat.id, acc_id)

    if not existing:
        await message.answer("Аккаунт с таким номером не найден в этой группе.")
        return

    server_name = SERVERS.get(existing["server_number"], "Неизвестный сервер")
    login = decrypt(existing["login"])

    confirm_kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"delconfirm:{acc_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="delcancel"),
        ]]
    )

    await message.answer(
        f"⚠️ Точно удалить аккаунт №{acc_id}?\n"
        f"Сервер: {server_name}\n"
        f"Логин: {login}\n\n"
        f"Это действие необратимо.",
        reply_markup=confirm_kb,
    )


@router.callback_query(F.data.startswith("delconfirm:"))
async def confirm_delete(callback: CallbackQuery):
    acc_id = int(callback.data.split(":")[1])
    ok = await delete_account(callback.message.chat.id, acc_id)

    if ok:
        await callback.message.edit_text(f"🗑 Аккаунт №{acc_id} удалён.")
    else:
        await callback.message.edit_text("Аккаунт уже удалён или не найден.")
    await callback.answer()


@router.callback_query(F.data == "delcancel")
async def cancel_delete(callback: CallbackQuery):
    await callback.message.edit_text("Удаление отменено.")
    await callback.answer()


@router.message(Command("list"))
@router.message(Command("panel"))
async def cmd_list(message: Message):
    stats = await get_accounts_stats(message.chat.id)
    await message.answer(
        format_list_header(stats),
        parse_mode="HTML",
        reply_markup=build_server_page_keyboard(0, stats["counts_by_server"]),
    )


@router.callback_query(F.data.startswith("page:"))
async def paginate_servers(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    stats = await get_accounts_stats(callback.message.chat.id)
    try:
        await callback.message.edit_text(
            format_list_header(stats),
            parse_mode="HTML",
            reply_markup=build_server_page_keyboard(page, stats["counts_by_server"]),
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await callback.answer()


@router.callback_query(F.data == "noop")
async def noop_callback(callback: CallbackQuery):
    await callback.answer()


# ─────────────────────────────────────────────────────────────
# CALLBACK: показ аккаунтов выбранного сервера
# ─────────────────────────────────────────────────────────────
@router.callback_query(F.data.startswith("server:"))
async def show_server_accounts(callback: CallbackQuery):
    t0 = time.perf_counter()
    parts = callback.data.split(":")
    server_number = int(parts[1])
    server_name = SERVERS.get(server_number, "Неизвестный сервер")

    t1 = time.perf_counter()
    accounts = await get_accounts_for_server(callback.message.chat.id, server_number)
    t2 = time.perf_counter()
    logging.info(
        f"[TIMING] server={server_number} parse={t1-t0:.3f}s db={t2-t1:.3f}s"
    )

    if not accounts:
        await callback.answer(
            f"На сервере {server_name} #{server_number} пока нет сохранённых аккаунтов.",
            show_alert=True,
        )
        return

    text_lines = [f"<b>Аккаунты на {server_name} #{server_number}:</b>\n"]
    for acc in accounts:
        login = html.escape(decrypt(acc['login']))
        password = html.escape(decrypt(acc['password']))
        mark = "💰 " if acc["has_currency"] else ""
        text_lines.append(
            f"{mark}№{acc['id']} | Логин: <code>{login}</code> | Пароль: <code>{password}</code>"
        )
    t3 = time.perf_counter()

    await callback.message.answer("\n".join(text_lines), parse_mode="HTML")
    t4 = time.perf_counter()
    await callback.answer()
    t5 = time.perf_counter()
    logging.info(
        f"[TIMING] decrypt={t3-t2:.3f}s send={t4-t3:.3f}s answer={t5-t4:.3f}s TOTAL={t5-t0:.3f}s"
    )


@router.message(Command("spawn"))
async def cmd_spawn(message: Message):
    args = message.text.split(maxsplit=2)[1:]

    if len(args) < 2 or not args[0].strip().isdigit() or not args[1].strip():
        await message.answer(
            "Неверный формат.\n"
            "Используй: /spawn номер_аккаунта название_места\n"
            "Например: /spawn 12 Батырево банк"
        )
        return

    acc_id = int(args[0].strip())
    location = args[1].strip()

    account = await get_account_by_id(message.chat.id, acc_id)
    if not account:
        await message.answer("Аккаунт с таким номером не найден в этой группе.")
        return

    server_number = account["server_number"]
    server_name = SERVERS.get(server_number, "Неизвестный сервер")
    login = decrypt(account["login"])

    updated = await upsert_spawn(message.chat.id, acc_id, server_number, location)
    header = (
        f"✏️ Место спавна для аккаунта №{acc_id} обновлено."
        if updated
        else f"📍 Аккаунт №{acc_id} добавлен в /spawns."
    )
    await message.answer(
        f"{header}\n"
        f"Сервер: {html.escape(server_name)} #{server_number}\n"
        f"Ник: <code>{html.escape(login)}</code>\n"
        f"Место: {html.escape(location)}",
        parse_mode="HTML",
    )


@router.message(Command("spawns"))
async def cmd_spawns(message: Message):
    spawns = await get_spawns(message.chat.id)
    if not spawns:
        await message.answer("📍 Список спавнов пока пуст. Добавь аккаунт через /spawn номер_аккаунта место.")
        return

    acc_ids = {s["account_id"] for s in spawns}
    accounts_map = await get_accounts_by_ids(message.chat.id, acc_ids)

    chunks = []
    lines = [f"📍 <b>Список спавнов ({len(spawns)}):</b>"]
    current_server = None

    for s in spawns:
        entry_lines = []
        if s["server_number"] != current_server:
            current_server = s["server_number"]
            server_name = SERVERS.get(current_server, "Неизвестный сервер")
            entry_lines.append(f"\n<b>{html.escape(server_name)} #{current_server}</b>")

        acc = accounts_map.get(s["account_id"])
        if acc:
            login_plain = html.escape(decrypt(acc["login"]))
            password_plain = html.escape(decrypt(acc["password"]))
            creds = f"<code>{login_plain}</code> / <code>{password_plain}</code>"
        else:
            creds = "(аккаунт удалён)"

        entry_lines.append(
            f"• №{s['account_id']} | {creds} | 📍 {html.escape(s['location'])}"
        )

        candidate = "\n".join(lines + entry_lines)
        if len(candidate) > TELEGRAM_MAX_LEN:
            chunks.append("\n".join(lines))
            server_name = SERVERS.get(s["server_number"], "Неизвестный сервер")
            lines = [f"<b>{html.escape(server_name)} #{s['server_number']}</b>", entry_lines[-1]]
        else:
            lines.extend(entry_lines)

    if lines:
        chunks.append("\n".join(lines))

    for part in chunks:
        await message.answer(part, parse_mode="HTML")


@router.message(Command("spawndel"))
async def cmd_spawndel(message: Message):
    args = message.text.split(maxsplit=1)[1:]

    if not args or not args[0].strip().isdigit():
        await message.answer("Используй: /spawndel номер_аккаунта\nНапример: /spawndel 12")
        return

    acc_id = int(args[0].strip())
    existing = await get_spawn_by_account_id(message.chat.id, acc_id)
    if not existing:
        await message.answer("Аккаунт с таким номером не найден в списке спавнов.")
        return

    server_name = SERVERS.get(existing["server_number"], "Неизвестный сервер")
    confirm_kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Да, убрать", callback_data=f"spawndelconfirm:{acc_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="spawndelcancel"),
        ]]
    )

    await message.answer(
        f"⚠️ Убрать аккаунт №{acc_id} из списка спавнов?\n"
        f"Сервер: {server_name} #{existing['server_number']}\n"
        f"Место: {existing['location']}\n\n"
        f"(Сам аккаунт из базы не удалится.)",
        reply_markup=confirm_kb,
    )


@router.callback_query(F.data.startswith("spawndelconfirm:"))
async def confirm_spawn_delete(callback: CallbackQuery):
    acc_id = int(callback.data.split(":")[1])
    ok = await delete_spawn(callback.message.chat.id, acc_id)

    if ok:
        await callback.message.edit_text(f"🗑 Аккаунт №{acc_id} убран из списка спавнов.")
    else:
        await callback.message.edit_text("Запись уже удалена или не найдена.")
    await callback.answer()


@router.callback_query(F.data == "spawndelcancel")
async def cancel_spawn_delete(callback: CallbackQuery):
    await callback.message.edit_text("Удаление отменено.")
    await callback.answer()


@router.message(Command("house"))
async def cmd_house(message: Message):
    args = message.text.split()[1:]

    usage = (
        "Используй один из форматов:\n"
        "/house номер_аккаунта дни имя_владельца\n"
        "/house СерверИлиНомер логин пароль дни имя_владельца\n\n"
        "Повторный вызов с тем же аккаунтом/логином продлевает оплату."
    )

    if len(args) == 3:
        # Режим 1: привязка к существующему аккаунту
        acc_id_raw, days_raw, owner_name = args
        if not acc_id_raw.isdigit() or not days_raw.isdigit():
            await message.answer(usage)
            return

        acc_id, days = int(acc_id_raw), int(days_raw)
        account = await get_account_by_id(message.chat.id, acc_id)
        if not account:
            await message.answer("Аккаунт с таким номером не найден в этой группе.")
            return

        house_id, renewed = await upsert_house(
            chat_id=message.chat.id,
            account_id=acc_id,
            server_number=account["server_number"],
            login=None,
            password=None,
            owner_name=owner_name,
            days_paid=days,
        )

    elif len(args) == 5:
        # Режим 2: отдельная запись с логином, паролем и владельцем
        server_raw, login, password, days_raw, owner_name = args
        if not days_raw.isdigit():
            await message.answer(usage)
            return

        resolved = resolve_server(server_raw)
        if not resolved:
            await message.answer(
                f"Не нашёл сервер «{server_raw}». Проверь название или номер (1–{max(SERVERS)})."
            )
            return

        server_number, _ = resolved
        days = int(days_raw)

        house_id, renewed = await upsert_house(
            chat_id=message.chat.id,
            account_id=None,
            server_number=server_number,
            login=login,
            password=password,
            owner_name=owner_name,
            days_paid=days,
        )

    else:
        await message.answer(usage)
        return

    await refresh_house_message(message.bot, message.chat.id)

    action = "Оплата продлена" if renewed else "Дом добавлен в учёт"
    await message.answer(f"🏠 {action} (запись №{house_id}), сводка обновлена выше.")


@router.message(Command("hedit"))
async def cmd_hedit(message: Message):
    args = message.text.split()[1:]

    if len(args) != 2 or not args[0].isdigit() or not args[1].isdigit():
        await message.answer(
            "Используй: /hedit номер_дома новые_дни\n"
            "Например: /hedit 5 30 — продлить дом №5 на 30 дней от сегодня."
        )
        return

    house_id, new_days = int(args[0]), int(args[1])
    existing = await get_house_by_id(message.chat.id, house_id)

    if not existing:
        await message.answer("Запись с таким номером не найдена в учёте домов.")
        return

    await edit_house_days(message.chat.id, house_id, new_days)
    await refresh_house_message(message.bot, message.chat.id)

    await message.answer(f"✏️ Дом №{house_id}: оплата обновлена, осталось {new_days} дн. Сводка обновлена выше.")


@router.message(Command("hdel"))
async def cmd_hdel(message: Message):
    args = message.text.split(maxsplit=1)[1:]

    if not args or not args[0].strip().isdigit():
        await message.answer("Используй: /hdel номер_дома\nНапример: /hdel 5")
        return

    house_id = int(args[0].strip())
    existing = await get_house_by_id(message.chat.id, house_id)

    if not existing:
        await message.answer("Запись с таким номером не найдена в учёте домов.")
        return

    server_name = SERVERS.get(existing["server_number"], "Неизвестный сервер")
    if existing["account_id"] is not None:
        detail = f"аккаунт №{existing['account_id']}"
        if existing["owner_name"]:
            detail += f", владелец {existing['owner_name']}"
    else:
        detail = f"логин {decrypt(existing['login'])}" if existing["login"] else "без логина"

    confirm_kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"housedelconfirm:{house_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="housedelcancel"),
        ]]
    )

    await message.answer(
        f"⚠️ Точно удалить запись о доме №{house_id}?\n"
        f"Сервер: {server_name}\n"
        f"{detail}\n\n"
        f"Это действие необратимо.",
        reply_markup=confirm_kb,
    )


@router.message(Command("hrefresh"))
async def cmd_hrefresh(message: Message):
    await refresh_house_message(message.bot, message.chat.id)
    await message.answer("🔄 Сводка по домам обновлена.")


@router.callback_query(F.data.startswith("housedelconfirm:"))
async def confirm_house_delete(callback: CallbackQuery):
    house_id = int(callback.data.split(":")[1])
    ok = await delete_house(callback.message.chat.id, house_id)

    if ok:
        await callback.message.edit_text(f"🗑 Запись о доме №{house_id} удалена.")
        await refresh_house_message(callback.bot, callback.message.chat.id)
    else:
        await callback.message.edit_text("Запись уже удалена или не найдена.")
    await callback.answer()


@router.callback_query(F.data == "housedelcancel")
async def cancel_house_delete(callback: CallbackQuery):
    await callback.message.edit_text("Удаление отменено.")
    await callback.answer()


@router.message(Command("search"))
@router.message(F.text.regexp(re.compile(r"^/найти(?:@\S+)?(?:\s+|$)", re.IGNORECASE)))
async def cmd_search(message: Message):
    args = message.text.split(maxsplit=1)[1:]

    if not args:
        await message.answer(
            "Используй: /search СерверИлиНомер (или /найти СерверИлиНомер)\n"
            "Например: /search Минск или /найти 93"
        )
        return

    resolved = resolve_server(args[0])
    if not resolved:
        await message.answer(
            f"Не нашёл сервер «{args[0]}». Проверь название или номер (1–{max(SERVERS)})."
        )
        return

    server_number, server_name = resolved
    accounts = await get_accounts_for_server(message.chat.id, server_number)
    linked_ids = await get_linked_account_ids(message.chat.id)
    filtered = [acc for acc in accounts if acc["id"] not in linked_ids]

    if not filtered:
        await message.answer(
            f"На сервере {server_name} #{server_number} нет свободных аккаунтов "
            f"(либо их нет вовсе, либо все уже учтены как дома)."
        )
        return

    text_lines = [f"<b>🔍 Аккаунты на {server_name} #{server_number}:</b>\n"]
    for acc in filtered:
        login = html.escape(decrypt(acc["login"]))
        password = html.escape(decrypt(acc["password"]))
        mark = "💰 " if acc["has_currency"] else ""
        text_lines.append(
            f"{mark}№{acc['id']} | Логин: <code>{login}</code> | Пароль: <code>{password}</code>"
        )

    await message.answer("\n".join(text_lines), parse_mode="HTML")


@router.message(Command("empty", "noservers", "free"))
@router.message(F.text.regexp(re.compile(r"^/(?:пустые|пусто|без_аккаунтов)(?:@\S+)?(?:\s+|$)", re.IGNORECASE)))
async def cmd_empty_servers(message: Message):
    populated = await get_servers_with_any_data(message.chat.id)
    empty_servers = [
        (num, name) for num, name in _SORTED_SERVERS if num not in populated
    ]

    if not empty_servers:
        await message.answer(f"🎉 На всех {len(SERVERS)} серверах уже есть хотя бы один аккаунт!")
        return

    lines = [
        f"📭 <b>Сервера без аккаунтов ({len(empty_servers)} из {len(SERVERS)}):</b>\n"
    ]
    # Группируем по 2 сервера в строку для компактного и удобного чтения
    for i in range(0, len(empty_servers), 2):
        pair = empty_servers[i:i + 2]
        row_str = "   |   ".join(f"<b>#{num}</b> {html.escape(name)}" for num, name in pair)
        lines.append(row_str)

    await message.answer("\n".join(lines), parse_mode="HTML")


# ─────────────────────────────────────────────────────────────
# ЗАПУСК
# ─────────────────────────────────────────────────────────────
async def main():
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    # Обновляем сводку сразу при старте, чтобы счётчики были актуальными сразу после запуска
    try:
        for chat_id in await get_house_chat_ids():
            await refresh_house_message(bot, chat_id)
    except Exception as e:
        logging.warning(f"Не удалось обновить сводку домов при старте: {e}")

    # Сохраняем жёсткие ссылки на фоновые задачи, чтобы сборщик мусора Python не удалил их
    background_tasks = [
        asyncio.create_task(house_daily_scheduler(bot), name="house_daily_scheduler"),
        asyncio.create_task(house_urgent_reminder_scheduler(bot), name="house_urgent_reminder_scheduler"),
    ]
    try:
        await dp.start_polling(bot)
    finally:
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
