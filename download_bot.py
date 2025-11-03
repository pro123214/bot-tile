# Bot created by Mino Pro (Improved by Gemini)
# -*- coding: utf-8 -*-
import logging
import os
import yt_dlp
import asyncio
import aiosqlite  # <-- التحسين الأول: استخدام قاعدة بيانات غير متزامنة
import datetime
from collections import deque, defaultdict
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    CallbackQueryHandler, ConversationHandler,
    ContextTypes
)
from telegram.error import Forbidden

# -------------------- إعدادات --------------------
# التحسين الرابع: استخدام متغيرات البيئة (أكثر أماناً)
# لا تضع التوكن هنا مباشرة. قم بتعيينه في السيرفر
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_BOT_TOKEN_HERE")
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID", 8124638893)) # <-- عدله إلى الـ ID الخاص بك

MAX_FILE_SIZE = 50 * 1024 * 1024      # 50 ميجابايت (يمكنك رفعها)
MAX_WORKERS = 2
DOWNLOAD_DIR = "downloads"
RATE_LIMIT_COUNT = 3                 # 3 تحميلات بالدقيقة
RATE_LIMIT_WINDOW = 60               # نافذة الزمن بالثواني

(CHOOSING_FORMAT, CHOOSING_QUALITY) = range(2)
# -------------------------------------------------

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

DOWNLOAD_QUEUE: asyncio.Queue = None
_rate_limit_store = defaultdict(lambda: deque())


# -------------------- قاعدة البيانات (Async) --------------------
async def setup_database():
    """إعداد قاعدة البيانات باستخدام aiosqlite (غير متزامن)."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    try:
        async with aiosqlite.connect('bot_database.db') as db:
            await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                join_date TEXT,
                is_banned INTEGER DEFAULT 0
            )
            """)
            await db.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                download_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                title TEXT,
                platform TEXT,
                download_type TEXT,
                download_date TEXT,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
            """)
            await db.commit()
            logger.info("Database setup complete (async).")
    except Exception as e:
        logger.error(f"Database setup failed: {e}")


async def is_user_banned(user_id: int) -> bool:
    """فحص الحظر (غير متزامن)."""
    try:
        async with aiosqlite.connect('bot_database.db') as db:
            async with db.execute("SELECT is_banned FROM users WHERE user_id = ?", (user_id,)) as cursor:
                result = await cursor.fetchone()
                return bool(result and result[0] == 1)
    except Exception as e:
        logger.error(f"is_user_banned check failed: {e}")
        return False


# -------------------- نظام الحد من المعدل --------------------
def check_and_record_rate_limit(user_id: int) -> bool:
    """يفحص ويسجل الحد. يبقى متزامن لأنه سريع (في الذاكرة)."""
    now = datetime.datetime.utcnow().timestamp()
    dq = _rate_limit_store[user_id]
    while dq and now - dq[0] > RATE_LIMIT_WINDOW:
        dq.popleft()
    if len(dq) >= RATE_LIMIT_COUNT:
        return False
    dq.append(now)
    return True


# -------------------- التحسين الثاني: مؤثر الرسائل (Spinner) --------------------
async def animate_message(application: Application, chat_id: int, message_id: int, text: str, is_caption: bool = False):
    """تحديث رسالة بشكل متكرر لإظهار النشاط."""
    animation_chars = ["( 📥 )", "( 📥 . )", "( 📥 .. )", "( 📥 ... )"]
    bot = application.bot
    bot_data = application.bot_data
    key = (chat_id, message_id)
    try:
        while True:
            for chars in animation_chars:
                new_text = f"{text}\n\n{chars}"
                if bot_data.get(key) != new_text:
                    try:
                        if is_caption:
                            await bot.edit_message_caption(caption=new_text, chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML)
                        else:
                            await bot.edit_message_text(text=new_text, chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML)
                        bot_data[key] = new_text
                    except Exception:
                        pass
                await asyncio.sleep(0.7)
    except asyncio.CancelledError:
        return
    finally:
        if key in bot_data:
            del bot_data[key]


# -------------------- التحميل (مع الدمج الصحيح) --------------------
async def process_download(application: Application, chat_id: int, user_link: str, info_dict: dict, choice: str, format_id: str, message_id: int, sent_as_photo: bool):
    bot = application.bot
    file_path = None
    output_template = os.path.join(DOWNLOAD_DIR, f"{chat_id}_{info_dict.get('id','media')}")

    try:
        if choice == 'dl_audio':
            ydl_opts_download = {
                'format': 'bestaudio/best',
                'postprocessors': [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '192'}],
                'outtmpl': output_template + ".%(ext)s", 'quiet': True,
            }
            expected_exts = ('.mp3',)
        else:
            # هذا هو الإصلاح الأهم: الدمج التلقائي
            ydl_opts_download = {
                'format': f'{format_id}+bestaudio/best' if format_id else 'bestvideo+bestaudio/best',
                'outtmpl': output_template + ".%(ext)s",
                'merge_output_format': 'mp4',
                'quiet': True,
            }
            expected_exts = ('.mp4', '.mkv', '.webm')

        # استخدام مؤثر التحميل
        animation_task = asyncio.create_task(
            animate_message(application, chat_id, message_id, f"📥 جارٍ التحميل: {info_dict.get('title','media')[:50]}", is_caption=sent_as_photo)
        )

        try:
            with yt_dlp.YoutubeDL(ydl_opts_download) as ydl:
                await asyncio.to_thread(ydl.download, [user_link])
        finally:
            animation_task.cancel()
            try: await animation_task
            except Exception: pass

        # العثور على الملف الناتج
        found_file = None
        for f in os.listdir(DOWNLOAD_DIR):
            if f.startswith(os.path.basename(output_template)) and os.path.splitext(f)[1].lower() in expected_exts:
                found_file = os.path.join(DOWNLOAD_DIR, f)
                break
        
        if not found_file:
            raise Exception("فشل العثور على الملف بعد التحميل.")
        
        file_path = found_file

        # استخدام مؤثر الرفع
        animation_task_upload = asyncio.create_task(
            animate_message(application, chat_id, message_id, "📤 جارٍ رفع الملف إليك", is_caption=sent_as_photo)
        )
        try:
            bot_username = application.bot_data.get('bot_username', 'DownloaderBot')
            caption = f"{info_dict.get('title','ملف')}\n\n--\n📥 تحميل بواسطة: @{bot_username}"
            
            with open(file_path, 'rb') as f:
                if file_path.endswith('.mp3'):
                    await bot.send_audio(chat_id=chat_id, audio=f, caption=caption)
                else:
                    await bot.send_video(chat_id=chat_id, video=f, caption=caption, supports_streaming=True)
        finally:
            animation_task_upload.cancel()
            try: await animation_task_upload
            except Exception: pass

        # تسجيل التحميل (بشكل غير متزامن)
        async with aiosqlite.connect('bot_database.db') as db:
            await db.execute(
                "INSERT INTO downloads (user_id, title, platform, download_type, download_date) VALUES (?, ?, ?, ?, ?)",
                (chat_id, info_dict.get('title','N/A'), info_dict.get('extractor_key','N/A'), choice, datetime.datetime.now().isoformat())
            )
            await db.commit()

        # حذف رسالة "الانتظار"
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Error in process_download: {e}", exc_info=True)
        error_text = "❌ حدث خطأ أثناء التحميل أو الدمج."
        try:
            if sent_as_photo:
                await bot.edit_message_caption(caption=error_text, chat_id=chat_id, message_id=message_id)
            else:
                await bot.edit_message_text(text=error_text, chat_id=chat_id, message_id=message_id)
        except Exception:
            pass
    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception as e:
                 logger.warning(f"Failed to remove file {file_path}: {e}")


# -------------------- العامل (Worker) --------------------
async def worker(name: str, queue: asyncio.Queue, application: Application):
    logger.info(f"{name} started.")
    while True:
        job = await queue.get()
        try:
            chat_id, user_link, info_dict, choice, format_id, message_id, sent_as_photo = job
            
            # فحص الحد من المعدل عند بدء المهمة فعلياً
            if not check_and_record_rate_limit(chat_id):
                error_text = "⚠️ تجاوزت حد التحميلات (3 تحميلات بالدقيقة). حاول لاحقاً."
                if sent_as_photo:
                    await application.bot.edit_message_caption(caption=error_text, chat_id=chat_id, message_id=message_id)
                else:
                    await application.bot.edit_message_text(text=error_text, chat_id=chat_id, message_id=message_id)
            else:
                await process_download(application, chat_id, user_link, info_dict, choice, format_id, message_id, sent_as_photo)
        except Exception as e:
            logger.error(f"{name} error: {e}")
        finally:
            queue.task_done()


# -------------------- بدء المحادثة (مع الصور المصغرة) --------------------
async def _start_conversation_with_link(update: Update, context: ContextTypes.DEFAULT_TYPE, user_link: str, original_message, processing_message):
    
    if await is_user_banned(update.effective_user.id):
        await processing_message.edit_text("❌ أنت محظور من استخدام هذا البوت.")
        return ConversationHandler.END

    if not check_and_record_rate_limit(update.effective_user.id):
        await processing_message.edit_text("⚠️ تجاوزت حد التحميلات (3 تحميلات بالدقيقة). حاول لاحقاً.")
        return ConversationHandler.END

    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}) as ydl:
            info_dict = await asyncio.to_thread(ydl.extract_info, user_link, download=False)
    except Exception as e:
        logger.warning(f"Failed to extract info: {e}")
        await processing_message.edit_text("❌ فشل في جلب معلومات الفيديو. قد يكون الرابط غير صالح أو الفيديو خاص.")
        return ConversationHandler.END

    if 'entries' in info_dict:
        await processing_message.edit_text("❌ لا يمكن تحميل قوائم التشغيل. يرجى إرسال رابط فيديو واحد.")
        return ConversationHandler.END

    context.user_data['info_dict'] = info_dict
    context.user_data['user_link'] = user_link

    thumbnail_url = info_dict.get('thumbnail')
    title = info_dict.get('title', 'ملف ميديا')[:200]
    caption = f"<b>{title}</b>\n\nاختر الصيغة المطلوبة:"

    keyboard = [
        [
            InlineKeyboardButton("🎬 فيديو (Video)", callback_data='dl_video'),
            InlineKeyboardButton("🎵 صوت (Audio)", callback_data='dl_audio'),
        ],
        [InlineKeyboardButton("ℹ️ معلومات", callback_data='dl_info')],
        [InlineKeyboardButton("❌ إلغاء", callback_data='dl_cancel')]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    sent_as_photo = False
    try:
        # التحسين الثاني: محاولة إرسال الصورة المصغرة
        if thumbnail_url:
            sent_msg = await original_message.reply_photo(photo=thumbnail_url, caption=caption, reply_markup=reply_markup, parse_mode=ParseMode.HTML)
            sent_as_photo = True
        else:
            sent_msg = await original_message.reply_text(text=caption, reply_markup=reply_markup, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.warning(f"Failed to send thumbnail, falling back to text: {e}")
        sent_msg = await original_message.reply_text(text=caption, reply_markup=reply_markup, parse_mode=ParseMode.HTML)

    context.user_data['message_id'] = sent_msg.message_id
    context.user_data['sent_as_photo'] = sent_as_photo
    await processing_message.delete()
    return CHOOSING_FORMAT


# -------------------- الأوامر الأساسية --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    # استخدام aiosqlite (غير متزامن)
    async with aiosqlite.connect('bot_database.db') as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (user_id, first_name, username, join_date, is_banned) VALUES (?, ?, ?, ?, 0)",
            (user.id, user.first_name, user.username, datetime.datetime.now().isoformat())
        )
        await db.commit()
    
    await update.message.reply_text(f"👋 مرحباً <b>{user.first_name}</b>!\nأرسل رابط فيديو وسأحمله لك.", parse_mode=ParseMode.HTML)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = (
        "<b>📖 طريقة الاستخدام</b>\n"
        "• أرسل رابط فيديو (يوتيوب، تيك توك...)\n"
        "• اختر بين فيديو أو صوت.\n"
        "• الحد: 3 تحميلات بالدقيقة.\n"
    )
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML)


async def handle_link_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_link = update.message.text
    processing = await update.message.reply_text("🔍 جارٍ جلب معلومات الفيديو...")
    return await _start_conversation_with_link(update, context, user_link, update.message, processing)


# -------------------- معالجات الأزرار --------------------

async def show_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """إظهار معلومات عن الفيديو."""
    query = update.callback_query
    await query.answer()
    info_dict = context.user_data.get('info_dict')
    sent_as_photo = context.user_data.get('sent_as_photo', False)
    if not info_dict:
        await query.edit_message_text("عذراً، انتهت صلاحية هذا الطلب.")
        return ConversationHandler.END

    title = info_dict.get('title', 'N/A')
    uploader = info_dict.get('uploader', 'N/A')
    duration = info_dict.get('duration', 0)
    duration_str = str(datetime.timedelta(seconds=duration)) if duration else "N/A"
    
    info_text = (
        f"<b>ℹ️ معلومات الملف</b>\n\n"
        f"<b>العنوان:</b> {title}\n"
        f"<b>القناة:</b> {uploader}\n"
        f"<b>المدة:</b> {duration_str}\n"
    )
    keyboard = [
        [InlineKeyboardButton("⬅️ رجوع", callback_data='dl_back')],
    ]
    if sent_as_photo:
        await context.bot.edit_message_caption(caption=info_text, chat_id=query.message.chat_id, message_id=query.message.message_id, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
    else:
        await context.bot.edit_message_text(text=info_text, chat_id=query.message.chat_id, message_id=query.message.message_id, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
    
    return CHOOSING_FORMAT


async def show_back_to_main(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """الرجوع إلى القائمة الرئيسية."""
    query = update.callback_query
    await query.answer()
    info_dict = context.user_data.get('info_dict')
    sent_as_photo = context.user_data.get('sent_as_photo', False)
    if not info_dict:
        await query.edit_message_text("عذراً، انتهت صلاحية هذا الطلب.")
        return ConversationHandler.END

    title = info_dict.get('title', 'ملف ميديا')[:200]
    caption = f"<b>{title}</b>\n\nاختر الصيغة المطلوبة:"
    keyboard = [
        [
            InlineKeyboardButton("🎬 فيديو (Video)", callback_data='dl_video'),
            InlineKeyboardButton("🎵 صوت (Audio)", callback_data='dl_audio'),
        ],
        [InlineKeyboardButton("ℹ️ معلومات", callback_data='dl_info')],
        [InlineKeyboardButton("❌ إلغاء", callback_data='dl_cancel')]
    ]
    if sent_as_photo:
        await context.bot.edit_message_caption(caption=caption, chat_id=query.message.chat_id, message_id=query.message.message_id, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
    else:
        await context.bot.edit_message_text(text=caption, chat_id=query.message.chat_id, message_id=query.message.message_id, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
    
    return CHOOSING_FORMAT


async def handle_audio_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    
    info_dict = context.user_data.pop('info_dict', None)
    user_link = context.user_data.pop('user_link', None)
    message_id = context.user_data.pop('message_id', None)
    sent_as_photo = context.user_data.pop('sent_as_photo', False)

    if not info_dict:
        await query.edit_message_text("انتهت صلاحية الطلب.")
        return ConversationHandler.END

    job = (query.message.chat_id, user_link, info_dict, 'dl_audio', None, message_id, sent_as_photo)
    await DOWNLOAD_QUEUE.put(job)
    
    queue_text = f"✅ طلبك (صوت) في الطابور! أنت رقم {DOWNLOAD_QUEUE.qsize()} في الانتظار."
    if sent_as_photo:
        await context.bot.edit_message_caption(caption=queue_text, chat_id=query.message.chat_id, message_id=message_id)
    else:
        await context.bot.edit_message_text(text=queue_text, chat_id=query.message.chat_id, message_id=message_id)
        
    return ConversationHandler.END


async def show_quality_options(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """التحسين الثالث: منطق أفضل لاختيار الجودة."""
    query = update.callback_query
    await query.answer()
    info_dict = context.user_data.get('info_dict')
    sent_as_photo = context.user_data.get('sent_as_photo', False)
    if not info_dict:
        await query.edit_message_text("انتهت صلاحية الطلب.")
        return ConversationHandler.END

    formats = info_dict.get('formats', [])
    safe_formats = []
    for f in formats:
        is_video = f.get('vcodec') and f.get('vcodec') != 'none'
        is_mp4 = f.get('ext') == 'mp4'
        filesize = f.get('filesize') or f.get('filesize_approx')
        
        # فلتر محسن: فيديو + mp4 + حجم مناسب
        if is_video and is_mp4 and filesize and filesize < MAX_FILE_SIZE:
            safe_formats.append({'id': f['format_id'], 'height': f.get('height', 0), 'size_mb': round(filesize / (1024*1024), 2)})

    if not safe_formats:
        err_msg = "❌ لم أجد أي جودات MP4 (فيديو) تحت 50 ميجابايت."
        if sent_as_photo:
             await context.bot.edit_message_caption(caption=err_msg, chat_id=query.message.chat_id, message_id=query.message.message_id)
        else:
             await context.bot.edit_message_text(text=err_msg, chat_id=query.message.chat_id, message_id=query.message.message_id)
        return CHOOSING_FORMAT # يبقى في نفس القائمة

    # منطق ذكي لاختيار "عالية، متوسطة، منخفضة"
    unique_heights = {}
    for f in sorted(safe_formats, key=lambda x: x['size_mb'], reverse=True):
        if f['height'] not in unique_heights:
            unique_heights[f['height']] = f
    
    final_list = sorted(unique_heights.values(), key=lambda x: x['height'], reverse=True)
    
    options_to_show = set()
    if final_list: options_to_show.add(final_list[0]['id']) # الأعلى
    if len(final_list) > 1: options_to_show.add(final_list[-1]['id']) # الأدنى
    if len(final_list) > 2: options_to_show.add(final_list[len(final_list)//2]['id']) # الأوسط

    sorted_options = sorted([f for f in final_list if f['id'] in options_to_show], key=lambda x: x['height'], reverse=True)

    keyboard = []
    labels = ["💎 عالية", "📺 متوسطة", "📉 منخفضة"]
    for i, f in enumerate(sorted_options):
        label = labels[i] if i < len(labels) else "💿 أخرى"
        button_text = f"{label} ({f['height']}p - {f['size_mb']} MB)"
        keyboard.append([InlineKeyboardButton(button_text, callback_data=f"q_{f['id']}")])
    
    keyboard.append([InlineKeyboardButton("⬅️ رجوع", callback_data="dl_back")])
    
    caption_text = "اختر جودة الفيديو (سيتم دمج الصوت معها):"
    if sent_as_photo:
        await context.bot.edit_message_caption(caption=caption_text, chat_id=query.message.chat_id, message_id=query.message.message_id, reply_markup=InlineKeyboardMarkup(keyboard))
    else:
        await context.bot.edit_message_text(text=caption_text, chat_id=query.message.chat_id, message_id=query.message.message_id, reply_markup=InlineKeyboardMarkup(keyboard))
        
    return CHOOSING_QUALITY


async def handle_quality_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    fmt_id = query.data.split('_', 1)[1]
    
    info_dict = context.user_data.pop('info_dict', None)
    user_link = context.user_data.pop('user_link', None)
    message_id = context.user_data.pop('message_id', None)
    sent_as_photo = context.user_data.pop('sent_as_photo', False)

    if not info_dict:
        await query.edit_message_text("انتهت صلاحية الطلب.")
        return ConversationHandler.END

    job = (query.message.chat_id, user_link, info_dict, 'dl_video', fmt_id, message_id, sent_as_photo)
    await DOWNLOAD_QUEUE.put(job)
    
    queue_text = f"✅ طلبك (فيديو) في الطابور! أنت رقم {DOWNLOAD_QUEUE.qsize()} في الانتظار."
    if sent_as_photo:
        await context.bot.edit_message_caption(caption=queue_text, chat_id=query.message.chat_id, message_id=message_id)
    else:
        await context.bot.edit_message_text(text=queue_text, chat_id=query.message.chat_id, message_id=message_id)
        
    return ConversationHandler.END


async def handle_cancel_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    sent_as_photo = context.user_data.get('sent_as_photo', False)
    
    if sent_as_photo:
        await context.bot.edit_message_caption(caption="👍 تم الإلغاء.", chat_id=query.message.chat_id, message_id=query.message.message_id)
    else:
        await query.edit_message_text("👍 تم الإلغاء.")
        
    context.user_data.clear()
    return ConversationHandler.END


# -------------------- بدء العمال --------------------
async def post_init_tasks(application: Application):
    """المهام التي تبدأ بعد تشغيل البوت."""
    try:
        me = await application.bot.get_me()
        application.bot_data['bot_username'] = me.username
    except Exception:
        application.bot_data['bot_username'] = "DownloaderBot"
    
    # إعداد قاعدة البيانات بشكل غير متزامن
    await setup_database()
    
    global DOWNLOAD_QUEUE
    DOWNLOAD_QUEUE = asyncio.Queue()
    for i in range(MAX_WORKERS):
        asyncio.create_task(worker(f"Worker-{i+1}", DOWNLOAD_QUEUE, application))
    logger.info(f"Workers started: {MAX_WORKERS}")


# -------------------- تشغيل البوت --------------------
def main():
    if TELEGRAM_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.error("❗❗❗ خطأ: لم يتم العثور على توكن البوت في متغيرات البيئة (TELEGRAM_TOKEN).")
        logger.error("يرجى تعيينه قبل التشغيل.")
        return

    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init_tasks)
        .read_timeout(30)
        .write_timeout(30)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[
            MessageHandler(filters.TEXT & filters.Entity('url') & ~filters.COMMAND, handle_link_entry)
        ],
        states={
            CHOOSING_FORMAT: [
                CallbackQueryHandler(show_quality_options, pattern='^dl_video$'),
                CallbackQueryHandler(handle_audio_choice, pattern='^dl_audio$'),
                CallbackQueryHandler(show_info, pattern='^dl_info$'),
                CallbackQueryHandler(show_back_to_main, pattern='^dl_back$'),
                CallbackQueryHandler(handle_cancel_choice, pattern='^dl_cancel$')
            ],
            CHOOSING_QUALITY: [
                CallbackQueryHandler(handle_quality_choice, pattern='^q_'),
                CallbackQueryHandler(show_back_to_main, pattern='^dl_back$'),
                CallbackQueryHandler(handle_cancel_choice, pattern='^dl_cancel$')
            ]
        },
        fallbacks=[CommandHandler("cancel", handle_cancel_choice)],
    )

    app.add_handler(conv_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.Entity('url'), lambda u,c: u.message.reply_text("عذراً، الرجاء إرسال رابط صالح.")))

    logger.info("Bot is running (v3 - Optimized).")
    app.run_polling()


if __name__ == "__main__":
    main()
