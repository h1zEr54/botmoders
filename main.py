import os
import json
import sqlite3
import logging
import random
from datetime import datetime, timedelta
from contextlib import contextmanager

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor


# ============================================================
# SETTINGS
# ============================================================

TOKEN = os.getenv("VK_GROUP_TOKEN")
GROUP_ID = os.getenv("VK_GROUP_ID")
OWNER_ID = os.getenv("OWNER_ID")
DB_PATH = os.getenv("DB_PATH", "data.sqlite3")

if not TOKEN or not GROUP_ID or not OWNER_ID:
    raise RuntimeError(
        "Set VK_GROUP_TOKEN, VK_GROUP_ID and OWNER_ID in environment variables."
    )

try:
    GROUP_ID = int(GROUP_ID)
    OWNER_ID = int(OWNER_ID)
except ValueError as exc:
    raise RuntimeError("VK_GROUP_ID and OWNER_ID must be numeric.") from exc

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("vk_admin_bot")


# ============================================================
# DATABASE
# ============================================================

@contextmanager
def database():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_database():
    with database() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                vk_id INTEGER PRIMARY KEY,
                role TEXT NOT NULL,
                nickname TEXT NOT NULL DEFAULT '',
                added_by INTEGER,
                warnings INTEGER NOT NULL DEFAULT 0,
                reprimands INTEGER NOT NULL DEFAULT 0,
                last_roulette TIMESTAMP,
                immunities TEXT DEFAULT '{}',
                won_prizes TEXT DEFAULT '[]',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(users)").fetchall()
        }

        migrations = {
            "nickname": "ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT ''",
            "warnings": "ALTER TABLE users ADD COLUMN warnings INTEGER NOT NULL DEFAULT 0",
            "reprimands": "ALTER TABLE users ADD COLUMN reprimands INTEGER NOT NULL DEFAULT 0",
            "added_by": "ALTER TABLE users ADD COLUMN added_by INTEGER",
            "last_roulette": "ALTER TABLE users ADD COLUMN last_roulette TIMESTAMP",
            "immunities": "ALTER TABLE users ADD COLUMN immunities TEXT DEFAULT '{}'",
            "won_prizes": "ALTER TABLE users ADD COLUMN won_prizes TEXT DEFAULT '[]'",
        }

        for column, sql in migrations.items():
            if column not in columns:
                db.execute(sql)

        db.execute("""
            UPDATE users
            SET role = 'senior'
            WHERE role = 'owner' AND vk_id != ?
        """, (OWNER_ID,))

        db.execute("""
            INSERT INTO users (vk_id, role, nickname, added_by)
            VALUES (?, 'owner', 'Владелец', ?)
            ON CONFLICT(vk_id) DO UPDATE SET role = 'owner'
        """, (OWNER_ID, OWNER_ID))


def get_user(vk_id):
    with database() as db:
        row = db.execute("""
            SELECT vk_id, role, nickname, warnings, reprimands, last_roulette, immunities, won_prizes
            FROM users
            WHERE vk_id = ?
        """, (vk_id,)).fetchone()
        return dict(row) if row else None


def add_user(vk_id, role, nickname, added_by):
    if role not in ("senior", "junior", "member"):
        return False
    if vk_id <= 0 or vk_id == OWNER_ID:
        return False

    with database() as db:
        db.execute("""
            INSERT INTO users
                (vk_id, role, nickname, added_by, warnings, reprimands)
            VALUES (?, ?, ?, ?, 0, 0)
        """, (vk_id, role, nickname.strip(), added_by))
    return True


def remove_user(vk_id):
    if vk_id == OWNER_ID:
        return False
    with database() as db:
        cursor = db.execute("DELETE FROM users WHERE vk_id = ?", (vk_id,))
        return cursor.rowcount > 0


def get_users(role=None):
    with database() as db:
        if role:
            rows = db.execute("""
                SELECT vk_id, role, nickname
                FROM users
                WHERE role = ? AND vk_id != ?
                ORDER BY nickname COLLATE NOCASE
            """, (role, OWNER_ID)).fetchall()
        else:
            rows = db.execute("""
                SELECT vk_id, role, nickname
                FROM users
                ORDER BY
                    CASE role
                        WHEN 'owner' THEN 0
                        WHEN 'senior' THEN 1
                        WHEN 'junior' THEN 2
                        ELSE 3
                    END,
                    nickname COLLATE NOCASE
            """).fetchall()
        return [dict(row) for row in rows]


def change_stat(vk_id, column, delta):
    if column not in ("warnings", "reprimands"):
        return None

    with database() as db:
        row = db.execute(
            "SELECT role, warnings, reprimands FROM users WHERE vk_id = ?",
            (vk_id,)
        ).fetchone()

        if not row:
            return None

        if row["role"] != "member":
            return "not_member"

        current = int(row[column])
        updated = max(0, current + delta)

        db.execute(
            f"UPDATE users SET {column} = ? WHERE vk_id = ?",
            (updated, vk_id)
        )
        return updated


# ============================================================
# ROLES / TEXT
# ============================================================

ROLE_NAMES = {
    "owner": "👑 Владелец",
    "senior": "⭐ Старший администратор",
    "junior": "🛡 Младший администратор",
    "member": "👤 Участник",
}

STAT_NAMES = {
    "warnings": "предупреждений",
    "reprimands": "выговоров",
}


def display_name(user):
    nickname = (user.get("nickname") or "").strip()
    return nickname if nickname else f"VK ID {user['vk_id']}"


# ============================================================
# ROULETTE LOGIC
# ============================================================

ROULETTE_PRIZES = [
    {"id": "immunity_warning", "text": "Иммунитет от предупреждения", "weight": 20},
    {"id": "immunity_reprimand", "text": "Иммунитет от выговора", "weight": 10},
    {"id": "remove_warning", "text": "Снятие предупреждения", "weight": 20},
    {"id": "remove_reprimand", "text": "Снятие выговора", "weight": 10},
    {"id": "day_off_3", "text": "Выходной на 3 дня", "weight": 15},
    {"id": "day_off_1", "text": "Выходной на 1 день", "weight": 25},
]

ROULETTE_COOLDOWN_DAYS = 30


def can_spin_roulette(user):
    if not user.get("last_roulette"):
        return True, 0

    last_spin = datetime.strptime(user["last_roulette"], "%Y-%m-%d %H:%M:%S")
    next_spin = last_spin + timedelta(days=ROULETTE_COOLDOWN_DAYS)
    now = datetime.now()

    if now >= next_spin:
        return True, 0

    delta = next_spin - now
    return False, int(delta.total_seconds())


def spin_roulette(vk_id):
    user = get_user(vk_id)
    if not user:
        return None

    can_spin, _ = can_spin_roulette(user)
    if not can_spin:
        return None

    # Получаем список уже выигранных призов
    won_prizes = set(json.loads(user.get("won_prizes") or "[]"))

    # Фильтруем призы, которые ещё не выиграны
    available_prizes = [p for p in ROULETTE_PRIZES if p["id"] not in won_prizes]

    if not available_prizes:
        return "all_won"  # Все призы уже выиграны

    # Выбираем случайный приз из доступных (с учетом веса)
    total_weight = sum(p["weight"] for p in available_prizes)
    r = random.randint(1, total_weight)
    current = 0
    prize = None
    for p in available_prizes:
        current += p["weight"]
        if r <= current:
            prize = p
            break

    if not prize:
        return None

    # Обновляем базу данных
    with database() as db:
        if prize["id"] in ("immunity_warning", "immunity_reprimand"):
            immunities = json.loads(user.get("immunities") or "{}")
            immunities[prize["id"]] = immunities.get(prize["id"], 0) + 1
            won_prizes.add(prize["id"])
            db.execute(
                "UPDATE users SET last_roulette = ?, immunities = ?, won_prizes = ? WHERE vk_id = ?",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), json.dumps(immunities), json.dumps(list(won_prizes)), vk_id)
            )
        elif prize["id"] == "remove_warning":
            won_prizes.add(prize["id"])
            db.execute(
                "UPDATE users SET last_roulette = ?, warnings = MAX(0, warnings - 1), won_prizes = ? WHERE vk_id = ?",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), json.dumps(list(won_prizes)), vk_id)
            )
        elif prize["id"] == "remove_reprimand":
            won_prizes.add(prize["id"])
            db.execute(
                "UPDATE users SET last_roulette = ?, reprimands = MAX(0, reprimands - 1), won_prizes = ? WHERE vk_id = ?",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), json.dumps(list(won_prizes)), vk_id)
            )
        else:
            won_prizes.add(prize["id"])
            db.execute(
                "UPDATE users SET last_roulette = ?, won_prizes = ? WHERE vk_id = ?",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), json.dumps(list(won_prizes)), vk_id)
            )

    return prize["text"]


def format_time_left(seconds):
    if seconds <= 0:
        return "Доступно сейчас"
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60

    parts = []
    if days > 0:
        parts.append(f"{days} дн.")
    if hours > 0:
        parts.append(f"{hours} ч.")
    if minutes > 0:
        parts.append(f"{minutes} мин.")

    return " ".join(parts) if parts else "меньше минуты"


# ============================================================
# KEYBOARDS
# ============================================================

def add_button(kb, title, action, color=VkKeyboardColor.PRIMARY):
    kb.add_button(title, color=color, payload={"action": action})


def main_menu(role):
    kb = VkKeyboard(one_time=False)

    if role in ("owner", "senior", "junior"):
        add_button(kb, "📋 Админ-панель", "admin_panel")
        kb.add_line()

    add_button(kb, "📊 Моя статистика", "my_stats")
    add_button(kb, "🎰 Рулетка", "roulette", VkKeyboardColor.POSITIVE)

    if role == "member":
        kb.add_line()
        add_button(kb, "ℹ️ Мой статус", "my_status")

    return kb.get_keyboard()


def admin_panel_keyboard(role):
    kb = VkKeyboard(one_time=False)

    add_button(kb, "⚠️ Выдать предупреждение", "give_warning")
    add_button(kb, "➖ Снять предупреждение", "remove_warning")

    kb.add_line()
    add_button(kb, "🔴 Выдать выговор", "give_reprimand")
    add_button(kb, "➖ Снять выговор", "remove_reprimand")

    kb.add_line()
    add_button(kb, "👥 Список участников", "members")

    if role == "junior":
        kb.add_line()
        add_button(kb, "➕ Добавить участника", "add_member", VkKeyboardColor.POSITIVE)

    if role == "senior":
        kb.add_line()
        add_button(kb, "➕ Добавить участника", "add_member", VkKeyboardColor.POSITIVE)
        add_button(kb, "➕ Добавить младшего", "add_junior", VkKeyboardColor.POSITIVE)

    if role == "owner":
        kb.add_line()
        add_button(kb, "➕ Добавить участника", "add_member", VkKeyboardColor.POSITIVE)
        add_button(kb, "➕ Добавить младшего", "add_junior", VkKeyboardColor.POSITIVE)

        kb.add_line()
        add_button(kb, "➕ Добавить старшего", "add_senior", VkKeyboardColor.POSITIVE)
        add_button(kb, "👥 Администраторы", "admins")

    if role in ("owner", "senior"):
        kb.add_line()
        add_button(kb, "➖ Удалить пользователя", "remove_user", VkKeyboardColor.NEGATIVE)

    kb.add_line()
    add_button(kb, "⬅️ В главное меню", "menu")
    return kb.get_keyboard()


def back_keyboard():
    kb = VkKeyboard(one_time=False)
    add_button(kb, "⬅️ Назад", "admin_panel")
    return kb.get_keyboard()


# ============================================================
# VK HELPERS
# ============================================================

def send(vk, peer_id, message, keyboard=None):
    params = {
        "peer_id": peer_id,
        "message": message,
        "random_id": 0,
    }
    if keyboard is not None:
        params["keyboard"] = keyboard
    vk.messages.send(**params)


def parse_action(message):
    payload = message.get("payload")
    if not payload:
        return None
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if isinstance(payload, dict):
            return payload.get("action")
    except (ValueError, TypeError):
        pass
    return None


def ask(vk, peer_id, user_id, state, prompt):
    pending[user_id] = state
    send(vk, peer_id, prompt, back_keyboard())


# ============================================================
# PENDING USER INPUT
# ============================================================

pending = {}


def finish_pending(vk, peer_id, user_id, role, state, value):
    """Process the next text message in a multi-step admin action."""

    if state["step"] == "target_id":
        if not value.isdigit():
            send(vk, peer_id, "Введи числовой VK ID.", back_keyboard())
            return

        target_id = int(value)
        if target_id <= 0 or target_id == OWNER_ID or target_id == user_id:
            pending.pop(user_id, None)
            send(vk, peer_id, "Этот VK ID нельзя использовать.", main_menu(role))
            return

        task = state["task"]

        if task in ("add_member", "add_junior", "add_senior"):
            if get_user(target_id):
                pending.pop(user_id, None)
                send(vk, peer_id, "Этот пользователь уже зарегистрирован.", main_menu(role))
                return

            state["target_id"] = target_id
            state["step"] = "nickname"
            pending[user_id] = state
            send(vk, peer_id, "Теперь отправь никнейм участника (как его показывать в боте):", back_keyboard())
            return

        target = get_user(target_id)
        if not target:
            pending.pop(user_id, None)
            send(vk, peer_id, "Пользователь не найден в базе бота.", main_menu(role))
            return

        if task in ("give_warning", "remove_warning", "give_reprimand", "remove_reprimand"):
            if target["role"] != "member":
                pending.pop(user_id, None)
                send(vk, peer_id, "Предупреждения и выговоры можно менять только участникам.", main_menu(role))
                return

            column = "warnings" if "warning" in task else "reprimands"
            delta = -1 if task.startswith("remove_") else 1
            result = change_stat(target_id, column, delta)
            pending.pop(user_id, None)

            if result is None:
                answer = "Не удалось изменить статистику: участник не найден."
            elif result == "not_member":
                answer = "Это действие доступно только для участников."
            else:
                answer = (
                    f"Готово!\n"
                    f"Участник: {display_name(target)}\n"
                    f"{STAT_NAMES[column].capitalize()}: {result}"
                )
            send(vk, peer_id, answer, main_menu(role))
            return

        if task == "remove_user":
            if target["role"] == "owner":
                pending.pop(user_id, None)
                send(vk, peer_id, "Нельзя удалить владельца.", main_menu(role))
                return
            if role == "senior" and target["role"] == "senior":
                pending.pop(user_id, None)
                send(vk, peer_id, "Старший администратор не может удалить другого старшего.", main_menu(role))
                return

            remove_user(target_id)
            pending.pop(user_id, None)
            send(vk, peer_id, f"Пользователь {display_name(target)} удалён из бота.", main_menu(role))
            return

    elif state["step"] == "nickname":
        nickname = value.strip()
        if not nickname or len(nickname) > 40:
            send(vk, peer_id, "Никнейм должен содержать от 1 до 40 символов. Попробуй ещё раз.", back_keyboard())
            return

        task = state["task"]
        target_id = state["target_id"]
        new_role = {
            "add_member": "member",
            "add_junior": "junior",
            "add_senior": "senior",
        }[task]

        try:
            add_user(target_id, new_role, nickname, user_id)
        except sqlite3.IntegrityError:
            pending.pop(user_id, None)
            send(vk, peer_id, "Не удалось добавить пользователя. Возможно, он уже зарегистрирован.", main_menu(role))
            return

        pending.pop(user_id, None)
        send(
            vk,
            peer_id,
            f"✅ Пользователь добавлен!\n\n"
            f"👤 Никнейм: {nickname}\n"
            f"🆔 VK ID: {target_id}\n"
            f"Роль: {ROLE_NAMES[new_role]}",
            main_menu(role)
        )


# ============================================================
# MAIN MESSAGE HANDLER
# ============================================================

def handle_message(vk, message):
    user_id = int(message.get("from_id", 0))
    peer_id = int(message.get("peer_id", 0))

    if user_id <= 0 or peer_id != user_id:
        return

    text = (message.get("text") or "").strip()
    action = parse_action(message)

    user = get_user(user_id)

    if not user:
        return

    role = user["role"]

    if user_id in pending and text and action not in ("menu", "admin_panel"):
        finish_pending(vk, peer_id, user_id, role, pending[user_id], text)
        return

    if action in ("menu", "cancel") or text.lower() in ("/start", "старт", "меню"):
        pending.pop(user_id, None)
        nickname = display_name(user)
        send(
            vk,
            peer_id,
            f"Привет, {nickname}! 👋\n\n"
            f"Твоя роль: {ROLE_NAMES[role]}\n"
            f"Вот твоё меню:",
            main_menu(role)
        )
        return

    if action == "admin_panel":
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "У тебя нет доступа к админ-панели.", main_menu(role))
            return
        pending.pop(user_id, None)
        send(vk, peer_id, "⚙️ Админ-панель:", admin_panel_keyboard(role))
        return

    if action == "my_stats":
        stats = get_user(user_id)
        can_spin, seconds_left = can_spin_roulette(stats)
        
        roulette_status = "Доступна!" if can_spin else f"Через {format_time_left(seconds_left)}"
        
        immunities = json.loads(stats.get("immunities") or "{}")
        immunity_text = ""
        if immunities.get("immunity_warning", 0) > 0:
            immunity_text += f"\n🛡 Иммунитетов от предупреждения: {immunities['immunity_warning']}"
        if immunities.get("immunity_reprimand", 0) > 0:
            immunity_text += f"\n🛡 Иммунитетов от выговора: {immunities['immunity_reprimand']}"

        send(
            vk,
            peer_id,
            f"📊 ТВОЯ СТАТИСТИКА\n\n"
            f"Привет, {display_name(user)}!\n"
            f"👤 Статус: {ROLE_NAMES[role]}\n"
            f"⚠️ Предупреждения: {stats['warnings']}\n"
            f"🔴 Выговоры: {stats['reprimands']}\n"
            f"🎰 Рулетка: {roulette_status}"
            f"{immunity_text}",
            main_menu(role)
        )
        return

    if action == "roulette":
        can_spin, seconds_left = can_spin_roulette(user)
        if not can_spin:
            send(
                vk, peer_id,
                f"🎰 Рулетка пока недоступна.\n"
                f"Следующая попытка через: {format_time_left(seconds_left)}",
                main_menu(role)
            )
            return

        prize = spin_roulette(user_id)
        if prize == "all_won":
            send(
                vk, peer_id,
                "🎉 Ты уже выиграл все возможные призы! Жди следующих обновлений.",
                main_menu(role)
            )
        elif prize:
            send(
                vk, peer_id,
                f"🎉 Ты крутанул рулетку и выиграл:\n\n"
                f"🏆 {prize}\n\n"
                f"Следующая попытка будет доступна через 30 дней.",
                main_menu(role)
            )
        else:
            send(vk, peer_id, "Ошибка при вращении рулетки. Попробуй позже.", main_menu(role))
        return

    if action == "my_status":
        send(
            vk,
            peer_id,
            f"Привет, {display_name(user)}!\n"
            f"Твоя роль: {ROLE_NAMES[role]}",
            main_menu(role)
        )
        return

    if action == "members" and role in ("owner", "senior", "junior"):
        rows = get_users("member")
        if not rows:
            send(vk, peer_id, "Пока нет зарегистрированных участников.", back_keyboard())
            return

        lines = [
            f"👤 {display_name(row)} — VK ID: {row['vk_id']}"
            for row in rows
        ]
        result = "👥 УЧАСТНИКИ\n\n" + "\n".join(lines)
        send(vk, peer_id, result[:3500], back_keyboard())
        return

    if action == "admins" and role == "owner":
        rows = get_users()
        admins = [row for row in rows if row["role"] in ("owner", "senior", "junior")]
        if not admins:
            send(vk, peer_id, "Администраторов пока нет.", back_keyboard())
            return
        lines = [
            f"{ROLE_NAMES[row['role']]}\n{display_name(row)} — VK ID: {row['vk_id']}"
            for row in admins
        ]
        send(vk, peer_id, "🛡 АДМИНИСТРАТОРЫ\n\n" + "\n\n".join(lines)[:3500], back_keyboard())
        return

    add_actions = {
        "add_member": ("owner", "senior", "junior"),
        "add_junior": ("owner", "senior"),
        "add_senior": ("owner",),
    }

    if action in add_actions:
        if role not in add_actions[action]:
            send(vk, peer_id, "Недостаточно прав для этого действия.", admin_panel_keyboard(role))
            return

        ask(
            vk, peer_id, user_id,
            {"task": action, "step": "target_id"},
            "Отправь числовой VK ID пользователя:"
        )
        return

    moderation_actions = (
        "give_warning",
        "remove_warning",
        "give_reprimand",
        "remove_reprimand",
    )

    if action in moderation_actions:
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав.", main_menu(role))
            return

        prompts = {
            "give_warning": "Отправь VK ID участника, которому нужно выдать предупреждение:",
            "remove_warning": "Отправь VK ID участника, у которого нужно снять предупреждение:",
            "give_reprimand": "Отправь VK ID участника, которому нужно выдать выговор:",
            "remove_reprimand": "Отправь VK ID участника, у которого нужно снять выговор:",
        }

        ask(
            vk, peer_id, user_id,
            {"task": action, "step": "target_id"},
            prompts[action]
        )
        return

    if action == "remove_user":
        if role not in ("owner", "senior"):
            send(vk, peer_id, "Недостаточно прав.", admin_panel_keyboard(role))
            return

        ask(
            vk, peer_id, user_id,
            {"task": "remove_user", "step": "target_id"},
            "Отправь VK ID пользователя, которого нужно удалить:"
        )
        return

    if text:
        send(vk, peer_id, "Выбери действие с помощью кнопок меню.", main_menu(role))


# ============================================================
# START
# ============================================================

def main():
    init_database()

    session = vk_api.VkApi(token=TOKEN)
    vk = session.get_api()
    longpoll = VkBotLongPoll(session, GROUP_ID)

    logger.info("VK admin bot started. Group ID: %s", GROUP_ID)

    for event in longpoll.listen():
        if event.type != VkBotEventType.MESSAGE_NEW:
            continue

        try:
            handle_message(vk, event.object.message)
        except Exception:
            logger.exception("Error while processing incoming message")


if __name__ == "__main__":
    main()
