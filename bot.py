import calendar
import datetime
import logging
import os
import sqlite3
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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

TZ = ZoneInfo(TIMEZONE_STR)

PRIORITIES = {
    "P1_HIGH": ("High Important", 4),
    "P2_IMP": ("Important", 3),
    "P3_MED": ("Medium", 2),
    "P4_LOW": ("Not Important", 1),
}


def init_db() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'P2_IMP',
                weekly_goal INTEGER NOT NULL DEFAULT 1,
                completed_this_week INTEGER NOT NULL DEFAULT 0,
                completed_total INTEGER NOT NULL DEFAULT 0,
                photo_file_id TEXT,
                created_at TEXT NOT NULL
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
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('focused_task_id', NULL)")
        conn.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('nudge_level', '1')")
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
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(fid),)).fetchone()
        if not row:
            set_state("focused_task_id", None)
            return None
        return dict(row)


def list_tasks() -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
        tasks = [dict(r) for r in rows]
    tasks.sort(key=lambda t: (-PRIORITIES.get(t["priority"], ("", 0))[1], t["id"]))
    return tasks


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if ALLOWED_USER_ID == 0:
        return True
    return user.id == ALLOWED_USER_ID


def current_week_bounds(now: datetime.datetime | None = None) -> tuple[datetime.date, datetime.date]:
    now = now or datetime.datetime.now(TZ)
    monday = now.date() - datetime.timedelta(days=now.weekday())
    sunday = monday + datetime.timedelta(days=6)
    return monday, sunday


def days_remaining_in_week(now: datetime.datetime | None = None) -> int:
    now = now or datetime.datetime.now(TZ)
    return 7 - now.weekday()  # Monday=1 left at start? Wait: Monday has 7 days incl today, Sunday has 1.


def format_task_line(t: dict) -> str:
    label, _ = PRIORITIES.get(t["priority"], ("Medium", 2))
    done_w = t["completed_this_week"]
    goal_w = t["weekly_goal"]
    photo_badge = " [Photo]" if t["photo_file_id"] else ""
    return f"#{t['id']} [{label}] {t['title']} — {done_w}/{goal_w}/wk{photo_badge}"


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    msg = (
        "Focus & Quota Bot Ready.\n\n"
        "Commands:\n"
        "/add <P1|P2|P3|P4> <weekly_goal> <title> — Add task (e.g. /add P1 5 Uni Exam Prep)\n"
        "/list — Show all tasks\n"
        "/focus <id> — Lock onto one task and hide others\n"
        "/done <id> — Mark task progress (+1 this week); send a photo right after to attach proof\n"
        "/photo <id> — Attach or update a photo for a task (send photo next)\n"
        "/viewphoto <id> — View saved photo for a task\n"
        "/delete <id> — Delete a task\n"
        "/nudge <1-5> — Set reminder intensity (1=gentle, 5=relentless)\n"
        "/today — Morning-style daily snapshot\n"
        "/week — Weekly + today overview\n"
        "/report — End-of-period summary report"
    )
    await update.message.reply_text(msg)


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    args = context.args or []
    if len(args) < 3:
        await update.message.reply_text(
            "Usage: /add <P1|P2|P3|P4> <weekly_goal> <title>\n"
            "P1=High Important, P2=Important, P3=Medium, P4=Not Important\n"
            "Example: /add P4 3 Watch a movie"
        )
        return

    prio_map = {
        "P1": "P1_HIGH",
        "HIGH": "P1_HIGH",
        "P2": "P2_IMP",
        "IMPORTANT": "P2_IMP",
        "P3": "P3_MED",
        "MEDIUM": "P3_MED",
        "P4": "P4_LOW",
        "LOW": "P4_LOW",
    }
    prio_key = prio_map.get(args[0].upper())
    if not prio_key:
        await update.message.reply_text("Invalid priority. Use P1, P2, P3, or P4.")
        return

    try:
        goal = max(1, int(args[1]))
    except ValueError:
        await update.message.reply_text("Weekly goal must be a positive integer (e.g., 3).")
        return

    title = " ".join(args[2:]).strip()
    now_iso = datetime.datetime.now(TZ).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, priority, weekly_goal, created_at) VALUES (?, ?, ?, ?)",
            (title, prio_key, goal, now_iso),
        )
        task_id = cur.lastrowid
        conn.commit()

    await update.message.reply_text(f"Added #{task_id}: {title} ({PRIORITIES[prio_key][0]}, goal {goal}/wk).")


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    focused = get_focused_task()
    if focused:
        await update.message.reply_text(
            f"FOCUS LOCK ACTIVE: {format_task_line(focused)}\n"
            "Other tasks are hidden until you run /done on this task or /release."
        )
        return

    tasks = list_tasks()
    if not tasks:
        await update.message.reply_text("No tasks yet. Use /add to create one.")
        return
    lines = [format_task_line(t) for t in tasks]
    await update.message.reply_text("All Tasks:\n" + "\n".join(lines))


async def focus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /focus <task_id>")
        return
    try:
        tid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Task ID must be a number.")
        return

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    if not row:
        await update.message.reply_text(f"Task #{tid} not found.")
        return

    set_state("focused_task_id", str(tid))
    t = dict(row)
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Complete (+1)", callback_data=f"done:{tid}"),
                InlineKeyboardButton("Release Focus", callback_data="release"),
            ]
        ]
    )
    await update.message.reply_text(
        f"Focused on #{tid}: {t['title']}\nAll other tasks are out of view.",
        reply_markup=kb,
    )


async def release_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    set_state("focused_task_id", None)
    await update.message.reply_text("Focus lock released. All tasks visible again.")


def complete_task_in_db(tid: int) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if not row:
            return None
        conn.execute(
            """
            UPDATE tasks
            SET completed_this_week = completed_this_week + 1,
                completed_total = completed_total + 1
            WHERE id = ?
            """,
            (tid,),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    if get_state("focused_task_id") == str(tid):
        set_state("focused_task_id", None)
    return dict(updated)


async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    tid = None
    if context.args:
        try:
            tid = int(context.args[0])
        except ValueError:
            await update.message.reply_text("Task ID must be a number.")
            return
    else:
        focused = get_focused_task()
        if focused:
            tid = focused["id"]

    if tid is None:
        await update.message.reply_text("Usage: /done <task_id> (or use while in /focus).")
        return

    updated = complete_task_in_db(tid)
    if not updated:
        await update.message.reply_text(f"Task #{tid} not found.")
        return

    context.user_data["pending_photo_task_id"] = tid
    await update.message.reply_text(
        f"Logged #{tid} ({updated['title']}): {updated['completed_this_week']}/{updated['weekly_goal']} this week.\n"
        "Send a photo now to save visual proof for this task (or ignore if not needed)."
    )


async def photo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /photo <task_id>")
        return
    try:
        tid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Task ID must be a number.")
        return
    context.user_data["pending_photo_task_id"] = tid
    await update.message.reply_text(f"Send the photo you want to attach to task #{tid}.")


async def viewphoto_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /viewphoto <task_id>")
        return
    try:
        tid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Task ID must be a number.")
        return
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT title, photo_file_id FROM tasks WHERE id = ?", (tid,)).fetchone()
    if not row or not row[1]:
        await update.message.reply_text(f"No photo saved for task #{tid}.")
        return
    await update.message.reply_photo(photo=row[1], caption=f"#{tid}: {row[0]}")


async def handle_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    tid = context.user_data.pop("pending_photo_task_id", None)
    if not tid:
        focused = get_focused_task()
        tid = focused["id"] if focused else None
    if not tid:
        await update.message.reply_text("Photo received. Use /photo <id> first or right after /done <id>.")
        return

    file_id = update.message.photo[-1].file_id
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("UPDATE tasks SET photo_file_id = ? WHERE id = ?", (file_id, tid))
        conn.commit()
    if cur.rowcount == 0:
        await update.message.reply_text(f"Task #{tid} not found.")
        return
    await update.message.reply_text(f"Saved photo for task #{tid}.")


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /delete <task_id>")
        return
    try:
        tid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Task ID must be a number.")
        return

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT title FROM tasks WHERE id = ?", (tid,)).fetchone()
        if not row:
            await update.message.reply_text(f"Task #{tid} not found.")
            return
        conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
        conn.commit()

    if get_state("focused_task_id") == str(tid):
        set_state("focused_task_id", None)

    await update.message.reply_text(f"Deleted task #{tid}: {row[0]}.")


async def nudge_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not context.args:
        cur = get_state("nudge_level") or "1"
        await update.message.reply_text(f"Current reminder intensity: {cur}/5. Use /nudge <1-5>.")
        return
    try:
        lvl = max(1, min(5, int(context.args[0])))
    except ValueError:
        await update.message.reply_text("Intensity must be a number from 1 to 5.")
        return
    set_state("nudge_level", str(lvl))
    await update.message.reply_text(f"Reminder intensity set to {lvl}/5.")


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    if data.startswith("done:"):
        tid = int(data.split(":", 1)[1])
        updated = complete_task_in_db(tid)
        if updated:
            context.user_data["pending_photo_task_id"] = tid
            await query.edit_message_text(
                f"Completed #{tid} ({updated['title']}) — {updated['completed_this_week']}/{updated['weekly_goal']} this week.\n"
                "Send a photo to attach proof."
            )
    elif data == "release":
        set_state("focused_task_id", None)
        await query.edit_message_text("Focus lock released.")


def build_daily_briefing(now: datetime.datetime | None = None) -> str:
    now = now or datetime.datetime.now(TZ)
    tasks = list_tasks()
    header = f"Daily Picture — {now.strftime('%A, %Y-%m-%d')} (06:00)"
    if not tasks:
        return f"{header}\nNo tasks scheduled."
    lines = [header, ""]
    for t in tasks:
        rem = max(0, t["weekly_goal"] - t["completed_this_week"])
        lines.append(f"{format_task_line(t)} | Remaining this wk: {rem}")
    return "\n".join(lines)


def build_weekly_overview(now: datetime.datetime | None = None) -> str:
    now = now or datetime.datetime.now(TZ)
    monday, sunday = current_week_bounds(now)
    tasks = list_tasks()
    lines = [
        f"Week Overview ({monday} to {sunday})",
        f"Today: {now.strftime('%A, %Y-%m-%d')}",
        "",
    ]
    if not tasks:
        lines.append("No tasks configured.")
    else:
        for t in tasks:
            lines.append(format_task_line(t))
    return "\n".join(lines)


def build_period_report(period_label: str) -> str:
    tasks = list_tasks()
    lines = [f"{period_label} Report", ""]
    if not tasks:
        lines.append("No tasks recorded.")
        return "\n".join(lines)
    for t in tasks:
        pct = int(min(100, (t["completed_this_week"] / max(1, t["weekly_goal"])) * 100))
        lines.append(
            f"#{t['id']} {t['title']} [{PRIORITIES[t['priority']][0]}]: "
            f"{t['completed_this_week']}/{t['weekly_goal']} wk ({pct}%) | All-time done: {t['completed_total']}"
        )
    return "\n".join(lines)


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    await update.message.reply_text(build_daily_briefing())


async def week_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    await update.message.reply_text(build_weekly_overview())


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    await update.message.reply_text(build_period_report("Manual"))


async def job_morning_6am(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0:
        return
    now = datetime.datetime.now(TZ)
    # First day of week (Monday = 0) sends weekly overview + today's picture
    if now.weekday() == 0:
        await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=build_weekly_overview(now))
    await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=build_daily_briefing(now))


async def job_end_of_week_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0:
        return
    now = datetime.datetime.now(TZ)
    await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=build_period_report("Weekly"))
    # Reset weekly counters for the new week
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE tasks SET completed_this_week = 0")
        conn.commit()
    set_state("nudge_level", "1")


async def job_end_of_month_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0:
        return
    await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=build_period_report("Monthly"))


async def job_escalating_nudge(context: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED_USER_ID == 0:
        return
    # Do not interrupt when actively locked onto a task
    if get_focused_task():
        return

    now = datetime.datetime.now(TZ)
    # weekday(): Mon=0 ... Sun=6. First 2-3 days (Mon-Wed) let low-priority/leisure quotas flow;
    # remaining days (Thu-Sun) push harder on behind-quota tasks, especially P1/P2.
    is_late_week = now.weekday() >= 3
    manual_level = int(get_state("nudge_level") or "1")
    effective_level = min(5, manual_level + (2 if is_late_week else 0))

    behind = []
    for t in list_tasks():
        if t["completed_this_week"] < t["weekly_goal"]:
            prio_score = PRIORITIES.get(t["priority"], ("Medium", 2))[1]
            # Earlier in week, prioritize P1/P2; later in week, push all behind-goal tasks
            if is_late_week or prio_score >= 3:
                behind.append(t)

    if not behind:
        return

    behind.sort(key=lambda t: (-PRIORITIES.get(t["priority"], ("", 0))[1], t["id"]))
    top = behind[0]
    rem = top["weekly_goal"] - top["completed_this_week"]

    prefixes = {
        1: "Gentle check-in:",
        2: "Reminder:",
        3: "Priority nudge — don't slip before exams:",
        4: "Strong push — quota still behind:",
        5: "URGENT FOCUS NUDGE — stop drifting and hit this now:",
    }
    prefix = prefixes.get(effective_level, "Reminder:")
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"Focus #{top['id']}", callback_data=f"done:{top['id']}")]]
    )
    # Note: button callback triggers done only if wired; use /focus <id> or add focus callback if desired
    await context.bot.send_message(
        chat_id=ALLOWED_USER_ID,
        text=f"{prefix}\n#{top['id']} [{PRIORITIES[top['priority']][0]}] {top['title']} — {rem} left this week.",
    )


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required.")

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.warning("Exception while handling update: %s", context.error)

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("focus", focus_cmd))
    app.add_handler(CommandHandler("release", release_cmd))
    app.add_handler(CommandHandler("done", done_cmd))
    app.add_handler(CommandHandler("photo", photo_cmd))
    app.add_handler(CommandHandler("viewphoto", viewphoto_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("nudge", nudge_cmd))
    app.add_handler(CommandHandler("today", today_cmd))
    app.add_handler(CommandHandler("week", week_cmd))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo_message))
    app.add_error_handler(error_handler)

    jq = app.job_queue
    # Daily 06:00 briefing (also sends weekly overview on Mondays)
    jq.run_daily(job_morning_6am, time=datetime.time(hour=6, minute=0, tzinfo=TZ))

    # End of week report on Sunday at 21:00 (0 = Sunday in JobQueue)
    jq.run_daily(job_end_of_week_report, time=datetime.time(hour=21, minute=0, tzinfo=TZ), days=(0,))

    # End-of-month check daily at 21:30; fires only on the last calendar day of the month
    async def maybe_month_end(context: ContextTypes.DEFAULT_TYPE) -> None:
        now = datetime.datetime.now(TZ)
        last_day = calendar.monthrange(now.year, now.month)[1]
        if now.day == last_day:
            await job_end_of_month_report(context)

    jq.run_daily(maybe_month_end, time=datetime.time(hour=21, minute=30, tzinfo=TZ))

    # Escalating nudges every 3 hours
    jq.run_repeating(job_escalating_nudge, interval=10800, first=60)

    logger.info("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
