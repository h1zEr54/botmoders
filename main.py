import os
import json
import sqlite3
import logging
import random
import threading
import time
import urllib.request
import urllib.error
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
GOOGLE_SHEETS_URL = os.getenv("GOOGLE_SHEETS_URL")
GOOGLE_SHEETS_TOKEN = os.getenv("GOOGLE_SHEETS_TOKEN")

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
                inactives INTEGER NOT NULL DEFAULT 0,
                mod_rank TEXT DEFAULT 'Нет',
                last_promotion TIMESTAMP,
                appointed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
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
            "inactives": "ALTER TABLE users ADD COLUMN inactives INTEGER NOT NULL DEFAULT 0",
            "mod_rank": "ALTER TABLE users ADD COLUMN mod_rank TEXT DEFAULT 'Нет'",
            "last_promotion": "ALTER TABLE users ADD COLUMN last_promotion TIMESTAMP",
            "appointed_at": "ALTER TABLE users ADD COLUMN appointed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            "added_by": "ALTER TABLE users ADD COLUMN added_by INTEGER",
            "last_roulette": "ALTER TABLE users ADD COLUMN last_roulette TIMESTAMP",
            "immunities": "ALTER TABLE users ADD COLUMN immunities TEXT DEFAULT '{}'",
            "won_prizes": "ALTER TABLE users ADD COLUMN won_prizes TEXT DEFAULT '[]'",
        }

        for column, sql in migrations.items():
            if column not in columns:
                db.execute(sql)

        db.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS onboarding (
                vk_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS onboarding_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_id INTEGER NOT NULL,
                data TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                reviewed_by INTEGER,
                rejection_reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reviewed_at TIMESTAMP
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_onboarding_requests_status
            ON onboarding_requests(status, id)
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS inactive_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_id INTEGER NOT NULL,
                nickname TEXT NOT NULL,
                vk_id INTEGER NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                reviewed_by INTEGER,
                rejection_reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reviewed_at TIMESTAMP
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_inactive_requests_applicant
            ON inactive_requests(applicant_id, id DESC)
        """)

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

        # Every complete pair of warnings becomes one reprimand.
        # This also repairs old local counters on the next bot restart.
        db.execute("""
            UPDATE users
            SET reprimands = reprimands + (warnings / 2),
                warnings = warnings % 2
            WHERE warnings >= 2
        """)


def get_meta(key):
    with database() as db:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_meta(key, value):
    with database() as db:
        db.execute("""
            INSERT INTO meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (key, value))


def get_user(vk_id):
    with database() as db:
        row = db.execute("""
            SELECT vk_id, role, nickname, warnings, reprimands, inactives, mod_rank, last_promotion, appointed_at, last_roulette, immunities, won_prizes, created_at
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
                (vk_id, role, nickname, added_by, warnings, reprimands, inactives, appointed_at)
            VALUES (?, ?, ?, ?, 0, 0, 0, CURRENT_TIMESTAMP)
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


def sheets_request(payload):
    if not GOOGLE_SHEETS_URL or not GOOGLE_SHEETS_TOKEN:
        return False, "Google Таблицы не настроены", None
    data = {"token": GOOGLE_SHEETS_TOKEN, **payload}
    request = urllib.request.Request(
        GOOGLE_SHEETS_URL,
        data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
            if response.status < 200 or response.status >= 300 or not result.get("ok"):
                return False, result.get("error", "Неизвестная ошибка"), result
            return True, None, result
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.exception("Google Sheets request failed")
        return False, str(exc), None


def get_onboarding(vk_id):
    with database() as db:
        row = db.execute(
            "SELECT state, completed FROM onboarding WHERE vk_id = ?", (vk_id,)
        ).fetchone()
        if not row:
            return None
        return {"state": json.loads(row["state"]), "completed": bool(row["completed"])}


def save_onboarding(vk_id, state, completed=False):
    with database() as db:
        db.execute("""
            INSERT INTO onboarding (vk_id, state, completed) VALUES (?, ?, ?)
            ON CONFLICT(vk_id) DO UPDATE SET state=excluded.state, completed=excluded.completed
        """, (vk_id, json.dumps(state, ensure_ascii=False), int(completed)))


def create_inactive_request(applicant_id, nickname, vk_id, start_date, end_date, reason):
    with database() as db:
        cursor = db.execute("""
            INSERT INTO inactive_requests
                (applicant_id, nickname, vk_id, start_date, end_date, reason)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (applicant_id, nickname, vk_id, start_date, end_date, reason))
        return cursor.lastrowid


def get_inactive_request(request_id):
    with database() as db:
        row = db.execute(
            "SELECT * FROM inactive_requests WHERE id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row else None


def get_user_inactive_requests(applicant_id, limit=10):
    with database() as db:
        rows = db.execute("""
            SELECT id, nickname, vk_id, start_date, end_date, reason, status, rejection_reason
            FROM inactive_requests
            WHERE applicant_id = ?
            ORDER BY id DESC LIMIT ?
        """, (applicant_id, limit)).fetchall()
        return [dict(row) for row in rows]


def claim_inactive_request(request_id, reviewer_id):
    with database() as db:
        cursor = db.execute("""
            UPDATE inactive_requests
            SET status = 'reviewing', reviewed_by = ?
            WHERE id = ? AND status = 'pending'
        """, (reviewer_id, request_id))
        return cursor.rowcount == 1


def finish_inactive_request(request_id, status, reviewer_id, rejection_reason=None):
    with database() as db:
        cursor = db.execute("""
            UPDATE inactive_requests
            SET status = ?, reviewed_by = ?, rejection_reason = ?,
                reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'reviewing' AND reviewed_by = ?
        """, (status, reviewer_id, rejection_reason, request_id, reviewer_id))
        return cursor.rowcount == 1


def inactive_moderation_keyboard(request_id):
    kb = VkKeyboard(one_time=False, inline=True)
    kb.add_button("✅ Одобрить", color=VkKeyboardColor.POSITIVE,
                  payload={"action": "inactive_approve", "request_id": request_id})
    kb.add_button("❌ Отказать", color=VkKeyboardColor.NEGATIVE,
                  payload={"action": "inactive_reject", "request_id": request_id})
    return kb.get_keyboard()


def create_onboarding_request(applicant_id, data):
    with database() as db:
        cursor = db.execute(
            "INSERT INTO onboarding_requests (applicant_id, data) VALUES (?, ?)",
            (applicant_id, json.dumps(data, ensure_ascii=False))
        )
        return cursor.lastrowid


def get_onboarding_request(request_id):
    with database() as db:
        row = db.execute(
            "SELECT * FROM onboarding_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["data"] = json.loads(item["data"])
        return item


def claim_onboarding_request(request_id, reviewer_id):
    with database() as db:
        cur = db.execute("""
            UPDATE onboarding_requests
            SET status='reviewing', reviewed_by=?
            WHERE id=? AND status='pending'
        """, (reviewer_id, request_id))
        return cur.rowcount == 1


def finish_onboarding_request(request_id, status, reviewer_id, reason=None):
    with database() as db:
        cur = db.execute("""
            UPDATE onboarding_requests
            SET status=?, reviewed_by=?, rejection_reason=?, reviewed_at=CURRENT_TIMESTAMP
            WHERE id=? AND status='reviewing' AND reviewed_by=?
        """, (status, reviewer_id, reason, request_id, reviewer_id))
        return cur.rowcount == 1


def onboarding_moderation_keyboard(request_id):
    kb = VkKeyboard(one_time=False, inline=True)
    kb.add_button("✅ Одобрить", color=VkKeyboardColor.POSITIVE,
                  payload={"action": "onboarding_approve", "request_id": request_id})
    kb.add_button("❌ Отказать", color=VkKeyboardColor.NEGATIVE,
                  payload={"action": "onboarding_reject", "request_id": request_id})
    return kb.get_keyboard()


def sheets_user_exists(vk_id):
    ok, error, result = sheets_request({"action": "check_user", "user_id": vk_id})
    if not ok:
        return None, error
    return bool(result.get("exists")), None


def register_in_google_sheet(vk_id, data):
    payload = {"action": "register_user", "user_id": vk_id, **data}
    return sheets_request(payload)


def update_nickname_in_google_sheet(vk_id, nickname):
    return sheets_request({
        "action": "update_nickname",
        "user_id": vk_id,
        "nickname": nickname,
    })


def get_stats_from_google_sheet(vk_id):
    return sheets_request({
        "action": "get_user_stats",
        "user_id": vk_id,
    })


def update_user_nickname(vk_id, nickname):
    with database() as db:
        cursor = db.execute(
            "UPDATE users SET nickname = ? WHERE vk_id = ?",
            (nickname, vk_id)
        )
        return cursor.rowcount > 0


def get_broadcast_user_ids():
    with database() as db:
        rows = db.execute(
            "SELECT vk_id FROM users ORDER BY vk_id"
        ).fetchall()
        return [int(row["vk_id"]) for row in rows]


def log_to_google_sheet(target, event_name, admin_id):
    """Update warning/reprimand counters in the new roster sheet."""
    if not GOOGLE_SHEETS_URL or not GOOGLE_SHEETS_TOKEN:
        logger.warning("Google Sheets is not configured; stat update skipped.")
        return False, "Google Sheets не настроены"

    payload = {
        "token": GOOGLE_SHEETS_TOKEN,
        "action": "update_stat",
        "user_id": target["vk_id"],
        "event": event_name,
    }
    request = urllib.request.Request(
        GOOGLE_SHEETS_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
            if response.status < 200 or response.status >= 300 or not result.get("ok"):
                error = result.get("error", "неизвестная ошибка")
                logger.warning("Google Sheets stat update failed: %s", result)
                return False, error
            return True, None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.exception("Could not update moderation stats in Google Sheets")
        return False, str(exc)


def delete_from_google_sheet(vk_id):
    """Delete every Google Sheets history row belonging to this VK user."""
    if not GOOGLE_SHEETS_URL or not GOOGLE_SHEETS_TOKEN:
        logger.info("Google Sheets logging is not configured; skipping user deletion.")
        return

    payload = {
        "token": GOOGLE_SHEETS_TOKEN,
        "action": "delete_user",
        "user_id": vk_id,
    }
    request = urllib.request.Request(
        GOOGLE_SHEETS_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status < 200 or response.status >= 300:
                logger.warning("Google Sheets delete returned HTTP %s", response.status)
    except (urllib.error.URLError, TimeoutError, ValueError):
        logger.exception("Could not delete user history from Google Sheets")

def change_stat(vk_id, column, delta):
    if column not in ("warnings", "reprimands", "inactives"):
        return None

    with database() as db:
        row = db.execute(
            "SELECT role, warnings, reprimands, inactives FROM users WHERE vk_id = ?",
            (vk_id,)
        ).fetchone()

        if not row:
            return None

        if row["role"] not in ("member", "owner"):
            return "not_member"

        current = int(row[column])
        updated = max(0, current + delta)

        db.execute(
            f"UPDATE users SET {column} = ? WHERE vk_id = ?",
            (updated, vk_id)
        )
        return updated


# ============================================================
def change_stat(vk_id, column, delta):
    if column not in ("warnings", "reprimands", "inactives"):
        return None

    with database() as db:
        row = db.execute(
            "SELECT role, warnings, reprimands, inactives FROM users WHERE vk_id = ?",
            (vk_id,)
        ).fetchone()

        if not row:
            return None

        if row["role"] not in ("member", "owner"):
            return "not_member"

        current = int(row[column])
        updated = max(0, current + delta)

        db.execute(
            f"UPDATE users SET {column} = ? WHERE vk_id = ?",
            (updated, vk_id)
        )
        return updated


def give_warning_with_conversion(vk_id):
    """Add one warning; every complete pair converts into one reprimand."""
    with database() as db:
        row = db.execute(
            "SELECT role, warnings, reprimands FROM users WHERE vk_id = ?",
            (vk_id,)
        ).fetchone()

        if not row:
            return None
        if row["role"] not in ("member", "owner"):
            return "not_member"

        total_warnings = int(row["warnings"]) + 1
        converted = total_warnings // 2
        warnings_left = total_warnings % 2
        reprimands_now = int(row["reprimands"]) + converted

        db.execute("""
            UPDATE users
            SET warnings = ?, reprimands = ?
            WHERE vk_id = ?
        """, (warnings_left, reprimands_now, vk_id))

        return {
            "warnings": warnings_left,
            "reprimands": reprimands_now,
            "converted": converted,
        }


# MONTHLY RESET
# ============================================================

def check_monthly_reset():
    now = datetime.now()
    current_key = f"{now.year}-{now.month:02d}"
    saved_key = get_meta("last_inactive_reset")

    if saved_key == current_key:
        return

    with database() as db:
        db.execute("UPDATE users SET inactives = 0")
        db.execute("""
            INSERT INTO meta (key, value) VALUES ('last_inactive_reset', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (current_key,))

    logger.info("Monthly reset of inactives completed for %s", current_key)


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
    "inactives": "неактивов",
}

MOD_RANKS = [
    "Младший модератор",
    "Модератор",
    "Старший модератор",
    "Куратор модерации",
    "Зам.главного модератора",
    "Главный модератор",
]

def display_name(user):
    nickname = (user.get("nickname") or "").strip()
    return nickname if nickname else f"VK ID {user['vk_id']}"


def format_date(date_str):
    if not date_str:
        return "Не было"
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return date_str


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

    won_prizes = set(json.loads(user.get("won_prizes") or "[]"))
    available_prizes = [p for p in ROULETTE_PRIZES if p["id"] not in won_prizes]

    if not available_prizes:
        return "all_won"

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
# DAYS ON POST
# ============================================================

def days_on_post(user):
    if not user.get("appointed_at"):
        return 0
    try:
        appointed = datetime.strptime(user["appointed_at"], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - appointed).days
    except (ValueError, TypeError):
        return 0


# ============================================================
# ROULETTE ADMIN ACTION
# ============================================================

def grant_roulette(vk_id):
    with database() as db:
        db.execute(
            "UPDATE users SET last_roulette = NULL WHERE vk_id = ?",
            (vk_id,)
        )
        return db.total_changes > 0


# ============================================================
# PROMOTION LOGIC
# ============================================================

def update_position_in_google_sheet(vk_id, new_rank):
    if not GOOGLE_SHEETS_URL or not GOOGLE_SHEETS_TOKEN:
        return False, "Google Sheets не настроены"

    payload = {
        "token": GOOGLE_SHEETS_TOKEN,
        "action": "update_position",
        "user_id": vk_id,
        "new_rank": new_rank,
    }
    request = urllib.request.Request(
        GOOGLE_SHEETS_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
            if response.status < 200 or response.status >= 300 or not result.get("ok"):
                return False, result.get("error", "Неизвестная ошибка Google Таблиц")
            return True, None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.exception("Could not update moderator position in Google Sheets")
        return False, str(exc)


def promote_user(vk_id, new_rank):
    synced, sync_error = update_position_in_google_sheet(vk_id, new_rank)
    if not synced:
        return False, sync_error

    with database() as db:
        cursor = db.execute(
            "UPDATE users SET mod_rank = ?, last_promotion = ? WHERE vk_id = ?",
            (new_rank, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), vk_id)
        )
        return cursor.rowcount > 0, None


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

    kb.add_line()
    add_button(kb, "😴 Неактивы", "inactive_menu")
    return kb.get_keyboard()


def admin_panel_keyboard(role):
    kb = VkKeyboard(one_time=False)

    # Взыскания — по две кнопки в строке
    add_button(kb, "⚠️ Предупреждение +", "give_warning")
    add_button(kb, "🔴 Выговор +", "give_reprimand")

    kb.add_line()
    add_button(kb, "➖ Предупреждение", "remove_warning")
    add_button(kb, "➖ Выговор", "remove_reprimand")

    kb.add_line()
    add_button(kb, "📈 Повышение", "promote_user", VkKeyboardColor.POSITIVE)
    add_button(kb, "📉 Понижение", "demote_user", VkKeyboardColor.NEGATIVE)

    kb.add_line()
    add_button(kb, "👥 Участники", "members")
    add_button(kb, "✏️ Изменить никнейм", "rename_nickname")
    kb.add_line()
    add_button(kb, "📢 Объявление", "announcement")

    if role in ("owner", "senior", "junior"):
        kb.add_line()
        add_button(kb, "🎰 Выдать рулетку", "grant_roulette", VkKeyboardColor.POSITIVE)

    if role == "junior":
        kb.add_line()
        add_button(kb, "➕ Участник", "add_member", VkKeyboardColor.POSITIVE)

    if role == "senior":
        kb.add_line()
        add_button(kb, "➕ Участник", "add_member", VkKeyboardColor.POSITIVE)
        add_button(kb, "➕ Младший", "add_junior", VkKeyboardColor.POSITIVE)

    if role == "owner":
        kb.add_line()
        add_button(kb, "➕ Участник", "add_member", VkKeyboardColor.POSITIVE)
        add_button(kb, "➕ Младший", "add_junior", VkKeyboardColor.POSITIVE)

        kb.add_line()
        add_button(kb, "➕ Старший", "add_senior", VkKeyboardColor.POSITIVE)
        add_button(kb, "🛡 Администраторы", "admins")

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


def onboarding_back_keyboard():
    """Back button for a regular user's onboarding form."""
    kb = VkKeyboard(one_time=False)
    add_button(kb, "⬅️ Назад", "onboarding_back")
    return kb.get_keyboard()


def rank_selection_keyboard():
    kb = VkKeyboard(one_time=False)
    for index, rank in enumerate(MOD_RANKS):
        kb.add_button(
            rank,
            color=VkKeyboardColor.PRIMARY,
            payload={"action": "select_rank", "rank": rank}
        )
        if index % 2 == 1 and index < len(MOD_RANKS) - 1:
            kb.add_line()
    kb.add_line()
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


def parse_vk_id(value):
    """Accept a numeric VK ID or a direct vk.com/id123 profile link."""
    import re
    text = str(value or "").strip()

    if text.isdigit():
        user_id = int(text)
        return user_id if user_id > 0 else None

    match = re.fullmatch(
        r"(?:https?://)?(?:www\.|m\.)?vk\.com/id(\d+)/?(?:\?.*)?",
        text,
        re.IGNORECASE
    )
    if not match:
        return None

    user_id = int(match.group(1))
    return user_id if user_id > 0 else None


# ============================================================
# PENDING USER INPUT
# ============================================================

pending = {}


def finish_pending(vk, peer_id, user_id, role, state, value):
    if state.get("task") == "announcement" and state.get("step") == "message":
        announcement = value.strip()
        if not announcement:
            send(vk, peer_id, "Текст объявления не может быть пустым. Отправь текст ещё раз.", back_keyboard())
            return
        if len(announcement) > 4000:
            send(vk, peer_id, "Объявление слишком длинное. Максимум — 4000 символов. Сократи и отправь ещё раз.", back_keyboard())
            return

        recipients = get_broadcast_user_ids()
        sent = 0
        failed = 0
        for recipient_id in recipients:
            if recipient_id == user_id:
                # Автор объявления тоже может получить его, как и остальные пользователи.
                pass
            try:
                vk.messages.send(
                    user_id=recipient_id,
                    message="📢 ОБЪЯВЛЕНИЕ\\n\\n" + announcement,
                    random_id=0
                )
                sent += 1
            except Exception:
                failed += 1
                logger.exception("Announcement delivery failed for VK user %s", recipient_id)

        pending.pop(user_id, None)
        send(
            vk, peer_id,
            "📢 Рассылка завершена.\\n\\n"
            f"✅ Успешно отправлено: {sent}\\n"
            f"❌ Не доставлено: {failed}\\n"
            f"👥 Всего получателей: {len(recipients)}",
            admin_panel_keyboard(role)
        )
        return

    if state["step"] == "target_id":
        target_id = parse_vk_id(value)
        if target_id is None:
            send(
                vk, peer_id,
                "Не удалось распознать VK ID. Отправь число или ссылку вида https://vk.com/id745738637.",
                back_keyboard()
            )
            return

        if target_id <= 0 or (target_id == user_id and role != "owner"):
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

        if task == "rename_nickname":
            state["target_id"] = target_id
            state["step"] = "new_nickname"
            pending[user_id] = state
            send(
                vk, peer_id,
                f"Старый никнейм пользователя: {display_name(target)}\n\n"
                "Отправь новый никнейм:",
                back_keyboard()
            )
            return

        if task in ("give_warning", "remove_warning", "give_reprimand", "remove_reprimand"):
            if target["role"] not in ("member", "owner"):
                pending.pop(user_id, None)
                send(vk, peer_id, "Предупреждения, выговоры и неактивы можно менять только участникам и владельцу.", main_menu(role))
                return

            if "warning" in task:
                column = "warnings"
            elif "reprimand" in task:
                column = "reprimands"
            else:
                column = "inactives"

            delta = -1 if task.startswith("remove_") else 1
            if column == "warnings" and delta == 1:
                result = give_warning_with_conversion(target_id)
            else:
                result = change_stat(target_id, column, delta)
            pending.pop(user_id, None)

            if result is None:
                answer = "Не удалось изменить статистику: участник не найден."
            elif result == "not_member":
                answer = "Это действие доступно только для участников."
            else:
                event_names = {
                    ("warnings", 1): "Выдано предупреждение",
                    ("warnings", -1): "Снято предупреждение",
                    ("reprimands", 1): "Выдан выговор",
                    ("reprimands", -1): "Снят выговор",
                    ("inactives", 1): "Выдан неактив",
                    ("inactives", -1): "Снят неактив",
                }
                synced, sync_error = log_to_google_sheet(
                    target, event_names[(column, delta)], user_id
                )
                if isinstance(result, dict):
                    answer = (
                        f"Готово!\n"
                        f"Участник: {display_name(target)}\n"
                        f"Предупреждений: {result['warnings']}\n"
                        f"Выговоров: {result['reprimands']}"
                    )
                    if result["converted"]:
                        answer += (
                            f"\n\n🔄 Автоматически преобразовано: "
                            f"{result['converted']} предупреждение(й) "
                            "в выговор(ы)."
                        )
                else:
                    answer = (
                        f"Готово!\n"
                        f"Участник: {display_name(target)}\n"
                        f"{STAT_NAMES[column].capitalize()}: {result}"
                    )
                if not synced:
                    answer += (
                        "\n\n⚠️ В боте статистика изменена, "
                        "но Google Таблицы не обновились."
                        f"\nПричина: {sync_error}"
                    )
            send(vk, peer_id, answer, main_menu(role))
            return

        if task == "grant_roulette":
            if grant_roulette(target_id):
                pending.pop(user_id, None)
                send(
                    vk, peer_id,
                    f"✅ Рулетка выдана!\n\n"
                    f"👤 Участник: {display_name(target)}\n"
                    f"🎰 Теперь он может крутить рулетку прямо сейчас.",
                    main_menu(role)
                )
            else:
                pending.pop(user_id, None)
                send(vk, peer_id, "Ошибка при выдаче рулетки. Попробуй позже.", main_menu(role))
            return

        if task in ("promote_user", "demote_user"):
            # Новая должность выбирается кнопкой после ввода VK ID.
            state["target_id"] = target_id
            state["step"] = "choose_rank"
            pending[user_id] = state
            prompt = (
                "Выбери должность, на которую нужно повысить участника:"
                if task == "promote_user"
                else "Выбери должность, на которую нужно понизить участника:"
            )
            send(vk, peer_id, prompt, rank_selection_keyboard())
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

            removed = remove_user(target_id)
            if removed:
                delete_from_google_sheet(target_id)
            pending.pop(user_id, None)
            send(vk, peer_id, f"Пользователь {display_name(target)} удалён из бота.", main_menu(role))
            return

    elif state.get("task") == "inactive_request":
        step = state["step"]
        cleaned = value.strip()

        if step == "nickname":
            if not cleaned or len(cleaned) > 40:
                send(vk, peer_id, "Никнейм должен содержать от 1 до 40 символов.", back_keyboard())
                return
            state["nickname"] = cleaned
            state["step"] = "vk_id"
            pending[user_id] = state
            send(vk, peer_id, "Отправь свой VK ID или ссылку на профиль VK:", back_keyboard())
            return

        if step == "vk_id":
            parsed_vk_id = parse_vk_id(cleaned)
            if parsed_vk_id is None:
                send(
                    vk, peer_id,
                    "Не удалось распознать VK ID. Отправь число или ссылку вида https://vk.com/id745738637.",
                    back_keyboard()
                )
                return
            state["vk_id"] = parsed_vk_id
            state["step"] = "start_date"
            pending[user_id] = state
            send(vk, peer_id, "Укажи дату начала неактива в формате ДД.ММ.ГГГГ:", back_keyboard())
            return

        if step in ("start_date", "end_date"):
            try:
                parsed = datetime.strptime(cleaned, "%d.%m.%Y").date()
            except ValueError:
                send(vk, peer_id, "Неверная дата. Используй формат ДД.ММ.ГГГГ.", back_keyboard())
                return
            state[step] = parsed.strftime("%d.%m.%Y")
            if step == "start_date":
                state["step"] = "end_date"
                pending[user_id] = state
                send(vk, peer_id, "Укажи дату окончания неактива в формате ДД.ММ.ГГГГ:", back_keyboard())
                return
            start_date = datetime.strptime(state["start_date"], "%d.%m.%Y").date()
            if parsed < start_date:
                state["step"] = "end_date"
                pending[user_id] = state
                send(vk, peer_id, "Дата окончания не может быть раньше даты начала. Укажи её ещё раз:", back_keyboard())
                return
            state["step"] = "reason"
            pending[user_id] = state
            send(vk, peer_id, "Укажи причину неактива:", back_keyboard())
            return

        if step == "reason":
            if not cleaned or len(cleaned) > 1000:
                send(vk, peer_id, "Причина должна содержать от 1 до 1000 символов.", back_keyboard())
                return
            state["reason"] = cleaned
            request_id = create_inactive_request(
                user_id, state["nickname"], state["vk_id"],
                state["start_date"], state["end_date"], state["reason"]
            )
            pending.pop(user_id, None)
            send(vk, peer_id, f"✅ Заявка на неактив №{request_id} отправлена модерации. Ожидай решения.", main_menu(role))
            admins = [row for row in get_users() if row["role"] in ("owner", "senior", "junior")]
            message = (
                f"📩 Заявка на неактив №{request_id}\n\n"
                f"👤 Заявитель: {display_name(get_user(user_id) or {'vk_id': user_id, 'nickname': ''})} (VK ID {user_id})\n"
                f"🎮 Никнейм: {state['nickname']}\n"
                f"🔗 VK ID: {state['vk_id']}\n"
                f"📅 Период: {state['start_date']} — {state['end_date']}\n"
                f"📝 Причина: {state['reason']}"
            )
            for admin in admins:
                try:
                    send(vk, int(admin["vk_id"]), message, inactive_moderation_keyboard(request_id))
                except Exception:
                    logger.exception("Could not notify moderator VK ID %s", admin["vk_id"])
            return

    elif state.get("task") == "onboarding_reject_reason":
        reason = value.strip()
        if not reason or len(reason) > 1000:
            send(vk, peer_id, "Причина отказа должна содержать от 1 до 1000 символов.", back_keyboard())
            return
        request_id = state["request_id"]
        request = get_onboarding_request(request_id)
        if not request or request["status"] != "reviewing" or request["reviewed_by"] != user_id:
            pending.pop(user_id, None)
            send(vk, peer_id, "Анкета уже обработана или недоступна.", main_menu(role))
            return
        if not finish_onboarding_request(request_id, "rejected", user_id, reason):
            pending.pop(user_id, None)
            send(vk, peer_id, "Не удалось сохранить отказ. Возможно, анкета уже обработана.", main_menu(role))
            return
        save_onboarding(int(request["applicant_id"]), {}, False)
        pending.pop(user_id, None)
        try:
            send(vk, int(request["applicant_id"]),
                 f"❌ Анкета №{request_id} отклонена.\nПричина: {reason}\n"
                 "Свяжись с администрацией, чтобы исправить данные и отправить анкету повторно.")
        except Exception:
            logger.exception("Could not notify applicant about rejected onboarding %s", request_id)
        send(vk, peer_id, f"Отказ по анкете №{request_id} сохранён.", admin_panel_keyboard(role))
        return

    elif state.get("task") == "inactive_reject_reason":
        reason = value.strip()
        if not reason or len(reason) > 1000:
            send(vk, peer_id, "Причина отказа должна содержать от 1 до 1000 символов.", back_keyboard())
            return
        request_id = state["request_id"]
        request = get_inactive_request(request_id)
        if not request or request["status"] != "reviewing" or request["reviewed_by"] != user_id:
            pending.pop(user_id, None)
            send(vk, peer_id, "Заявка уже обработана или недоступна.", main_menu(role))
            return
        if not finish_inactive_request(request_id, "rejected", user_id, reason):
            pending.pop(user_id, None)
            send(vk, peer_id, "Не удалось сохранить отказ. Возможно, заявка уже обработана.", main_menu(role))
            return
        pending.pop(user_id, None)
        applicant = get_user(int(request["applicant_id"]))
        try:
            send(vk, int(request["applicant_id"]),
                 f"❌ Неактив №{request_id} отказан.\nПричина: {reason}",
                 main_menu(applicant["role"]) if applicant else None)
        except Exception:
            logger.exception("Could not notify applicant about rejected inactive request %s", request_id)
        send(vk, peer_id, f"Отказ по заявке №{request_id} сохранён.", admin_panel_keyboard(role))
        return

    elif state.get("task") == "rename_nickname" and state.get("step") == "new_nickname":
        new_nickname = value.strip()
        if not new_nickname or len(new_nickname) > 40:
            send(vk, peer_id, "Никнейм должен содержать от 1 до 40 символов. Попробуй ещё раз.", back_keyboard())
            return

        target_id = int(state["target_id"])
        target = get_user(target_id)
        if not target:
            pending.pop(user_id, None)
            send(vk, peer_id, "Пользователь не найден в базе бота.", main_menu(role))
            return

        synced, sync_error, _ = sheets_request({
            "action": "update_nickname",
            "user_id": target_id,
            "nickname": new_nickname,
        })
        if not synced:
            pending.pop(user_id, None)
            send(
                vk, peer_id,
                "❌ Не удалось изменить никнейм в Google Таблице. "
                "В базе бота изменения не сохранены.\n"
                f"Причина: {sync_error}",
                admin_panel_keyboard(role)
            )
            return

        update_user_nickname(target_id, new_nickname)
        pending.pop(user_id, None)
        send(
            vk, peer_id,
            f"✅ Никнейм успешно изменён!\n\n"
            f"👤 Был: {display_name(target)}\n"
            f"✏️ Стал: {new_nickname}\n"
            f"🆔 VK ID: {target_id}\n\n"
            "Изменения сохранены в боте и Google Таблице.",
            admin_panel_keyboard(role)
        )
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

    elif state.get("task") == "onboarding":
        fields = [
            ("nickname", "nickname"),
            ("email", "email"),
            ("timezone", "timezone"),
            ("telegram", "telegram"),
            ("telegram_id", "telegram_id"),
            ("forum", "forum"),
            ("discord", "discord"),
            ("discord_id", "discord_id"),
            ("age", "age"),
        ]
        current = state.get("step")
        if current == "age":
            if not value.isdigit() or not (1 <= int(value) <= 99):
                send(vk, peer_id, "Укажи возраст числом.", back_keyboard())
                return
            state["age"] = int(value)
            state["appointment_date"] = datetime.now().strftime("%d.%m.%Y")

            # Do not write to the roster until a moderator approves the form.
            request_id = create_onboarding_request(user_id, state)
            save_onboarding(user_id, {"submitted_request_id": request_id}, False)
            pending.pop(user_id, None)

            vk_link = f"https://vk.com/id{user_id}"
            message = (
                f"📩 Новая анкета на добавление в состав №{request_id}\n\n"
                f"👤 Отправитель: {vk_link} (VK ID: {user_id})\n"
                f"🎮 Игровой ник: {state.get('nickname') or 'Не указан'}\n"
                f"📧 Email: {state.get('email') or 'Не указан'}\n"
                f"🕒 Часовой пояс: {state.get('timezone') or 'Не указан'}\n"
                f"💬 Telegram: {state.get('telegram') or 'Не указан'}\n"
                f"🆔 Telegram ID: {state.get('telegram_id') or 'Не указан'}\n"
                f"🌐 Форум: {state.get('forum') or 'Не указан'}\n"
                f"🎧 Discord: {state.get('discord') or 'Не указан'}\n"
                f"🆔 Discord ID: {state.get('discord_id') or 'Не указан'}\n"
                f"🎂 Возраст: {state.get('age')}"
            )
            admins = [row for row in get_users()
                      if row["role"] in ("owner", "senior", "junior")]
            for admin in admins:
                try:
                    send(vk, int(admin["vk_id"]), message,
                         onboarding_moderation_keyboard(request_id))
                except Exception:
                    logger.exception("Could not notify admin VK ID %s about onboarding", admin["vk_id"])

            send(vk, peer_id,
                 f"✅ Анкета №{request_id} отправлена модерации.\n"
                 "После проверки ты получишь уведомление о решении.",
                 main_menu(role))
            return

        next_steps = {
            "nickname": ("email", "Введи адрес электронной почты:"),
            "email": ("timezone", "Укажи часовой пояс (например, +4):"),
            "timezone": ("telegram", "Укажи Telegram username:"),
            "telegram": ("telegram_id", "Укажи Telegram ID:"),
            "telegram_id": ("forum", "Отправь ссылку на профиль форума:"),
            "forum": ("discord", "Укажи Discord username:"),
            "discord": ("discord_id", "Укажи Discord ID:"),
            "discord_id": ("age", "Укажи возраст числом:"),
        }
        field = current
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 250:
            send(vk, peer_id, "Ответ не должен быть пустым или слишком длинным. Попробуй ещё раз.", onboarding_back_keyboard())
            return
        if field == "email" and ("@" not in cleaned or "." not in cleaned.split("@")[-1]):
            send(vk, peer_id, "Похоже, адрес электронной почты указан неверно. Попробуй ещё раз.", onboarding_back_keyboard())
            return
        if field == "forum" and not cleaned.lower().startswith(("https://", "http://")):
            send(vk, peer_id, "Нужна полная ссылка, начинающаяся с https:// или http://.", onboarding_back_keyboard())
            return
        if field in ("telegram_id", "discord_id") and not cleaned.isdigit():
            send(vk, peer_id, "ID должен содержать только цифры.", onboarding_back_keyboard())
            return
        if field == "timezone":
            if not cleaned.upper().startswith("MSK"):
                cleaned = "MSK " + cleaned if cleaned.startswith(("+", "-")) else "MSK +" + cleaned
        if field == "telegram" and not cleaned.startswith("@"):
            cleaned = "@" + cleaned
        state[field] = cleaned
        next_step, prompt = next_steps[current]
        state["step"] = next_step
        save_onboarding(state["vk_id"], state, False)
        pending[user_id] = state
        send(vk, peer_id, prompt, onboarding_back_keyboard())
        return

    elif state["step"] == "choose_rank":
        rank = str(value).strip()
        if rank not in MOD_RANKS:
            send(vk, peer_id, f"Такой должности нет. Доступные: {', '.join(MOD_RANKS)}. Попробуй ещё раз.", back_keyboard())
            return

        target_id = state["target_id"]
        target = get_user(target_id)
        if not target:
            pending.pop(user_id, None)
            send(vk, peer_id, "Пользователь не найден в базе бота.", main_menu(role))
            return

        current_rank = (target.get("mod_rank") or "").strip()
        current_index = MOD_RANKS.index(current_rank) if current_rank in MOD_RANKS else -1
        new_index = MOD_RANKS.index(rank)

        if state.get("task") == "promote_user":
            if new_index <= current_index:
                send(
                    vk, peer_id,
                    f"❌ Нельзя повысить пользователя с должности «{current_rank or 'Участник'}» на «{rank}».\n"
                    "Кнопка «Повышение» разрешает выбрать только должность выше текущей.",
                    rank_selection_keyboard()
                )
                return
        elif state.get("task") == "demote_user":
            if current_index < 0 or new_index >= current_index:
                send(
                    vk, peer_id,
                    f"❌ Нельзя понизить пользователя с должности «{current_rank or 'Участник'}» на «{rank}».\n"
                    "Кнопка «Понижение» разрешает выбрать только должность ниже текущей.",
                    rank_selection_keyboard()
                )
                return

        promoted, promotion_error = promote_user(target_id, rank)
        if promoted:
            pending.pop(user_id, None)
            send(
                vk, peer_id,
                f"✅ Должность изменена!\n\n"
                f"👤 Участник: VK ID {target_id}\n"
                f"📈 Новая должность: {rank}\n"
                f"📅 Дни на посту сброшены до 0.",
                main_menu(role)
            )
        else:
            pending.pop(user_id, None)
            send(
                vk, peer_id,
                "❌ Не удалось изменить должность в таблице.\n"
                f"Причина: {promotion_error or 'Пользователь не найден в базе бота.'}",
                main_menu(role)
            )
        return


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

    check_monthly_reset()

    user = get_user(user_id)

    if not user:
        return

    role = user["role"]

    # Regular members are not moderators and must never be sent through
    # the moderator onboarding form. Clear any stale onboarding state too.
    if role == "member":
        current_state = pending.get(user_id)
        if current_state and current_state.get("task") == "onboarding":
            pending.pop(user_id, None)
        onboarding_record = get_onboarding(user_id)
        if not onboarding_record or not onboarding_record["completed"]:
            save_onboarding(user_id, {}, True)

    # First-time roster registration is only for the moderator team.
    onboarding = get_onboarding(user_id)
    if role in ("owner", "senior", "junior") and (not onboarding or not onboarding["completed"]):
        if user_id not in pending:
            if onboarding and onboarding["state"]:
                saved_state = onboarding["state"]
                if saved_state.get("submitted_request_id"):
                    send(vk, peer_id,
                         f"⏳ Твоя анкета №{saved_state['submitted_request_id']} уже отправлена модерации. Дождись решения.",
                         main_menu(role))
                    return
                state = saved_state
                pending[user_id] = state
                prompt_by_step = {
                    "nickname": "Заполним анкету модератора. Введи никнейм:",
                    "email": "Введи адрес электронной почты:",
                    "timezone": "Укажи часовой пояс (например, +4):",
                    "telegram": "Укажи Telegram username:",
                    "telegram_id": "Укажи Telegram ID:",
                    "forum": "Отправь ссылку на профиль форума:",
                    "discord": "Укажи Discord username:",
                    "discord_id": "Укажи Discord ID:",
                    "age": "Укажи возраст числом:",
                }
                send(vk, peer_id, "Продолжим заполнение анкеты.\n" + prompt_by_step.get(state.get("step"), "Введи никнейм:"), onboarding_back_keyboard())
                return
            exists, error = sheets_user_exists(user_id)
            if exists is None:
                send(vk, peer_id, "Не удалось проверить Google Таблицу. Анкета пока не начата — попробуй позже.\nПричина: " + str(error))
                return
            if exists:
                save_onboarding(user_id, {}, True)
            else:
                state = {"task": "onboarding", "vk_id": user_id, "step": "nickname"}
                save_onboarding(user_id, state, False)
                pending[user_id] = state
                send(vk, peer_id, "Привет! Перед началом работы заполни короткую анкету модератора.\n\nВведи никнейм:", onboarding_back_keyboard())
                return

    if action == "onboarding_back" and user_id in pending:
        state = pending[user_id]
        if state.get("task") == "onboarding":
            current = state.get("step", "nickname")
            previous_steps = {
                "email": "nickname",
                "timezone": "email",
                "telegram": "timezone",
                "telegram_id": "telegram",
                "forum": "telegram_id",
                "discord": "forum",
                "discord_id": "discord",
                "age": "discord_id",
            }
            prompts = {
                "nickname": "Введи никнейм:",
                "email": "Введи адрес электронной почты:",
                "timezone": "Укажи часовой пояс (например, +4):",
                "telegram": "Укажи Telegram username:",
                "telegram_id": "Укажи Telegram ID:",
                "forum": "Отправь ссылку на профиль форума:",
                "discord": "Укажи Discord username:",
                "discord_id": "Укажи Discord ID:",
                "age": "Укажи возраст числом:",
            }
            previous = previous_steps.get(current, "nickname")
            state.pop(current, None)
            state["step"] = previous
            pending[user_id] = state
            save_onboarding(user_id, state, False)
            send(vk, peer_id,
                 "Вернулись к предыдущему шагу анкеты.\n" + prompts[previous],
                 onboarding_back_keyboard())
            return

    if action == "select_rank" and user_id in pending:
        payload = message.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, TypeError):
                payload = {}
        rank = payload.get("rank") if isinstance(payload, dict) else None
        if pending[user_id].get("step") == "choose_rank" and rank in MOD_RANKS:
            finish_pending(vk, peer_id, user_id, role, pending[user_id], rank)
        else:
            send(vk, peer_id, "Выбор должности устарел. Начни действие заново.", main_menu(role))
        return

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

    if action == "inactive_menu":
        requests = get_user_inactive_requests(user_id)
        if requests:
            status_names = {
                "pending": "⏳ На рассмотрении",
                "reviewing": "⏳ Рассматривается",
                "approved": "✅ Одобрена",
                "rejected": "❌ Отказана",
            }
            lines = []
            for item in requests:
                line = (
                    f"№{item['id']} — {status_names.get(item['status'], item['status'])}\n"
                    f"📅 {item['start_date']} — {item['end_date']}"
                )
                if item["status"] == "rejected" and item.get("rejection_reason"):
                    line += f"\nПричина отказа: {item['rejection_reason']}"
                lines.append(line)
            summary = "ТВОИ ЗАЯВКИ НА НЕАКТИВЫ\n\n" + "\n\n".join(lines)
        else:
            summary = "У тебя пока нет заявок на неактив."
        kb = VkKeyboard(one_time=False)
        add_button(kb, "➕ Подать заявку", "inactive_new", VkKeyboardColor.POSITIVE)
        kb.add_line()
        add_button(kb, "⬅️ В главное меню", "menu")
        send(vk, peer_id, summary, kb.get_keyboard())
        return

    if action == "inactive_new":
        pending[user_id] = {"task": "inactive_request", "step": "nickname"}
        send(vk, peer_id, "Заполним заявку на неактив.\n\nУкажи свой игровой никнейм:", back_keyboard())
        return

    if action in ("inactive_approve", "inactive_reject"):
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав для рассмотрения заявок.", main_menu(role))
            return
        payload = message.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, TypeError):
                payload = {}
        request_id = payload.get("request_id") if isinstance(payload, dict) else None
        if not isinstance(request_id, int):
            send(vk, peer_id, "Не удалось определить номер заявки.", main_menu(role))
            return
        request = get_inactive_request(request_id)
        if not request or request["status"] != "pending":
            send(vk, peer_id, "Эта заявка уже обработана или не найдена.", main_menu(role))
            return
        if not claim_inactive_request(request_id, user_id):
            send(vk, peer_id, "Эту заявку уже рассматривает другой модератор.", main_menu(role))
            return
        if action == "inactive_reject":
            pending[user_id] = {"task": "inactive_reject_reason", "step": "reason", "request_id": request_id}
            send(vk, peer_id, f"Укажи причину отказа по заявке №{request_id}:", back_keyboard())
            return

        ok, error, result = sheets_request({
            "action": "set_inactive",
            "user_id": request["vk_id"],
            "start_date": request["start_date"],
            "end_date": request["end_date"],
        })
        if not ok:
            with database() as db:
                db.execute("""
                    UPDATE inactive_requests SET status='pending', reviewed_by=NULL
                    WHERE id=? AND status='reviewing' AND reviewed_by=?
                """, (request_id, user_id))
            send(vk, peer_id, f"Не удалось записать неактив в Google Таблицу. Заявка возвращена на рассмотрение.\nПричина: {error}", admin_panel_keyboard(role))
            return
        if not finish_inactive_request(request_id, "approved", user_id):
            send(vk, peer_id, "Не удалось зафиксировать одобрение в базе. Проверь Google Таблицу вручную.", admin_panel_keyboard(role))
            return
        applicant = get_user(int(request["applicant_id"]))
        try:
            send(vk, int(request["applicant_id"]),
                 f"✅ Неактив №{request_id} одобрен.\nПериод: {request['start_date']} — {request['end_date']}",
                 main_menu(applicant["role"]) if applicant else None)
        except Exception:
            logger.exception("Could not notify applicant about approved inactive request %s", request_id)
        send(vk, peer_id, f"Заявка №{request_id} одобрена, столбец S обновлён.", admin_panel_keyboard(role))
        return

    if action in ("onboarding_approve", "onboarding_reject"):
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав для рассмотрения анкет.", main_menu(role))
            return
        payload = message.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, TypeError):
                payload = {}
        request_id = payload.get("request_id") if isinstance(payload, dict) else None
        if not isinstance(request_id, int):
            send(vk, peer_id, "Не удалось определить номер анкеты.", main_menu(role))
            return
        request = get_onboarding_request(request_id)
        if not request or request["status"] != "pending":
            send(vk, peer_id, "Эта анкета уже обработана или не найдена.", main_menu(role))
            return
        if not claim_onboarding_request(request_id, user_id):
            send(vk, peer_id, "Эту анкету уже рассматривает другой модератор.", main_menu(role))
            return
        if action == "onboarding_reject":
            pending[user_id] = {
                "task": "onboarding_reject_reason",
                "step": "reason",
                "request_id": request_id
            }
            send(vk, peer_id, f"Укажи причину отказа по анкете №{request_id}:", back_keyboard())
            return

        applicant_id = int(request["applicant_id"])
        ok, error, result = register_in_google_sheet(applicant_id, request["data"])
        if not ok:
            with database() as db:
                db.execute("""
                    UPDATE onboarding_requests SET status='pending', reviewed_by=NULL
                    WHERE id=? AND status='reviewing' AND reviewed_by=?
                """, (request_id, user_id))
            send(vk, peer_id,
                 f"Не удалось добавить пользователя в Google Таблицу. Анкета возвращена на рассмотрение.\nПричина: {error}",
                 admin_panel_keyboard(role))
            return
        if not finish_onboarding_request(request_id, "approved", user_id):
            send(vk, peer_id,
                 "Таблица обновлена, но не удалось зафиксировать решение в базе. Проверь строку пользователя вручную.",
                 admin_panel_keyboard(role))
            return
        save_onboarding(applicant_id, request["data"], True)
        with database() as db:
            db.execute(
                "UPDATE users SET nickname=? WHERE vk_id=?",
                (request["data"].get("nickname", ""), applicant_id)
            )
        try:
            applicant = get_user(applicant_id)
            send(vk, applicant_id,
                 f"✅ Твоя анкета №{request_id} одобрена! Доступ к работе открыт.",
                 main_menu(applicant["role"]) if applicant else None)
        except Exception:
            logger.exception("Could not notify applicant about approved onboarding %s", request_id)
        send(vk, peer_id,
             f"✅ Анкета №{request_id} одобрена. Пользователь добавлен в Google Таблицу.",
             admin_panel_keyboard(role))
        return

    if action == "my_stats":
        ok, error, result = get_stats_from_google_sheet(user_id)
        if not ok:
            send(
                vk, peer_id,
                "❌ Не удалось получить статистику из Google Таблицы.\n"
                f"Причина: {error}",
                main_menu(role)
            )
            return

        stats = result.get("stats")
        if not stats:
            send(
                vk, peer_id,
                "В Google Таблице пока нет строки с твоими данными.",
                main_menu(role)
            )
            return

        send(
            vk, peer_id,
            "📊 ТВОЯ СТАТИСТИКА ИЗ GOOGLE ТАБЛИЦЫ\n\n"
            f"👤 Ник: {stats.get('nickname') or '—'}\n"
            f"📈 Должность: {stats.get('rank') or '—'}\n"
            f"📅 Дата назначения: {stats.get('appointed_date') or '—'}\n"
            f"📅 Последнее повышение: {stats.get('promotion_date') or '—'}\n"
            f"⏳ Дней на посту: {stats.get('days_on_post') or '0'}\n"
            f"📊 Дней на должности: {stats.get('days_in_rank') or '0'}\n"
            f"⚠️ Предупреждения: {stats.get('warnings') or '0/2'}\n"
            f"🔴 Выговоры: {stats.get('reprimands') or '0/3'}\n"
            f"😴 Неактивы: {stats.get('inactive') or 'Нет'}",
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
            "Отправь VK ID пользователя или ссылку на профиль (например, https://vk.com/id745738637):"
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
            "give_warning": "Отправь VK ID или ссылку на профиль участника, которому нужно выдать предупреждение:",
            "remove_warning": "Отправь VK ID или ссылку на профиль участника, у которого нужно снять предупреждение:",
            "give_reprimand": "Отправь VK ID или ссылку на профиль участника, которому нужно выдать выговор:",
            "remove_reprimand": "Отправь VK ID или ссылку на профиль участника, у которого нужно снять выговор:",
        }

        ask(
            vk, peer_id, user_id,
            {"task": action, "step": "target_id"},
            prompts[action]
        )
        return

    if action in ("promote_user", "demote_user"):
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав.", main_menu(role))
            return

        prompt = (
            "Отправь VK ID или ссылку на профиль участника, которого нужно повысить:"
            if action == "promote_user"
            else "Отправь VK ID или ссылку на профиль участника, которого нужно понизить:"
        )
        ask(
            vk, peer_id, user_id,
            {"task": action, "step": "target_id"},
            prompt
        )
        return

    if action == "grant_roulette":
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав.", main_menu(role))
            return

        ask(
            vk, peer_id, user_id,
            {"task": "grant_roulette", "step": "target_id"},
            "Отправь VK ID или ссылку на профиль участника, которому нужно выдать рулетку:"
        )
        return

    if action == "announcement":
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав.", admin_panel_keyboard(role))
            return
        ask(
            vk, peer_id, user_id,
            {"task": "announcement", "step": "message"},
            "📢 Напиши текст объявления. Оно будет отправлено всем пользователям бота — участникам и модераторам.\\n\\nДля отмены нажми «⬅️ Назад»."
        )
        return

    if action == "rename_nickname":
        if role not in ("owner", "senior", "junior"):
            send(vk, peer_id, "Недостаточно прав.", admin_panel_keyboard(role))
            return
        ask(
            vk, peer_id, user_id,
            {"task": "rename_nickname", "step": "target_id"},
            "Отправь VK ID или ссылку на профиль пользователя, которому нужно изменить никнейм:"
        )
        return

    if action == "remove_user":
        if role not in ("owner", "senior"):
            send(vk, peer_id, "Недостаточно прав.", admin_panel_keyboard(role))
            return

        ask(
            vk, peer_id, user_id,
            {"task": "remove_user", "step": "target_id"},
            "Отправь VK ID или ссылку на профиль пользователя, которого нужно удалить:"
        )
        return

    if text:
        send(vk, peer_id, "Выбери действие с помощью кнопок меню.", main_menu(role))


# ============================================================
# START
# ============================================================

def application_notification_worker(vk):
    """Poll the Applications sheet and notify all bot administrators."""
    while True:
        try:
            ok, error, result = sheets_request({"action": "get_new_applications"})
            if ok:
                applications = result.get("applications", [])
                admins = [row for row in get_users()
                          if row["role"] in ("owner", "senior", "junior")]
                for application in applications:
                    row_id = application.get("id")
                    message = (
                        "📩 Поступила новая заявка!\n\n"
                        "🎖 Должность: Младший модератор\n"
                        f"🎮 Игровой ник: {application.get('nickname') or 'Не указан'}\n"
                        f"👤 Имя: {application.get('applicant') or 'Не указано'}\n"
                        f"🕒 Время: {application.get('submitted_at') or 'Не указано'}"
                    )
                    for admin in admins:
                        try:
                            vk.messages.send(user_id=int(admin["vk_id"]),
                                             message=message, random_id=0)
                        except Exception:
                            logger.exception("Could not notify admin VK ID %s", admin["vk_id"])
                    if row_id is not None:
                        ack_ok, ack_error, _ = sheets_request({
                            "action": "mark_application_notified",
                            "application_id": row_id
                        })
                        if not ack_ok:
                            logger.warning("Could not mark application %s: %s", row_id, ack_error)
            else:
                logger.warning("Application polling failed: %s", error)
        except Exception:
            logger.exception("Application notification worker failed")
        time.sleep(30)


def main():
    init_database()
    check_monthly_reset()

    session = vk_api.VkApi(token=TOKEN)
    vk = session.get_api()
    longpoll = VkBotLongPoll(session, GROUP_ID)

    if GOOGLE_SHEETS_URL and GOOGLE_SHEETS_TOKEN:
        threading.Thread(
            target=application_notification_worker,
            args=(vk,),
            daemon=True
        ).start()
        logger.info("Google Sheets application notifications enabled.")
    else:
        logger.warning("Google Sheets notifications disabled: URL/token not configured.")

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
