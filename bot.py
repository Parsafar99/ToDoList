import asyncio
import base64
import calendar
import datetime
import io
import json
import logging
import os
import sqlite3
import urllib.request
from zoneinfo import ZoneInfo

try:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    HAS_MATPLOTLIB = True
except ImportError:
    matplotlib = None
    plt = None
    HAS_MATPLOTLIB = False

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))
TIMEZONE_STR = os.environ.get("TIMEZONE", "Europe/Rome")
DB_PATH = os.environ.get("DB_PATH", "focus_bot.db")
BACKUP_PATH = os.environ.get("BACKUP_PATH", "parsa_farnia_backup.json")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "")
GITHUB_FILE_PATH = os.environ.get("GITHUB_FILE_PATH", "parsa_farnia_backup.json")

TZ = ZoneInfo(TIMEZONE_STR)

SECTION_EMOJI = {
    "Books": "📚",
    "Movies": "🎬",
    "Fitness": "💪",
    "University": "🎓",
    "Productivity": "⚡",
    "Self-Care": "🧴",
    "Groceries": "🥗",
    "Money": "💰",
    "General": "✨",
}

IMPORTANCE_LEVELS = {
    "CRITICAL": ("🔥 Exam / Critical", 4),
    "HIGH": ("⚡ High Importance", 3),
    "MEDIUM": ("🌿 Medium", 2),
    "LOW": ("🌊 Chill / Low", 1),
}


def init_db() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                section TEXT NOT NULL DEFAULT 'General',
                importance TEXT NOT NULL DEFAULT 'MEDIUM',
                repeat_mode TEXT NOT NULL DEFAULT 'DAILY',
                target_count INTEGER NOT NULL DEFAULT 1,
                done_today INTEGER NOT NULL DEFAULT 0,
                done_week INTEGER NOT NULL DEFAULT 0,
                done_month INTEGER NOT NULL DEFAULT 0,
                done_total INTEGER NOT NULL DEFAULT 0,
                remind_time TEXT DEFAULT '09:00',
                photo_file_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS calendar_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                event_date TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'Birthday',
                note TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fitness_profile (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                weight_kg REAL,
                height_cm REAL,
                waist_cm REAL,
                chest_cm REAL,
                steps_today INTEGER DEFAULT 0,
                photo_file_id TEXT,
                latest_outcome TEXT DEFAULT '',
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.execute("INSERT OR IGNORE INTO fitness_profile (id) VALUES (1)")
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('focused_task_id', NULL)")
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('water_today', '0')")
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('last_daily_msg_id', NULL)")
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('sent_reminders', '{}')")
        conn.commit()


def get_state(key: str) -> str | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def set_state(key: str, value: str | None) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()


def get_focused_task() -> dict | None:
    fid = get_state("focused_task_id")
    if not fid:
        return None
    try:
        tid = int(fid)
    except ValueError:
        return None
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        return dict(row) if row else None


def step_task_progress(task_id: int, amount: int = 1) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return None
        done_today = int(row["done_today"]) + amount
        done_week = int(row["done_week"]) + amount
        done_month = int(row["done_month"]) + amount
        done_total = int(row["done_total"]) + amount
        conn.execute(
            """
            UPDATE tasks
            SET done_today = ?, done_week = ?, done_month = ?, done_total = ?
            WHERE id = ?
            """,
            (done_today, done_week, done_month, done_total, task_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(updated) if updated else None


def detect_section(title: str) -> str:
    low = title.lower()
    if any(k in low for k in ["book", "read", "chapter", "novel"]):
        return "Books"
    if any(k in low for k in ["movie", "film", "series", "show", "watch"]):
        return "Movies"
    if any(k in low for k in ["workout", "gym", "run", "weight", "fitness", "water", "glass", "supplement", "vitamin"]):
        return "Fitness"
    if any(k in low for k in ["uni", "university", "exam", "feb", "june", "lecture", "course", "study"]):
        return "University"
    if any(k in low for k in ["skin", "hair", "cleanser", "serum", "spf", "self-care", "shower"]):
        return "Self-Care"
    if any(k in low for k in ["grocery", "groceries", "meal", "cook", "oats", "protein"]):
        return "Groceries"
    if any(k in low for k in ["money", "bill", "expense", "income", "pay", "budget"]):
        return "Money"
    if any(k in low for k in ["python", "ml", "bot", "code", "app", "chess", "podcast", "ai", "forex", "trade", "youtube", "instagram"]):
        return "Productivity"
    return "General"


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if ALLOWED_USER_ID == 0:
        return True
    return user.id == ALLOWED_USER_ID


async def retry_call(coro_factory, retries: int = 4, base_delay: float = 1.0):
    last_exc = None
    for attempt in range(retries):
        try:
            return await coro_factory()
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            last_exc = exc
        except (NetworkError, TimedOut) as exc:
            last_exc = exc
            if attempt < retries - 1:
                await asyncio.sleep(base_delay * (2**attempt))
    raise last_exc


async def safe_reply(update: Update, text: str, reply_markup=None):
    if not update.message:
        return None
    return await retry_call(
        lambda: update.message.reply_text(text, parse_mode="HTML", reply_markup=reply_markup)
    )


async def safe_send_message(bot, chat_id: int, text: str, reply_markup=None):
    return await retry_call(
        lambda: bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup)
    )


async def safe_send_photo(bot, chat_id: int, photo, caption: str = "", reply_markup=None):
    return await retry_call(
        lambda: bot.send_photo(chat_id=chat_id, photo=photo, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
    )


def list_tasks() -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
        tasks = [dict(r) for r in rows]
    tasks.sort(key=lambda t: (-IMPORTANCE_LEVELS.get(t["importance"], ("", 0))[1], t["id"]))
    return tasks


def push_backup_to_github(json_text: str) -> None:
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_FILE_PATH}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "ParsaFarniaBot",
    }
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            existing = json.loads(resp.read().decode("utf-8"))
            sha = existing.get("sha")
    except Exception:
        pass

    body = {
        "message": f"Auto-sync Parsa_Farnia backup ({datetime.datetime.now(TZ).strftime('%Y-%m-%d %H:%M')})",
        "content": base64.b64encode(json_text.encode("utf-8")).decode("ascii"),
    }
    if sha:
        body["sha"] = sha

    try:
        put_req = urllib.request.Request(
            api_url,
            data=json.dumps(body).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(put_req, timeout=12):
            logger.info("Auto-pushed backup JSON to GitHub (%s).", GITHUB_REPO)
    except Exception as exc:
        logger.warning("GitHub auto-sync push skipped: %s", exc)


def export_backup_json() -> str:
    os.makedirs(os.path.dirname(os.path.abspath(BACKUP_PATH)), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()]
        events = [dict(r) for r in conn.execute("SELECT * FROM calendar_events ORDER BY event_date ASC").fetchall()]
        notes = [dict(r) for r in conn.execute("SELECT * FROM notes ORDER BY id DESC").fetchall()]
        fitness = dict(conn.execute("SELECT * FROM fitness_profile WHERE id = 1").fetchone())
        state_map = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM state").fetchall()}

    payload = {
        "brand": "Parsa_Farnia",
        "exported_at": datetime.datetime.now(TZ).isoformat(),
        "tasks": tasks,
        "calendarEntries": events,
        "notes": notes,
        "fitness": fitness,
        "waterToday": int(state_map.get("water_today") or 0),
        "state": state_map,
    }
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    with open(BACKUP_PATH, "w", encoding="utf-8") as f:
        f.write(serialized)
    push_backup_to_github(serialized)
    return BACKUP_PATH


def render_circle_diagram_png(day_pct: float, week_pct: float, month_pct: float) -> io.BytesIO:
    if not HAS_MATPLOTLIB:
        raise RuntimeError("matplotlib is not installed.")
    fig, axes = plt.subplots(1, 3, figsize=(9.6, 3.4), dpi=160)
    fig.patch.set_facecolor("#0f172a")
    items = [
        ("Today 🎯", day_pct, "#38bdf8", "#1e293b"),
        ("This Week 🚀", week_pct, "#a855f7", "#1e293b"),
        ("This Month 🌟", month_pct, "#22c55e", "#1e293b"),
    ]
    for ax, (label, pct, fg, bg) in zip(axes, items):
        clamped = max(0.0, min(100.0, pct))
        ax.set_facecolor("#0f172a")
        ax.pie(
            [clamped, 100.0 - clamped],
            startangle=90,
            counterclock=False,
            colors=[fg, bg],
            wedgeprops=dict(width=0.32, edgecolor="#0f172a", linewidth=2),
        )
        ax.text(0, 0.04, f"{int(round(clamped))}%", ha="center", va="center", color="white", fontsize=15, fontweight="bold")
        ax.text(0, -0.26, label, ha="center", va="center", color="#cbd5e1", fontsize=10, fontweight="bold")
        ax.set(aspect="equal")
    plt.tight_layout(pad=1.0)
    buf = io.BytesIO()
    plt.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


def compute_completion_percentages() -> tuple[float, float, float]:
    tasks = list_tasks()
    water_ratio = min(1.0, int(get_state("water_today") or 0) / 8.0)
    if not tasks:
        pct = water_ratio * 100.0
        return pct, pct, pct

    day_ratios = [water_ratio]
    week_ratios = []
    month_ratios = []
    for t in tasks:
        target = max(1, int(t["target_count"]))
        rep = t["repeat_mode"]
        wk_goal = target * (7 if rep == "DAILY" else 3 if rep == "WEEKLY_3" else 1)
        mo_goal = wk_goal * 4
        day_ratios.append(min(1.0, t["done_today"] / target))
        week_ratios.append(min(1.0, t["done_week"] / max(1, wk_goal)))
        month_ratios.append(min(1.0, t["done_month"] / max(1, mo_goal)))

    return (
        (sum(day_ratios) / len(day_ratios)) * 100.0,
        (sum(week_ratios) / len(week_ratios)) * 100.0,
        (sum(month_ratios) / len(month_ratios)) * 100.0,
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💧 +1 Glass Water", callback_data="water:1"),
                InlineKeyboardButton("🍶 +Bottle (0.5L)", callback_data="water:2"),
            ],
            [
                InlineKeyboardButton("📋 Today's Tasks", callback_data="menu:today"),
                InlineKeyboardButton("🔵 Progress Circles", callback_data="menu:circles"),
            ],
            [
                InlineKeyboardButton("🎓 University", callback_data="sec:University"),
                InlineKeyboardButton("⚡ Productivity", callback_data="sec:Productivity"),
                InlineKeyboardButton("💪 Fitness", callback_data="sec:Fitness"),
            ],
            [
                InlineKeyboardButton("🧴 Self-Care", callback_data="sec:Self-Care"),
                InlineKeyboardButton("🥗 Groceries", callback_data="sec:Groceries"),
                InlineKeyboardButton("💰 Money", callback_data="sec:Money"),
            ],
            [
                InlineKeyboardButton("💾 Export Backup", callback_data="menu:backup"),
                InlineKeyboardButton("📡 Status", callback_data="menu:status"),
            ],
        ]
    )


def format_task_row(t: dict) -> str:
    sec_e = SECTION_EMOJI.get(t["section"], "✨")
    imp_label, _ = IMPORTANCE_LEVELS.get(t["importance"], ("🌿 Medium", 2))
    pic = "🖼" if t["photo_file_id"] else ""
    rem_t = t.get("remind_time") or "—"
    return f"#{t['id']} {sec_e} <b>{t['title']}</b> [{t['done_today']}/{t['target_count']}] • {imp_label} • ⏰{rem_t} {pic}"


def build_daily_list_text(now: datetime.datetime | None = None) -> str:
    now = now or datetime.datetime.now(TZ)
    water = int(get_state("water_today") or 0)
    focused = get_focused_task()
    if focused:
        return (
            f"🎯 <b>FOCUS MODE ACTIVE</b> — {now.strftime('%a %Y-%m-%d %H:%M')}\n\n"
            f"{format_task_row(focused)}\n\n"
            "<i>Other tasks are tucked away until you finish this step or run /release.</i>"
        )
    tasks = list_tasks()
    header = (
        f"📌 <b>TODAY'S TASKS</b> • {now.strftime('%A, %Y-%m-%d')}\n"
        f"💧 Water: <b>{water}/8 glasses</b> ({water * 0.25:.2f} L)\n"
    )
    if not tasks:
        return header + "\n✨ No tasks yet. Just send any message to create a task!"
    return header + "\n" + "\n".join(format_task_row(t) for t in tasks)


async def refresh_bottom_daily_list(bot, chat_id: int) -> None:
    if not chat_id:
        return
    old_id = get_state("last_daily_msg_id")
    if old_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=int(old_id))
        except Exception:
            pass
    sent = await safe_send_message(bot, chat_id, build_daily_list_text())
    if sent:
        set_state("last_daily_msg_id", str(sent.message_id))


def was_reminder_sent(key: str) -> bool:
    try:
        data = json.loads(get_state("sent_reminders") or "{}")
        return bool(data.get(key))
    except Exception:
        return False


def mark_reminder_sent(key: str, date_prefix: str) -> None:
    try:
        data = json.loads(get_state("sent_reminders") or "{}")
    except Exception:
        data = {}
    data = {k: v for k, v in data.items() if str(k).startswith(date_prefix)}
    data[key] = True
    set_state("sent_reminders", json.dumps(data))


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    text = (
        "🌟 <b>Parsa_Farnia Personal Growth Bot</b>\n\n"
        "💡 <i>Send any plain message to create a new task automatically!</i>\n\n"
        "<b>Quick Commands:</b>\n"
        "/menu — Visual control panel\n"
        "/water [n] — Log glasses of water (default +1)\n"
        "/bday &lt;YYYY-MM-DD&gt; &lt;Name&gt; — Save birthday with 1-day advance reminder\n"
        "/note &lt;title&gt; | &lt;text&gt; — Save a journal note\n"
        "/step &lt;id&gt; [n] — Add partial progress\n"
        "/focus &lt;id&gt; — Lock onto one task\n"
        "/release — Exit focus lock\n"
        "/delete &lt;id&gt; — Delete a task\n"
        "/circles — Day / Week / Month progress circles\n"
        "/backup — Export JSON backup for Parsa_Farnia web app\n"
        "/status — Bot diagnostics"
    )
    await safe_reply(update, text, reply_markup=main_menu_keyboard())
    await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_authorized(update):
        await safe_reply(update, "🎛 <b>Parsa_Farnia Control Menu:</b>", reply_markup=main_menu_keyboard())


async def water_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    add = 1
    if context.args:
        try:
            add = int(context.args[0])
        except ValueError:
            pass
    cur = max(0, int(get_state("water_today") or 0) + add)
    set_state("water_today", str(cur))
    export_backup_json()
    await safe_reply(update, f"💧 Hydration: <b>{cur}/8 glasses</b> ({cur * 0.25:.2f} L)")
    await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def bday_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    args = context.args or []
    if len(args) < 2:
        await safe_reply(update, "Usage: /bday &lt;YYYY-MM-DD&gt; &lt;Name &amp; Note&gt;")
        return
    date_str = args[0]
    title = " ".join(args[1:])
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO calendar_events (title, event_date, kind) VALUES (?, ?, 'Birthday')",
            (title, date_str),
        )
        conn.commit()
    export_backup_json()
    await safe_reply(update, f"🎂 Saved birthday for <b>{title}</b> on <code>{date_str}</code> (1-day advance alert active).")


async def note_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    raw = " ".join(context.args or []).strip()
    if not raw:
        await safe_reply(update, "Usage: /note &lt;Title&gt; | &lt;Body text&gt;")
        return
    if "|" in raw:
        title, body = [x.strip() for x in raw.split("|", 1)]
    else:
        title, body = "Quick Note", raw
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO notes (title, body, created_at) VALUES (?, ?, ?)",
            (title, body, datetime.datetime.now(TZ).date().isoformat()),
        )
        conn.commit()
    export_backup_json()
    await safe_reply(update, f"📓 Saved journal note: <b>{title}</b>")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    now = datetime.datetime.now(TZ)
    tasks = list_tasks()
    water = int(get_state("water_today") or 0)
    day_p, wk_p, mo_p = compute_completion_percentages()
    msg = (
        "📡 <b>BOT STATUS</b>\n"
        f"• Time ({TIMEZONE_STR}): <code>{now.strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
        f"• Total Tasks: <b>{len(tasks)}</b> | Water: <b>{water}/8</b>\n"
        f"• Progress: Day <b>{day_p:.0f}%</b> | Week <b>{wk_p:.0f}%</b> | Month <b>{mo_p:.0f}%</b>"
    )
    await safe_reply(update, msg, reply_markup=main_menu_keyboard())


async def circles_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not HAS_MATPLOTLIB:
        day_p, wk_p, mo_p = compute_completion_percentages()
        await safe_reply(update, f"🔵 Today: <b>{day_p:.1f}%</b> | Week: <b>{wk_p:.1f}%</b> | Month: <b>{mo_p:.1f}%</b>")
        return
    day_p, wk_p, mo_p = compute_completion_percentages()
    png = render_circle_diagram_png(day_p, wk_p, mo_p)
    await safe_send_photo(
        context.bot,
        update.effective_chat.id,
        png,
        caption=f"🔵 Today: <b>{day_p:.1f}%</b> | Week: <b>{wk_p:.1f}%</b> | Month: <b>{mo_p:.1f}%</b>",
    )


async def step_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    args = context.args or []
    if not args:
        await safe_reply(update, "Usage: /step &lt;task_id&gt; [amount]")
        return
    try:
        tid = int(args[0])
        amt = int(args[1]) if len(args) > 1 else 1
    except ValueError:
        await safe_reply(update, "Task ID and amount must be integers.")
        return
    updated = step_task_progress(tid, max(1, amt))
    if not updated:
        await safe_reply(update, f"Task #{tid} not found.")
        return
    await safe_reply(update, f"✅ Logged +{amt} on <b>#{tid} {updated['title']}</b> ({updated['done_today']}/{updated['target_count']}).")
    await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def focus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not context.args:
        return
    try:
        tid = int(context.args[0])
    except ValueError:
        return
    set_state("focused_task_id", str(tid))
    await safe_reply(update, f"🎯 Focused on task #{tid}.")
    await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def release_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    set_state("focused_task_id", None)
    await safe_reply(update, "🔓 Focus released.")
    await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not context.args:
        return
    try:
        tid = int(context.args[0])
    except ValueError:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
        conn.commit()
    if get_state("focused_task_id") == str(tid):
        set_state("focused_task_id", None)
    export_backup_json()
    await safe_reply(update, f"🗑 Deleted task #{tid}.")
    await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    path = export_backup_json()
    with open(path, "rb") as f:
        await retry_call(
            lambda: context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=f,
                filename=os.path.basename(path),
                caption="💾 Full Parsa_Farnia JSON Backup exported.",
            )
        )


def render_section_view(sec: str) -> str:
    tasks = [t for t in list_tasks() if t["section"] == sec]
    emoji = SECTION_EMOJI.get(sec, "✨")
    lines = [f"{emoji} <b>SECTION: {sec.upper()}</b> ({len(tasks)} tasks)"]
    if not tasks:
        lines.append("No tasks in this section yet.")
    else:
        for t in tasks:
            lines.append(format_task_row(t))
    return "\n".join(lines)


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if not text:
        return

    draft = context.user_data.get("draft_task")
    if draft:
        stage = draft.get("stage")
        if stage == "awaiting_target_count":
            try:
                draft["target_count"] = max(1, int(text))
            except ValueError:
                await safe_reply(update, "Send a number like <code>1</code> or <code>8</code>.")
                return
            draft["stage"] = "awaiting_remind_time"
            await safe_reply(update, "⏰ Reminder time? (e.g. <code>09:30</code> or <code>none</code>)")
            return
        if stage == "awaiting_remind_time":
            draft["remind_time"] = None if text.lower() == "none" else text
            draft["stage"] = "awaiting_photo_choice"
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🖼 Add Photo", callback_data="draft_pic:yes"),
                        InlineKeyboardButton("⏭ Skip Photo", callback_data="draft_pic:no"),
                    ]
                ]
            )
            await safe_reply(update, "📸 Attach a picture to this task?", reply_markup=kb)
            return

    section = detect_section(text)
    context.user_data["draft_task"] = {
        "title": text,
        "section": section,
        "importance": "MEDIUM",
        "repeat_mode": "DAILY",
        "target_count": 1,
        "remind_time": "09:00",
        "photo_file_id": None,
        "stage": "awaiting_importance",
    }
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔥 Exam / Critical", callback_data="imp:CRITICAL")],
            [InlineKeyboardButton("⚡ High Importance", callback_data="imp:HIGH")],
            [InlineKeyboardButton("🌿 Medium", callback_data="imp:MEDIUM")],
            [InlineKeyboardButton("🌊 Chill / Low", callback_data="imp:LOW")],
        ]
    )
    await safe_reply(
        update,
        f"🆕 New task: <b>{text}</b> ({SECTION_EMOJI[section]} {section})\n1️⃣ Choose importance:",
        reply_markup=kb,
    )


def finalize_draft_task(draft: dict) -> dict:
    now_iso = datetime.datetime.now(TZ).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (
                title, section, importance, repeat_mode, target_count,
                remind_time, photo_file_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft["title"],
                draft["section"],
                draft["importance"],
                draft["repeat_mode"],
                draft["target_count"],
                draft.get("remind_time"),
                draft.get("photo_file_id"),
                now_iso,
            ),
        )
        tid = cur.lastrowid
        conn.commit()
    export_backup_json()
    return {**draft, "id": tid}


async def handle_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message or not update.message.photo:
        return
    file_id = update.message.photo[-1].file_id
    draft = context.user_data.get("draft_task")
    if draft and draft.get("stage") == "awaiting_photo_upload":
        draft["photo_file_id"] = file_id
        context.user_data.pop("draft_task", None)
        created = finalize_draft_task(draft)
        await safe_reply(update, f"✅ Saved <b>#{created['id']} {created['title']}</b> with photo!")
        await refresh_bottom_daily_list(context.bot, update.effective_chat.id)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    query = update.callback_query
    await retry_call(lambda: query.answer())
    data = query.data or ""
    chat_id = query.message.chat.id

    if data.startswith("water:"):
        add = int(data.split(":", 1)[1])
        cur = max(0, int(get_state("water_today") or 0) + add)
        set_state("water_today", str(cur))
        export_backup_json()
        await safe_send_message(context.bot, chat_id, f"💧 Hydration: <b>{cur}/8 glasses</b> ({cur * 0.25:.2f} L)")
        await refresh_bottom_daily_list(context.bot, chat_id)
    elif data == "menu:today":
        await refresh_bottom_daily_list(context.bot, chat_id)
    elif data == "menu:circles":
        day_p, wk_p, mo_p = compute_completion_percentages()
        if HAS_MATPLOTLIB:
            png = render_circle_diagram_png(day_p, wk_p, mo_p)
            await safe_send_photo(context.bot, chat_id, png, caption=f"🔵 Day: <b>{day_p:.1f}%</b> | Week: <b>{wk_p:.1f}%</b> | Month: <b>{mo_p:.1f}%</b>")
        else:
            await safe_send_message(context.bot, chat_id, f"🔵 Day: <b>{day_p:.1f}%</b> | Week: <b>{wk_p:.1f}%</b> | Month: <b>{mo_p:.1f}%</b>")
    elif data == "menu:backup":
        path = export_backup_json()
        with open(path, "rb") as f:
            await retry_call(lambda: context.bot.send_document(chat_id=chat_id, document=f, filename=os.path.basename(path)))
    elif data == "menu:status":
        await safe_send_message(context.bot, chat_id, f"📡 Active • {len(list_tasks())} tasks • Water {get_state('water_today') or 0}/8")
    elif data.startswith("sec:"):
        sec = data.split(":", 1)[1]
        await safe_send_message(context.bot, chat_id, render_section_view(sec), reply_markup=main_menu_keyboard())
    elif data.startswith("imp:"):
        imp_key = data.split(":", 1)[1]
        draft = context.user_data.get("draft_task")
        if draft:
            draft["importance"] = imp_key
            draft["stage"] = "awaiting_repeat"
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("☀️ Every Day", callback_data="rep:DAILY")],
                    [InlineKeyboardButton("🔁 3x / Week", callback_data="rep:WEEKLY_3")],
                    [InlineKeyboardButton("📅 1x / Week", callback_data="rep:WEEKLY_1")],
                    [InlineKeyboardButton("🎯 Partial Steps", callback_data="rep:ONCE")],
                ]
            )
            await retry_call(lambda: query.edit_message_text("2️⃣ Choose repeat cadence:", reply_markup=kb))
    elif data.startswith("rep:"):
        rep_key = data.split(":", 1)[1]
        draft = context.user_data.get("draft_task")
        if draft:
            draft["repeat_mode"] = rep_key
            if rep_key == "ONCE":
                draft["stage"] = "awaiting_target_count"
                await retry_call(lambda: query.edit_message_text("🔢 How many partial steps per day? (e.g. <code>8</code>)"))
            else:
                draft["stage"] = "awaiting_remind_time"
                await retry_call(lambda: query.edit_message_text("3️⃣ Reminder time? (e.g. <code>09:00</code> or <code>none</code>)"))
    elif data.startswith("draft_pic:"):
        choice = data.split(":", 1)[1]
        draft = context.user_data.get("draft_task")
        if draft:
            if choice == "yes":
                draft["stage"] = "awaiting_photo_upload"
                await retry_call(lambda: query.edit_message_text("📸 Send the photo now!"))
            else:
                context.user_data.pop("draft_task", None)
                created = finalize_draft_task(draft)
                await retry_call(lambda: query.edit_message_text(f"✅ Added <b>#{created['id']} {created['title']}</b>!"))
                await refresh_bottom_daily_list(context.bot, chat_id)
    elif data.startswith("step:"):
        tid = int(data.split(":", 1)[1])
        updated = step_task_progress(tid, 1)
        if updated:
            await safe_send_message(context.bot, chat_id, f"✅ +1 on <b>#{tid} {updated['title']}</b>")
            await refresh_bottom_daily_list(context.bot, chat_id)


async def job_morning_6am(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0:
        return
    now = datetime.datetime.now(TZ)
    today_str = now.date().isoformat()
    tomorrow_md = (now.date() + datetime.timedelta(days=1)).strftime("%m-%d")
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT id, title, event_date, note FROM calendar_events").fetchall()
    for ev_id, title, ev_date, note in rows:
        if ev_date.endswith(tomorrow_md):
            key = f"{today_str}:bday:{ev_id}"
            if was_reminder_sent(key):
                continue
            await safe_send_message(
                context.bot,
                ALLOWED_USER_ID,
                f"🎂 <b>1-DAY BIRTHDAY / DATE ALERT:</b> Tomorrow is <b>{title}</b> ({ev_date})! {note}",
            )
            mark_reminder_sent(key, today_str)
    await refresh_bottom_daily_list(context.bot, ALLOWED_USER_ID)


async def job_timed_reminders(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0 or get_focused_task():
        return
    now = datetime.datetime.now(TZ)
    today_str = now.date().isoformat()
    hhmm = now.strftime("%H:%M")
    for t in list_tasks():
        if t.get("remind_time") == hhmm and t["done_today"] < t["target_count"]:
            key = f"{today_str}:task:{t['id']}:{hhmm}"
            if was_reminder_sent(key):
                continue
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"➕ Step #{t['id']}", callback_data=f"step:{t['id']}")]])
            caption = f"⏰ <b>Reminder:</b> #{t['id']} {t['title']} ({t['done_today']}/{t['target_count']})"
            if t.get("photo_file_id"):
                await safe_send_photo(context.bot, ALLOWED_USER_ID, t["photo_file_id"], caption=caption, reply_markup=kb)
            else:
                await safe_send_message(context.bot, ALLOWED_USER_ID, caption, reply_markup=kb)
            mark_reminder_sent(key, today_str)


async def job_daily_reset(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0:
        return
    now = datetime.datetime.now(TZ)
    last_day = calendar.monthrange(now.year, now.month)[1]
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE tasks SET done_today = 0")
        if now.weekday() == 6:
            conn.execute("UPDATE tasks SET done_week = 0")
        if now.day == last_day:
            conn.execute("UPDATE tasks SET done_month = 0")
        conn.commit()
    set_state("water_today", "0")
    export_backup_json()


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required.")
    init_db()
    export_backup_json()

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.warning("Exception while handling update: %s", context.error)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("water", water_cmd))
    app.add_handler(CommandHandler("bday", bday_cmd))
    app.add_handler(CommandHandler("note", note_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("circles", circles_cmd))
    app.add_handler(CommandHandler("step", step_cmd))
    app.add_handler(CommandHandler("focus", focus_cmd))
    app.add_handler(CommandHandler("release", release_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    app.add_error_handler(error_handler)

    jq = app.job_queue
    jq.run_daily(job_morning_6am, time=datetime.time(hour=6, minute=0, tzinfo=TZ))
    jq.run_daily(job_daily_reset, time=datetime.time(hour=23, minute=55, tzinfo=TZ))
    jq.run_repeating(job_timed_reminders, interval=60, first=30)

    logger.info("Parsa_Farnia bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
