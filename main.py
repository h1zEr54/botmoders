import os
import json
import sqlite3
import logging
from contextlib import contextmanager

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor


# ==================================================
# CONFIGURATION
# ==================================================

TOKEN = os.getenv("VK_GROUP_TOKEN")
GROUP_ID = os.getenv("VK_GROUP_ID")
OWNER_ID = os.getenv("OWNER_ID")
DB_PATH = os.getenv("DB_PATH", "data.sqlite3")

if not TOKEN or not GROUP_ID or not OWNER_ID:
    raise RuntimeError(
        "Missing environment variables: "
        "VK_GROUP_TOKEN, VK_GROUP_ID, OWNER_ID"
    )

try:
    GROUP_ID = int(GROUP_ID)
    OWNER_ID = int(OWNER_ID)
except ValueError as exc:
    raise RuntimeError("VK_GROUP_ID and OWNER_ID must be numbers") from exc


# ==================================================
# LOGGING
# ==================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("VKAdminBot")


# ==================================================
# DATABASE
# ==================================================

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
                added_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                warnings INTEGER NOT NULL DEFAULT 0,
                reprimands INTEGER NOT NULL DEFAULT 0
            )
        """)

        # Migration for databases created by older versions of the bot.
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(users)").fetchall()
        }

        if "warnings" not in columns:
            db.execute("""
                ALTER TABLE users
                ADD COLUMN warnings INTEGER NOT NULL DEFAULT 0
            """)

        if "reprimands" not in columns:
            db.execute("""
                ALTER TABLE users
                ADD COLUMN reprimands INTEGER NOT NULL DEFAULT 0
            """)

        # Only the configured OWNER_ID can be the owner.
        db.execute("""
            UPDATE users
            SET role = 'senior'
            WHERE role = 'owner' AND vk_id != ?
        """, (OWNER_ID,))

        db.execute("""
            INSERT INTO users (vk_id, role, added_by)
            VALUES (?, 'owner', ?)
            ON CONFLICT(vk_id)
            DO UPDATE SET role = 'owner'
        """, (OWNER_ID, OWNER_ID))


def get_user(vk_id):
    with database() as db:
        user = db.execute("""
            SELECT vk_id, role, warnings, reprimands
            FROM users
            WHERE vk_id = ?
        """, (vk_id,)).fetchone()

        return dict(user) if user else None


def add_user(vk_id, role, added_by):
    if role not in ("senior", "junior", "member"):
        return False

    if vk_id <= 0 or vk_id == OWNER_ID:
        return False

    with database() as db:
        db.execute("""
            INSERT INTO users (vk_id, role, added_by)
            VALUES (?, ?, ?)
        """, (vk_id, role, added_by))

    return True


def remove_user(vk_id):
    if vk_id == OWNER_ID:
        return False

    with database() as db:
        cursor = db.execute("""
            DELETE FROM users
            WHERE vk_id = ?
        """, (vk_id,))
        return cursor.rowcount > 0


def get_users(role=None):
    with database() as db:
        if role:
            rows = db.execute("""
                SELECT vk_id, role
                FROM users
                WHERE role = ? AND vk_id != ?
                ORDER BY vk_id
            """, (role, OWNER_ID)).fetchall()
        else:
            rows = db.execute("""
                SELECT vk_id, role
                FROM users
                ORDER BY
                    CASE role
                        WHEN 'owner' THEN 0
                        WHEN 'senior' THEN 1
                        WHEN 'junior' THEN 2
                        ELSE 3
                    END,
                    vk_id
            """).fetchall()

        return [dict(row) for row in rows]


# ==================================================
# ROLES
# ==================================================

ROLE_NAMES = {
    "owner": "👑 Владелец",
    "senior": "⭐ Старшая администрация",
    "junior": "🛡 Младшая администрация",
    "member": "👤 Участник"
}


# ==================================================
# KEYBOARDS
# ==================================================

def add_button(kb, title, action, color=VkKeyboardColor.PRIMARY):
    kb.add_button(
        title,
        color=color,
        payload={"action": action}
    )


def main_menu(role):
    kb = VkKeyboard(one_time=False)

    if role == "owner":
        add_button(kb, "👑 Старшая администрация", "seniors")
        add_button(kb, "🛡 Младшая администрация", "juniors")

        kb.add_line()
        add_button(kb, "👥 Все участники", "users")

        kb.add_line()
        add_button(
            kb, "➕ Добавить участника",
            "add_member", VkKeyboardColor.POSITIVE
        )
        add_button(
            kb, "➕ Назначить младшего",
            "add_junior", VkKeyboardColor.POSITIVE
        )

        kb.add_line()
        add_button(kb, "⚙️ Управление", "manage")

        kb.add_line()
        add_button(kb, "📊 Моя статистика", "my_stats")

        return kb.get_keyboard()

    if role == "senior":
        add_button(kb, "🛡 Младшая администрация", "juniors")
        add_button(kb, "👥 Все участники", "users")

        kb.add_line()
        add_button(
            kb, "➕ Добавить участника",
            "add_member", VkKeyboardColor.POSITIVE
        )
        add_button(
            kb, "➕ Назначить младшего",
            "add_junior", VkKeyboardColor.POSITIVE
        )

        kb.add_line()
        add_button(
            kb, "➖ Удалить участника",
            "remove", VkKeyboardColor.NEGATIVE
        )

        kb.add_line()
        add_button(kb, "📊 Моя статистика", "my_stats")

        return kb.get_keyboard()

    if role == "junior":
        add_button(kb, "👥 Все участники", "users")
        add_button(kb, "🛡 Младшая администрация", "juniors")

        kb.add_line()
        add_button(kb, "📊 Моя статистика", "my_stats")

        return kb.get_keyboard()

    if role == "member":
        add_button(kb, "ℹ️ Мой статус", "my_status")
        add_button(kb, "📊 Моя статистика", "my_stats")
        return kb.get_keyboard()

    return None


def management_menu():
    kb = VkKeyboard(one_time=False)

    add_button(
        kb, "➕ Назначить старшего",
        "add_senior", VkKeyboardColor.POSITIVE
    )

    kb.add_line()
    add_button(
        kb, "➖ Снять администратора",
        "remove", VkKeyboardColor.NEGATIVE
    )

    kb.add_line()
    add_button(kb, "⬅️ Назад", "menu")

    return kb.get_keyboard()


def back_menu():
    kb = VkKeyboard(one_time=False)
    add_button(kb, "⬅️ Назад", "menu")
    return kb.get_keyboard()


# ==================================================
# MESSAGE HELPERS
# ==================================================

def send(vk, peer_id, message, keyboard=None):
    vk.messages.send(
        peer_id=peer_id,
        message=message,
        random_id=0,
        keyboard=keyboard
    )


def get_action(message):
    payload = message.get("payload")

    if not payload:
        return None

    try:
        if isinstance(payload, str):
            payload = json.loads(payload)

        if isinstance(payload, dict):
            return payload.get("action")

    except (ValueError, TypeError):
        return None

    return None


# ==================================================
# LISTS
# ==================================================

def show_list(vk, peer_id, role=None):
    users = get_users(role)

    if not users:
        send(vk, peer_id, "Список пока пуст.", back_menu())
        return

    lines = []

    for user in users:
        name = ROLE_NAMES.get(user["role"], "👤 Участник")
        lines.append(
            f"{name}\n"
            f"VK ID: {user['vk_id']}"
        )

    result = "\n\n".join(lines)

    if len(result) > 3500:
        result = result[:3500] + "\n\nСписок сокращён."

    send(vk, peer_id, result, back_menu())


# ==================================================
# PENDING ACTIONS
# ==================================================

pending = {}


def start_input(vk, peer_id, user_id, task, message):
    pending[user_id] = task
    send(vk, peer_id, message, back_menu())


# ==================================================
# MESSAGE HANDLER
# ==================================================

def handle_message(vk, message):
    user_id = int(message.get("from_id", 0))
    peer_id = int(message.get("peer_id", 0))

    # Only private messages from real users.
    if user_id <= 0 or peer_id != user_id:
        return

    text = (message.get("text") or "").strip()
    action = get_action(message)

    # Only registered people can use the bot.
    user = get_user(user_id)
    if not user:
        return

    role = user["role"]

    # Main menu.
    if action == "menu" or text.lower() in ("/start", "старт", "меню"):
        pending.pop(user_id, None)
        send(
            vk,
            peer_id,
            "Главное меню:",
            main_menu(role)
        )
        return

    # Cancel current operation.
    if action == "cancel":
        pending.pop(user_id, None)
        send(vk, peer_id, "Действие отменено.", main_menu(role))
        return

    # ==================================================
    # INPUT PROCESSING
    # ==================================================

    if user_id in pending:
        task = pending[user_id]

        if not text.isdigit():
            send(
                vk,
                peer_id,
                "Отправь числовой VK ID.",
                back_menu()
            )
            return

        target_id = int(text)

        if target_id <= 0 or target_id == user_id:
            send(vk, peer_id, "Некорректный VK ID.", back_menu())
            return

        target = get_user(target_id)

        # Remove user.
        if task == "remove":
            if role not in ("owner", "senior"):
                pending.pop(user_id, None)
                return

            if not target:
                pending.pop(user_id, None)
                send(vk, peer_id, "Пользователь не найден.", main_menu(role))
                return

            if target["role"] == "owner":
                pending.pop(user_id, None)
                send(vk, peer_id, "Нельзя удалить владельца.", main_menu(role))
                return

            # Senior cannot remove another senior.
            if role == "senior" and target["role"] == "senior":
                pending.pop(user_id, None)
                send(vk, peer_id, "Недостаточно прав.", main_menu(role))
                return

            remove_user(target_id)
            pending.pop(user_id, None)
            send(
                vk,
                peer_id,
                f"Пользователь VK ID {target_id} удалён.",
                main_menu(role)
            )
            return

        # Create a new role.
        new_role = {
            "add_member": "member",
            "add_junior": "junior",
            "add_senior": "senior"
        }.get(task)

        allowed = (
            (task == "add_member" and role in ("owner", "senior"))
            or
            (task == "add_junior" and role in ("owner", "senior"))
            or
            (task == "add_senior" and role == "owner")
        )

        if not allowed or not new_role:
            pending.pop(user_id, None)
            send(vk, peer_id, "Недостаточно прав.", main_menu(role))
            return

        if target:
            pending.pop(user_id, None)
            send(
                vk,
                peer_id,
                "Этот пользователь уже есть в системе.",
                main_menu(role)
            )
            return

        try:
            add_user(target_id, new_role, user_id)
        except sqlite3.IntegrityError:
            pending.pop(user_id, None)
            send(
                vk, peer_id,
                "Не удалось добавить пользователя.",
                main_menu(role)
            )
            return

        pending.pop(user_id, None)
        send(
            vk,
            peer_id,
            "Пользователь добавлен!\n"
            f"VK ID: {target_id}\n"
            f"Роль: {ROLE_NAMES[new_role]}",
            main_menu(role)
        )
        return

    # ==================================================
    # LISTS
    # ==================================================

    if action == "seniors" and role == "owner":
        show_list(vk, peer_id, "senior")
        return

    if action == "juniors" and role in ("owner", "senior", "junior"):
        show_list(vk, peer_id, "junior")
        return

    if action == "users" and role in ("owner", "senior", "junior"):
        show_list(vk, peer_id)
        return

    # ==================================================
    # PERSONAL STATUS AND STATISTICS
    # ==================================================

    if action == "my_status":
        send(
            vk,
            peer_id,
            f"Твоя роль: {ROLE_NAMES[role]}",
            main_menu(role)
        )
        return

    if action == "my_stats":
        # Read fresh values from the database.
        stats = get_user(user_id)

        send(
            vk,
            peer_id,
            "📊 ТВОЯ СТАТИСТИКА\n\n"
            f"👤 Статус: {ROLE_NAMES[role]}\n"
            f"⚠️ Предупреждения: {stats['warnings']}\n"
            f"🔴 Выговоры: {stats['reprimands']}",
            main_menu(role)
        )
        return

    # ==================================================
    # ADD USERS
    # ==================================================

    if action == "add_member" and role in ("owner", "senior"):
        start_input(
            vk, peer_id, user_id,
            "add_member",
            "Отправь VK ID нового участника:"
        )
        return

    if action == "add_junior" and role in ("owner", "senior"):
        start_input(
            vk, peer_id, user_id,
            "add_junior",
            "Отправь VK ID младшего администратора:"
        )
        return

    if action == "add_senior" and role == "owner":
        start_input(
            vk, peer_id, user_id,
            "add_senior",
            "Отправь VK ID старшего администратора:"
        )
        return

    # ==================================================
    # REMOVE USERS
    # ==================================================

    if action == "remove" and role in ("owner", "senior"):
        start_input(
            vk, peer_id, user_id,
            "remove",
            "Отправь VK ID пользователя для удаления:"
        )
        return

    # ==================================================
    # MANAGEMENT
    # ==================================================

    if action == "manage" and role == "owner":
        send(
            vk,
            peer_id,
            "Управление администрацией:",
            management_menu()
        )
        return


# ==================================================
# START BOT
# ==================================================

def main():
    init_database()

    session = vk_api.VkApi(token=TOKEN)
    vk = session.get_api()

    longpoll = VkBotLongPoll(session, GROUP_ID)

    logger.info("VK AdminBot started")

    for event in longpoll.listen():
        if event.type != VkBotEventType.MESSAGE_NEW:
            continue

        try:
            message = event.object.message
            handle_message(vk, message)

        except Exception:
            logger.exception("Message processing error")


if __name__ == "__main__":
    main()
