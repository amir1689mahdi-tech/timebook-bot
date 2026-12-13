import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl

from aiohttp import web
from dotenv import load_dotenv
from telegram import (
    Update, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove,
    InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo,
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, filters,
)

load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
WEBHOOK_SECRET = os.getenv('WEBHOOK_SECRET', '').strip()
WEBHOOK_PATH = os.getenv('WEBHOOK_PATH', 'timebook-webhook').strip().strip('/')
DATABASE_PATH = os.getenv('DB_PATH', 'timebook.db')
OWNER_ID = int(os.getenv('OWNER_ID', '7368827514'))
LEGACY_ADMIN_IDS = {int(x.strip()) for x in os.getenv('ADMIN_IDS', '').split(',') if x.strip().isdigit()}
BASE_URL = os.getenv('RENDER_EXTERNAL_URL', '').rstrip('/')
PORT = int(os.getenv('PORT', '10000'))

if not BOT_TOKEN or not WEBHOOK_SECRET or not BASE_URL:
    raise RuntimeError('BOT_TOKEN, WEBHOOK_SECRET and RENDER_EXTERNAL_URL are required.')
if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', WEBHOOK_SECRET):
    raise RuntimeError('WEBHOOK_SECRET must contain only letters, numbers, _ or -.')

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(name)s | %(message)s')
log = logging.getLogger('timebook')
CONSENT, NAME, PHONE, DESCRIPTION = range(4)
VALID_STATUSES = {'new', 'reviewing', 'done', 'cancelled'}
STATUS_FA = {'new': 'جدید', 'reviewing': 'در حال بررسی', 'done': 'انجام‌شده', 'cancelled': 'لغوشده'}


def db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_user_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new'
        )''')
        cols = {row['name'] for row in c.execute('PRAGMA table_info(requests)')}
        if 'status' not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN status TEXT NOT NULL DEFAULT 'new'")
        c.execute('''CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY,
            role TEXT NOT NULL CHECK(role IN ('owner','admin')),
            added_at TEXT NOT NULL,
            added_by INTEGER
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL, action TEXT NOT NULL, created_at TEXT NOT NULL
        )''')
        c.execute('CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        # Seed the owner every startup, but import legacy admins only once.
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        c.execute("INSERT OR IGNORE INTO admins(user_id, role, added_at, added_by) VALUES(?, 'owner', ?, ?)", (OWNER_ID, now, OWNER_ID))
        migrated = c.execute("SELECT 1 FROM app_meta WHERE key='legacy_admins_migrated'").fetchone()
        if not migrated:
            for legacy_id in LEGACY_ADMIN_IDS:
                if legacy_id != OWNER_ID:
                    c.execute("INSERT OR IGNORE INTO admins(user_id, role, added_at, added_by) VALUES(?, 'admin', ?, ?)", (legacy_id, now, OWNER_ID))
            c.execute("INSERT INTO app_meta(key, value) VALUES('legacy_admins_migrated', '1')")


def is_admin(user_id: int) -> bool:
    with db() as c:
        return c.execute('SELECT 1 FROM admins WHERE user_id=?', (user_id,)).fetchone() is not None


def is_owner(user_id: int) -> bool:
    with db() as c:
        row = c.execute('SELECT role FROM admins WHERE user_id=?', (user_id,)).fetchone()
    return bool(row and row['role'] == 'owner')


def active_admin_ids():
    with db() as c:
        return [r['user_id'] for r in c.execute('SELECT user_id FROM admins').fetchall()]


def classify_request(description: str) -> str:
    text = description.casefold()
    groups = {
        'دندان‌پزشکی': ['دندان', 'لثه', 'ارتودنسی', 'عصب‌کشی'],
        'پوست و مو': ['پوست', 'مو', 'جوش', 'ریزش مو'],
        'چشم‌پزشکی': ['چشم', 'بینایی', 'عینک'],
        'عمومی': ['سرماخوردگی', 'تب', 'سرفه', 'معاینه'],
    }
    for category, words in groups.items():
        if any(word in text for word in words):
            return category
    return 'نیازمند بررسی پذیرش'


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    buttons = [[InlineKeyboardButton('می‌پذیرم و ادامه می‌دهم', callback_data='consent_yes'),
                InlineKeyboardButton('لغو', callback_data='consent_no')]]
    await update.message.reply_text(
        'سلام. به سامانه پذیرش Time Book خوش آمدی.\n\n'
        'برای ثبت درخواست، نام، شماره تماس و شرح کوتاه درخواست دریافت می‌شود و برای پیگیری در اختیار پذیرش قرار می‌گیرد.\n'
        'این ربات تشخیص پزشکی یا توصیه درمانی ارائه نمی‌کند.\n\n'
        'با ادامه، با ثبت این اطلاعات برای پیگیری درخواست موافقت می‌کنی؟',
        reply_markup=InlineKeyboardMarkup(buttons))
    return CONSENT


async def consent_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == 'consent_no':
        await q.edit_message_text('درخواست ثبت نشد. هر زمان خواستی می‌توانی دوباره /start را بزنی.')
        return ConversationHandler.END
    await q.edit_message_text('لطفاً نام و نام خانوادگی خود را وارد کن:')
    return NAME


async def receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not 3 <= len(name) <= 100:
        await update.message.reply_text('نام باید بین ۳ تا ۱۰۰ نویسه باشد. دوباره وارد کن:')
        return NAME
    context.user_data['full_name'] = name
    kb = [[KeyboardButton('ارسال شماره تماس', request_contact=True)]]
    await update.message.reply_text('شماره تماس را با دکمه زیر ارسال کن یا شماره را دستی بنویس:',
        reply_markup=ReplyKeyboardMarkup(kb, resize_keyboard=True, one_time_keyboard=True))
    return PHONE


async def receive_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.contact:
        contact = update.message.contact
        if contact.user_id and contact.user_id != update.effective_user.id:
            await update.message.reply_text('لطفاً شماره تماس خودت را ارسال کن یا آن را دستی بنویس.')
            return PHONE
        phone = contact.phone_number
    else:
        phone = update.message.text.strip()
        digits = ''.join(ch for ch in phone if ch.isdigit())
        if not 8 <= len(digits) <= 15:
            await update.message.reply_text('شماره واردشده معتبر به نظر نمی‌رسد. دوباره وارد کن:')
            return PHONE
    context.user_data['phone'] = phone
    await update.message.reply_text('حالا در یک پیام کوتاه توضیح بده برای چه موضوعی درخواست داری:',
        reply_markup=ReplyKeyboardRemove())
    return DESCRIPTION


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    description = update.message.text.strip()
    if not 5 <= len(description) <= 1500:
        await update.message.reply_text('شرح درخواست باید بین ۵ تا ۱۵۰۰ نویسه باشد. دوباره بنویس:')
        return DESCRIPTION
    user = update.effective_user
    name = context.user_data.get('full_name', 'ثبت‌نشده')
    phone = context.user_data.get('phone', 'ثبت‌نشده')
    category = classify_request(description)
    created = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with db() as c:
        cur = c.execute('''INSERT INTO requests
            (telegram_user_id, username, full_name, phone, description, category, created_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'new')''',
            (user.id, user.username, name, phone, description, category, created))
        rid = cur.lastrowid
    await update.message.reply_text(f'درخواستت ثبت شد.\n\nکد پیگیری: TB-{rid:05d}\nدسته‌بندی اولیه: {category}\n\n'
        'این دسته‌بندی فقط برای مرتب‌سازی است و تشخیص پزشکی محسوب نمی‌شود.',
        reply_markup=ReplyKeyboardRemove())
    note = (f'درخواست جدید Time Book\nکد: TB-{rid:05d}\nنام: {name}\nشماره: {phone}\n'
            f'دسته‌بندی: {category}\nشرح: {description}\nشناسه تلگرام: {user.id}')
    for aid in active_admin_ids():
        try:
            await context.bot.send_message(aid, note)
        except Exception:
            log.exception('Could not notify admin %s', aid)
    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text('فرایند ثبت درخواست لغو شد.', reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text('این بخش فقط برای مدیران فعال است.')
        return
    kb = [[InlineKeyboardButton('باز کردن پنل مدیریت', web_app=WebAppInfo(url=f'{BASE_URL}/admin'))]]
    await update.message.reply_text('پنل مدیریت Time Book', reply_markup=InlineKeyboardMarkup(kb))


async def requests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text('دسترسی غیرمجاز.')
        return
    with db() as c:
        rows = c.execute('SELECT id, full_name, category, status, created_at FROM requests ORDER BY id DESC LIMIT 10').fetchall()
    if not rows:
        await update.message.reply_text('هنوز درخواستی ثبت نشده است.')
        return
    lines = ['۱۰ درخواست آخر:']
    for r in rows:
        lines.append(f"TB-{r['id']:05d} | {r['full_name']} | {r['category']} | {STATUS_FA.get(r['status'], r['status'])}")
    await update.message.reply_text('\n'.join(lines))


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text('دسترسی غیرمجاز.')
        return
    with db() as c:
        total = c.execute('SELECT COUNT(*) FROM requests').fetchone()[0]
        new = c.execute("SELECT COUNT(*) FROM requests WHERE status='new'").fetchone()[0]
        reviewing = c.execute("SELECT COUNT(*) FROM requests WHERE status='reviewing'").fetchone()[0]
        done = c.execute("SELECT COUNT(*) FROM requests WHERE status='done'").fetchone()[0]
    await update.message.reply_text(f'آمار Time Book\nکل درخواست‌ها: {total}\nجدید: {new}\nدر حال بررسی: {reviewing}\nانجام‌شده: {done}')


async def require_owner(request):
    user = await require_admin(request)
    if not is_owner(user['id']):
        raise web.HTTPForbidden(text='فقط مالک اصلی می‌تواند مدیران را تغییر دهد.')
    return user


async def api_admins(request):
    user = await require_admin(request)
    with db() as c:
        rows = c.execute("SELECT user_id, role, added_at FROM admins ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, added_at").fetchall()
    return web.json_response({'items': [dict(r) for r in rows], 'can_manage': is_owner(user['id'])})


async def api_add_admin(request):
    actor = await require_owner(request)
    try:
        body = await request.json()
        target = int(str(body.get('user_id', '')).strip())
    except (ValueError, TypeError, Exception):
        raise web.HTTPBadRequest(text='شناسه عددی معتبر وارد کن.')
    if target < 10000 or target > 999999999999999:
        raise web.HTTPBadRequest(text='شناسه عددی معتبر وارد کن.')
    if target == OWNER_ID:
        raise web.HTTPConflict(text='این شناسه از قبل مالک اصلی است.')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with db() as c:
        exists = c.execute('SELECT 1 FROM admins WHERE user_id=?', (target,)).fetchone()
        if exists:
            raise web.HTTPConflict(text='این کاربر از قبل مدیر است.')
        c.execute("INSERT INTO admins(user_id, role, added_at, added_by) VALUES(?, 'admin', ?, ?)", (target, now, actor['id']))
        c.execute('INSERT INTO admin_audit(actor_id,target_id,action,created_at) VALUES(?,?,?,?)', (actor['id'], target, 'add', now))
    return web.json_response({'ok': True, 'user_id': target})


async def api_remove_admin(request):
    actor = await require_owner(request)
    try:
        target = int(request.match_info['uid'])
    except ValueError:
        raise web.HTTPBadRequest(text='شناسه نامعتبر است.')
    if target == OWNER_ID:
        raise web.HTTPForbidden(text='مالک اصلی قابل حذف نیست.')
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with db() as c:
        row = c.execute('SELECT role FROM admins WHERE user_id=?', (target,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text='این مدیر پیدا نشد.')
        if row['role'] == 'owner':
            raise web.HTTPForbidden(text='مالک اصلی قابل حذف نیست.')
        c.execute('DELETE FROM admins WHERE user_id=?', (target,))
        c.execute('INSERT INTO admin_audit(actor_id,target_id,action,created_at) VALUES(?,?,?,?)', (actor['id'], target, 'remove', now))
    return web.json_response({'ok': True, 'user_id': target})


def validate_init_data(init_data: str):
    if not init_data or len(init_data) > 8192:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = pairs.pop('hash', None)
        if not received_hash:
            return None
        check = '\n'.join(f'{k}={v}' for k, v in sorted(pairs.items()))
        secret = hmac.new(b'WebAppData', BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        auth_date = int(pairs.get('auth_date', '0'))
        if abs(int(time.time()) - auth_date) > 86400:
            return None
        user = json.loads(pairs.get('user', '{}'))
        return user if isinstance(user, dict) else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def require_admin(request):
    user = validate_init_data(request.headers.get('X-Telegram-Init-Data', ''))
    if not user or not isinstance(user.get('id'), int) or not is_admin(user['id']):
        raise web.HTTPUnauthorized(text='دسترسی غیرمجاز')
    return user


async def admin_page(request):
    return web.FileResponse(os.path.join(os.path.dirname(__file__), 'admin.html'))


async def api_stats(request):
    await require_admin(request)
    with db() as c:
        total = c.execute('SELECT COUNT(*) FROM requests').fetchone()[0]
        counts = {s: c.execute('SELECT COUNT(*) FROM requests WHERE status=?', (s,)).fetchone()[0] for s in VALID_STATUSES}
    return web.json_response({'total': total, 'counts': counts})


async def api_requests(request):
    await require_admin(request)
    q = request.query.get('q', '').strip()[:100]
    status = request.query.get('status', '').strip()
    sql = 'SELECT * FROM requests WHERE 1=1'
    args = []
    if q:
        sql += ' AND (CAST(id AS TEXT) LIKE ? OR full_name LIKE ? OR phone LIKE ? OR category LIKE ?)'
        args.extend([f'%{q}%'] * 4)
    if status in VALID_STATUSES:
        sql += ' AND status=?'
        args.append(status)
    sql += ' ORDER BY id DESC LIMIT 100'
    with db() as c:
        rows = c.execute(sql, args).fetchall()
    items = []
    for r in rows:
        items.append({k: r[k] for k in r.keys()})
    return web.json_response({'items': items, 'statuses': STATUS_FA})


async def api_update_status(request):
    await require_admin(request)
    rid = int(request.match_info['rid'])
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text='درخواست نامعتبر')
    status = body.get('status')
    if status not in VALID_STATUSES:
        raise web.HTTPBadRequest(text='وضعیت نامعتبر')
    with db() as c:
        cur = c.execute('UPDATE requests SET status=? WHERE id=?', (status, rid))
        if cur.rowcount == 0:
            raise web.HTTPNotFound(text='درخواست پیدا نشد')
    return web.json_response({'ok': True})


async def health(request):
    return web.json_response({'ok': True, 'service': 'timebook'})


async def telegram_webhook(request):
    if not hmac.compare_digest(request.headers.get('X-Telegram-Bot-Api-Secret-Token', ''), WEBHOOK_SECRET):
        raise web.HTTPUnauthorized()
    try:
        data = await request.json()
        update = Update.de_json(data, request.app['telegram'].bot)
        await request.app['telegram'].update_queue.put(update)
    except Exception:
        log.exception('Invalid Telegram update')
        raise web.HTTPBadRequest()
    return web.Response(text='ok')


async def main():
    init_db()
    application = Application.builder().token(BOT_TOKEN).build()
    conversation = ConversationHandler(
        entry_points=[CommandHandler('start', start)],
        states={
            CONSENT: [CallbackQueryHandler(consent_choice, pattern=r'^consent_(yes|no)$')],
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_name)],
            PHONE: [MessageHandler(filters.CONTACT, receive_phone), MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone)],
            DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description)],
        },
        fallbacks=[CommandHandler('cancel', cancel)], allow_reentry=True)
    application.add_handler(conversation)
    application.add_handler(CommandHandler('admin', admin))
    application.add_handler(CommandHandler('requests', requests_cmd))
    application.add_handler(CommandHandler('stats', stats_cmd))

    await application.initialize()
    await application.start()
    await application.bot.set_webhook(url=f'{BASE_URL}/{WEBHOOK_PATH}', secret_token=WEBHOOK_SECRET,
                                      allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

    app = web.Application(client_max_size=1024 * 1024)
    app['telegram'] = application
    app.router.add_get('/healthz', health)
    app.router.add_post(f'/{WEBHOOK_PATH}', telegram_webhook)
    app.router.add_get('/admin', admin_page)
    app.router.add_get('/api/admin/stats', api_stats)
    app.router.add_get('/api/admin/requests', api_requests)
    app.router.add_post('/api/admin/requests/{rid}/status', api_update_status)
    app.router.add_get('/api/admin/admins', api_admins)
    app.router.add_post('/api/admin/admins', api_add_admin)
    app.router.add_delete('/api/admin/admins/{uid}', api_remove_admin)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    log.info('Time Book webhook and admin Mini App started on port %s', PORT)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await application.stop()
        await application.shutdown()


if __name__ == '__main__':
    asyncio.run(main())
