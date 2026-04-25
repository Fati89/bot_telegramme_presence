import logging
import datetime
import contextlib
import os
import math
import io
import csv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
from telegram.error import BadRequest
import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv

# Charger les variables d'environnement depuis .env (local) ou variables Render (prod)
load_dotenv()

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ================= CONFIGURATION =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
TARGET_GROUP_ID = int(os.getenv("TARGET_GROUP_ID"))
DATABASE_URL = os.getenv("DATABASE_URL")
ITEMS_PER_PAGE = 5
# =================================================

if not BOT_TOKEN or not TARGET_GROUP_ID or not DATABASE_URL:
    logger.error("❌ Variables d'environnement manquantes : BOT_TOKEN, TARGET_GROUP_ID, DATABASE_URL")
    exit(1)

@contextlib.contextmanager
def get_db():
    """Context manager pour PostgreSQL"""
    conn = psycopg2.connect(DATABASE_URL)
    conn.cursor_factory = RealDictCursor
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    """Crée les tables PostgreSQL si elles n'existent pas"""
    logger.info("🔍 Vérification de la base PostgreSQL...")
    with get_db() as conn:
        with conn.cursor() as cur:
            # Table meetings
            cur.execute("""
                CREATE TABLE IF NOT EXISTS meetings (
                    meeting_id TEXT PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    status TEXT DEFAULT 'open',
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            # Table attendance
            cur.execute("""
                CREATE TABLE IF NOT EXISTS attendance (
                    meeting_id TEXT NOT NULL,
                    user_id BIGINT NOT NULL,
                    user_name TEXT NOT NULL,
                    joined_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (meeting_id, user_id),
                    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE
                )
            """)
            # Index pour performance
            cur.execute("CREATE INDEX IF NOT EXISTS idx_attendance_user ON attendance(user_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_meetings_chat ON meetings(chat_id, status)")
        logger.info("✅ Tables PostgreSQL prêtes.")

def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def parse_args(args: list) -> tuple:
    joined = " ".join(args).strip()
    if "|" in joined:
        t, d = joined.split("|", 1)
        return t.strip(), d.strip()
    return joined, ""

def format_time(dt) -> str:
    """Formatte un datetime PostgreSQL en HH:MM"""
    if isinstance(dt, str):
        return dt[11:16]
    return dt.strftime("%H:%M")

def build_message_text(meeting_id: str, closed: bool = False) -> str:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT title, description FROM meetings WHERE meeting_id=%s", (meeting_id,))
            meeting = cur.fetchone()
            if not meeting:
                return "⚠️ الاجتماع غير موجود."
            
            title = escape_html(meeting["title"])
            desc = escape_html(meeting["description"])
            
            cur.execute("SELECT user_name, joined_at FROM attendance WHERE meeting_id=%s ORDER BY joined_at ASC", (meeting_id,))
            attendees = cur.fetchall()

    text = f"<b>{title}</b>\n{'─' * 28}\n"
    if desc:
        text += f"{desc}\n\n"
    if closed:
        text += "🔒 <b>تم إغلاق الاجتماع</b>\n\n"
    text += "👥 <b>الحاضرون</b>:\n"
    if attendees:
        text += "\n".join(f"• {escape_html(r['user_name'])} ({format_time(r['joined_at'])})" for r in attendees)
    else:
        text += "📭 لم يؤكد أحد حضوره بعد."
    return text

def get_keyboard(meeting_id: str, closed: bool = False):
    if closed:
        return None
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ حاضر", callback_data=f"add:{meeting_id}"),
            InlineKeyboardButton("❌ إلغاء", callback_data=f"del:{meeting_id}")
        ]
    ])

# ================= COMMANDES =================

async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    menu_text = (
        "🤖 <b>بوت الحضور - القائمة</b>\n\n"
        "📌 <b>إنشاء وإدارة</b>\n"
        "• `/reunion عنوان | وصف` — بدء اجتماع جديد\n"
        "• `/close [ID]` — إغلاق اجتماع\n"
        "• `/open [ID]` — إعادة فتح اجتماع مغلق\n"
        "• `/delete <code>ID</code>` — حذف اجتماع نهائيًا\n\n"
        "📋 <b>عرض</b>\n"
        "• `/liste [open|closed|all] [page]` — عرض قائمة الاجتماعات\n"
        "• `/export <code>ID</code>` — تصدير قائمة الحضور كملف CSV\n\n"
        "ℹ️ <b>مساعدة</b>\n"
        "• `/menu` — عرض هذه القائمة\n"
        "• `/start` — رسالة الترحيب\n\n"
        "💡 ملاحظة: اضغط على <code>المعرف</code> في `/liste` لنسخه بسهولة."
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 عرض الاجتماعات", callback_data="menu_liste")],
        [InlineKeyboardButton("❔ مساعدة", callback_data="menu_help")]
    ])
    await update.message.reply_text(menu_text, reply_markup=keyboard, parse_mode="HTML")

async def liste_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        status_filter = "all"
        page = 1
        args = context.args or []
        
        if args:
            if args[0].lower() in ("open", "closed", "all"):
                status_filter = args[0].lower()
                args = args[1:]
            if args and args[0].isdigit():
                page = max(1, int(args[0]))
        
        with get_db() as conn:
            with conn.cursor() as cur:
                if status_filter == "all":
                    query = """
                        SELECT m.*, COUNT(a.user_id) as attendee_count 
                        FROM meetings m 
                        LEFT JOIN attendance a ON m.meeting_id = a.meeting_id 
                        WHERE m.chat_id=%s 
                        GROUP BY m.meeting_id 
                        ORDER BY m.created_at DESC
                    """
                    params = (TARGET_GROUP_ID,)
                else:
                    query = """
                        SELECT m.*, COUNT(a.user_id) as attendee_count 
                        FROM meetings m 
                        LEFT JOIN attendance a ON m.meeting_id = a.meeting_id 
                        WHERE m.chat_id=%s AND m.status=%s 
                        GROUP BY m.meeting_id 
                        ORDER BY m.created_at DESC
                    """
                    params = (TARGET_GROUP_ID, status_filter)
                
                cur.execute(query, params)
                all_meetings = cur.fetchall()
        
        if not all_meetings:
            status_txt = {"open": "مفتوحة", "closed": "مغلقة", "all": ""}.get(status_filter, "")
            await update.message.reply_text(f"📭 لا توجد اجتماعات {status_txt}.")
            return
        
        total = len(all_meetings)
        total_pages = math.ceil(total / ITEMS_PER_PAGE)
        page = min(page, total_pages)
        start = (page - 1) * ITEMS_PER_PAGE
        meetings = all_meetings[start:start + ITEMS_PER_PAGE]
        
        status_emoji = {"open": "🟢", "closed": "🔴"}
        text = f"📋 <b>الاجتماعات</b> ({status_filter}) — صفحة {page}/{total_pages}\n{'─' * 30}\n\n"
        
        for m in meetings:
            count = m["attendee_count"]
            text += (
                f"{status_emoji[m['status']]} <b>{escape_html(m['title'])}</b>\n"
                f"   المعرف: <code>{m['meeting_id']}</code>\n"
                f"   🕐 {m['created_at'].strftime('%Y-%m-%d %H:%M')} | 👥 {count} حاضر(ين)\n\n"
            )
        
        nav_buttons = []
        if page > 1:
            nav_buttons.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"liste_page:{status_filter}:{page-1}"))
        if page < total_pages:
            nav_buttons.append(InlineKeyboardButton("التالي ➡️", callback_data=f"liste_page:{status_filter}:{page+1}"))
        
        keyboard = InlineKeyboardMarkup([nav_buttons]) if nav_buttons else None
        await update.message.reply_text(text, reply_markup=keyboard, parse_mode="HTML")
        
    except Exception as e:
        logger.exception(f"❌ Erreur dans /liste : {e}")
        await update.message.reply_text("⚠️ حدث خطأ أثناء عرض القائمة.")

async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("❌ الاستخدام: `/export <meeting_id>`\nاستخدم `/liste` لنسخ المعرف.")
        return
    
    meeting_id = context.args[0]
    
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT title, status FROM meetings WHERE meeting_id=%s AND chat_id=%s", (meeting_id, TARGET_GROUP_ID))
            meeting = cur.fetchone()
            if not meeting:
                await update.message.reply_text("❌ الاجتماع غير موجود في هذه المجموعة.")
                return
            
            cur.execute("SELECT user_name, joined_at FROM attendance WHERE meeting_id=%s ORDER BY joined_at ASC", (meeting_id,))
            attendees = cur.fetchall()
    
    if not attendees:
        await update.message.reply_text("📭 لا توجد حضور لتصديره لهذا الاجتماع.")
        return
    
    buffer = io.StringIO()
    buffer.write('\ufeff')
    writer = csv.writer(buffer, delimiter=';')
    writer.writerow(["الاسم", "وقت الحضور", "عنوان الاجتماع"])
    for r in attendees:
        writer.writerow([r['user_name'], format_time(r['joined_at']), meeting['title']])
    
    buffer.seek(0)
    
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=io.BytesIO(buffer.getvalue().encode('utf-8-sig')),
        filename=f"presence_{meeting_id}.csv",
        caption=f"📊 تصدير <b>{escape_html(meeting['title'])}</b>\n👥 {len(attendees)} حاضر(ين)",
        parse_mode="HTML"
    )

async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("❌ الاستخدام: `/delete <meeting_id>`\nاستخدم `/liste` لنسخ المعرف.")
        return
    
    meeting_id = context.args[0]
    
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM meetings WHERE meeting_id=%s AND chat_id=%s", (meeting_id, TARGET_GROUP_ID))
            meeting = cur.fetchone()
            if not meeting:
                await update.message.reply_text("❌ الاجتماع غير موجود في هذه المجموعة.")
                return
            cur.execute("SELECT COUNT(*) FROM attendance WHERE meeting_id=%s", (meeting_id,))
            count = cur.fetchone()[0]
        
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ نعم، احذف", callback_data=f"confirm_del:{meeting_id}"),
            InlineKeyboardButton("❌ إلغاء", callback_data="cancel_del")
        ]
    ])
    await update.message.reply_text(
        f"⚠️ <b>تأكيد الحذف</b>\nهل تريد حقًا حذف:\n"
        f"• العنوان: <code>{escape_html(meeting['title'])}</code>\n"
        f"• المعرف: <code>{meeting_id}</code>\n"
        f"• عدد الحاضرين: {count}\n\n"
        f"هذا الإجراء لا يمكن التراجع عنه.",
        reply_markup=keyboard,
        parse_mode="HTML"
    )

async def confirm_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    action = query.data
    if action == "cancel_del":
        await query.edit_message_text("✅ تم إلغاء الحذف.")
        return
    
    if not action.startswith("confirm_del:"):
        return
    
    meeting_id = action.split(":", 1)[1]
    
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM meetings WHERE meeting_id=%s", (meeting_id,))
    
    await query.edit_message_text(f"🗑️ تم حذف الاجتماع <code>{meeting_id}</code> نهائيًا.", parse_mode="HTML")

async def reunion_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        if not context.args:
            await update.message.reply_text("❌ الاستخدام: `/reunion عنوان | وصف`", parse_mode="Markdown")
            return
        title, desc = parse_args(context.args)
        if not title:
            await update.message.reply_text("❌ لا يمكن أن يكون العنوان فارغًا.")
            return

        meeting_id = f"{datetime.datetime.now().strftime('%H%M%S')}_{update.effective_user.id % 10000}"
        
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO meetings (meeting_id, chat_id, title, description, status) VALUES (%s, %s, %s, %s, 'open')",
                    (meeting_id, TARGET_GROUP_ID, title, desc)
                )

        text = build_message_text(meeting_id)
        keyboard = get_keyboard(meeting_id)
        await context.bot.send_message(chat_id=TARGET_GROUP_ID, text=text, reply_markup=keyboard, parse_mode="HTML")
        await update.message.reply_text(f"✅ تم إنشاء الاجتماع. المعرف: <code>{meeting_id}</code>", parse_mode="HTML")
        
    except psycopg2.Error as e:
        logger.error(f"❌ Erreur PostgreSQL : {e}")
        await update.message.reply_text("⚠️ خطأ في قاعدة البيانات.")
    except Exception as e:
        logger.exception(f"❌ Erreur : {e}")
        await update.message.reply_text("⚠️ حدث خطأ غير متوقع.")

async def close_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        meeting_id = context.args[0] if context.args else None
        with get_db() as conn:
            with conn.cursor() as cur:
                if meeting_id:
                    cur.execute("SELECT * FROM meetings WHERE meeting_id=%s AND chat_id=%s", (meeting_id, TARGET_GROUP_ID))
                else:
                    cur.execute(
                        "SELECT * FROM meetings WHERE chat_id=%s AND status='open' ORDER BY created_at DESC LIMIT 1", 
                        (TARGET_GROUP_ID,)
                    )
                meeting = cur.fetchone()
                if not meeting:
                    await update.message.reply_text("❌ لا توجد اجتماعات نشطة.")
                    return
                cur.execute("UPDATE meetings SET status='closed' WHERE meeting_id=%s", (meeting["meeting_id"],))
                closed_id = meeting["meeting_id"]

        await context.bot.send_message(
            chat_id=TARGET_GROUP_ID,
            text=f"🔒 <b>تم إغلاق الاجتماع</b> : {escape_html(meeting['title'])}\nتم تثبيت القائمة.",
            parse_mode="HTML"
        )
        await update.message.reply_text(f"✅ تم إغلاق الاجتماع <code>{closed_id}</code>.", parse_mode="HTML")
        
    except Exception as e:
        logger.exception(f"❌ Erreur dans /close : {e}")
        await update.message.reply_text("⚠️ حدث خطأ غير متوقع.")

async def open_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        meeting_id = context.args[0] if context.args else None
        
        with get_db() as conn:
            with conn.cursor() as cur:
                if meeting_id:
                    cur.execute("SELECT * FROM meetings WHERE meeting_id=%s AND chat_id=%s", (meeting_id, TARGET_GROUP_ID))
                else:
                    cur.execute(
                        "SELECT * FROM meetings WHERE chat_id=%s AND status='closed' ORDER BY created_at DESC LIMIT 1", 
                        (TARGET_GROUP_ID,)
                    )
                meeting = cur.fetchone()
                
                if not meeting:
                    await update.message.reply_text("❌ لا توجد اجتماعات مغلقة لإعادة فتحها.")
                    return
                if meeting["status"] == "open":
                    await update.message.reply_text("ℹ️ هذا الاجتماع مفتوح بالفعل.")
                    return

                cur.execute("UPDATE meetings SET status='open' WHERE meeting_id=%s", (meeting["meeting_id"],))
                opened_id = meeting["meeting_id"]

        text = build_message_text(opened_id, closed=False)
        keyboard = get_keyboard(opened_id, closed=False)

        await context.bot.send_message(
            chat_id=TARGET_GROUP_ID,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML"
        )
        await update.message.reply_text(
            f"✅ تم إعادة فتح الاجتماع <code>{opened_id}</code>. تم تفعيل أزرار الحضور.",
            parse_mode="HTML"
        )
        
    except Exception as e:
        logger.exception(f"❌ Erreur dans /open : {e}")
        await update.message.reply_text("⚠️ حدث خطأ غير متوقع.")

async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        query = update.callback_query
        await query.answer()
        data = query.data

        if data.startswith("liste_page:"):
            _, status, page = data.split(":")
            await query.message.delete()
            class FakeContext:
                args = [status, page] if status != "all" else [page]
            await liste_cmd(update, FakeContext())
            return
        
        if data in ("menu_liste", "menu_help"):
            await query.answer("💡 استخدم /liste أو /menu في الدردشة.", show_alert=True)
            return
        
        if data == "cancel_del":
            await query.edit_message_text("✅ تم إلغاء الحذف.")
            return
        if data.startswith("confirm_del:"):
            await confirm_delete_callback(update, context)
            return

        parts = data.split(":", 1)
        if len(parts) != 2 or parts[0] not in ("add", "del"):
            await query.answer("⚠️ إجراء غير صالح.", show_alert=True)
            return

        action, meeting_id = parts[0], parts[1]
        user_id = query.from_user.id
        user_name = query.from_user.full_name or query.from_user.username or "مستخدم"
        chat_id = query.message.chat_id

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT chat_id, status FROM meetings WHERE meeting_id=%s", (meeting_id,))
                meeting = cur.fetchone()
                if not meeting:
                    await query.answer("⚠️ الاجتماع غير موجود.", show_alert=True)
                    return
                if meeting["status"] != "open":
                    await query.answer("🔒 الاجتماع مغلق.", show_alert=True)
                    return
                if chat_id != meeting["chat_id"]:
                    await query.answer("⚠️ مجموعة غير صحيحة.", show_alert=True)
                    return

                if action == "add":
                    cur.execute("SELECT 1 FROM attendance WHERE meeting_id=%s AND user_id=%s", (meeting_id, user_id))
                    if cur.fetchone():
                        await query.answer("ℹ️ أنت مسجل بالفعل.", show_alert=True)
                        return
                    cur.execute("INSERT INTO attendance (meeting_id, user_id, user_name) VALUES (%s, %s, %s)", 
                                (meeting_id, user_id, user_name))
                    await query.answer("✅ تم تسجيل حضورك!", show_alert=True)
                    
                elif action == "del":
                    cur.execute("SELECT 1 FROM attendance WHERE meeting_id=%s AND user_id=%s", (meeting_id, user_id))
                    if not cur.fetchone():
                        await query.answer("ℹ️ أنت غير موجود في القائمة.", show_alert=True)
                        return
                    cur.execute("DELETE FROM attendance WHERE meeting_id=%s AND user_id=%s", (meeting_id, user_id))
                    await query.answer("❌ تم إزالة حضورك.", show_alert=True)

        text = build_message_text(meeting_id)
        keyboard = get_keyboard(meeting_id)
        try:
            await query.edit_message_text(text=text, reply_markup=keyboard, parse_mode="HTML")
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                logger.warning(f"⚠️ Échec édition : {e}")
                
    except psycopg2.Error as e:
        logger.error(f"❌ Erreur PostgreSQL : {e}")
        await query.answer("⚠️ خطأ في قاعدة البيانات.", show_alert=True)
    except Exception as e:
        logger.exception(f"❌ Erreur : {e}")
        await query.answer("⚠️ حدث خطأ غير متوقع.", show_alert=True)

async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.error(f"❌ Exception: {context.error}")
    if update and update.effective_message:
        await update.effective_message.reply_text("⚠️ خطأ في البوت. راجع السجلات.")

def main():
    logger.info(f"🚀 Démarrage du bot... DATABASE_URL={'[CONFIGURÉ]' if DATABASE_URL else '[MANQUANT]'}")
    init_db()
    
    app = Application.builder().token(BOT_TOKEN).build()
    
    app.add_handler(CommandHandler("start", menu_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("liste", liste_cmd))
    app.add_handler(CommandHandler("reunion", reunion_cmd))
    app.add_handler(CommandHandler("close", close_cmd))
    app.add_handler(CommandHandler("open", open_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_error_handler(error_handler)
    
    logger.info("✅ Bot prêt. Tapez /menu pour commencer.")
    app.run_polling()

if __name__ == "__main__":
    main()