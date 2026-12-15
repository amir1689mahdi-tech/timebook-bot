"""Time Book dental reception bot (single dentist, experimental use only)."""
from __future__ import annotations

import asyncio
import base64
from html import escape as html_escape
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import psycopg
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import jdatetime
from aiohttp import web
from dotenv import load_dotenv
from telegram import (
    Update, BotCommand, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove,
    InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo,
)
from auth import validate_init_data as validate_telegram_init_data
from ai_service import AI_ENABLED, AIUnavailable, generate_ai_reply
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, filters,
)

load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
WEBHOOK_SECRET = os.getenv('WEBHOOK_SECRET', '').strip()
WEBHOOK_PATH = os.getenv('WEBHOOK_PATH', 'timebook-webhook').strip().strip('/')
DATABASE_PATH = os.getenv('DB_PATH', 'timebook.db')
DATABASE_URL = os.getenv('DATABASE_URL', '').strip()
SYNC_API_TOKEN = os.getenv('SYNC_API_TOKEN', '').strip()
OWNER_ID_RAW = os.getenv('OWNER_ID', '').strip()
OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW.isdigit() else 0
LEGACY_ADMIN_IDS = {int(x.strip()) for x in os.getenv('ADMIN_IDS', '').split(',') if x.strip().isdigit()}
BASE_URL = (os.getenv('RENDER_EXTERNAL_URL', '') or os.getenv('PUBLIC_BASE_URL', '')).rstrip('/')
CLINIC_NAME = os.getenv('CLINIC_NAME', 'مطب دندان‌پزشکی').strip()
CLINIC_DOCTOR = os.getenv('CLINIC_DOCTOR', '').strip()
CLINIC_SPECIALTY = os.getenv('CLINIC_SPECIALTY', '').strip()
CLINIC_ADDRESS = os.getenv('CLINIC_ADDRESS', '').strip()
CLINIC_PHONE = os.getenv('CLINIC_PHONE', '').strip()
CLINIC_HOURS = os.getenv('CLINIC_HOURS', '').strip()
CLINIC_DESCRIPTION = os.getenv('CLINIC_DESCRIPTION', 'برای مراجعه به مطب، خدمت موردنظر و زمان مناسب را به‌صورت آنلاین انتخاب کنید.').strip()
WEB_ADMIN_EMAIL = os.getenv('WEB_ADMIN_EMAIL', '').strip()
WEB_ADMIN_PASSWORD = os.getenv('WEB_ADMIN_PASSWORD', '')
WEB_SESSION_SECRET = os.getenv('WEB_SESSION_SECRET', '').strip()
PORT = int(os.getenv('PORT', '10000'))
TZ = ZoneInfo('Asia/Tehran')
WORK_START = os.getenv('WORK_START', '09:00')
WORK_END = os.getenv('WORK_END', '17:00')
# Python weekday: Monday=0 ... Sunday=6. Iran work week: Saturday through Thursday.
WORK_DAYS = {int(x) for x in os.getenv('WORK_DAYS', '5,6,0,1,2,3').split(',') if x.strip().isdigit()}

BOT_ENABLED = bool(BOT_TOKEN) and os.getenv('ENABLE_TELEGRAM_BOT', 'true').strip().lower() in {'1', 'true', 'yes', 'on'}
if BOT_ENABLED and (not WEBHOOK_SECRET or not BASE_URL or OWNER_ID <= 0):
    raise RuntimeError('When Telegram is enabled, WEBHOOK_SECRET, OWNER_ID and a public base URL are required.')
if BOT_ENABLED and not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', WEBHOOK_SECRET):
    raise RuntimeError('WEBHOOK_SECRET must contain only letters, numbers, _ or -.')
if WEB_SESSION_SECRET and len(WEB_SESSION_SECRET) < 32:
    raise RuntimeError('WEB_SESSION_SECRET must be at least 32 characters.')

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(name)s | %(message)s')
# HTTP client INFO logs include full Telegram API URLs, which contain the bot token.
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
log = logging.getLogger('timebook')
CONSENT, NAME, PHONE, DESCRIPTION, APPOINTMENT_DATETIME, CONFIRM = range(6)
VALID_STATUSES = {'new', 'reviewing', 'done', 'cancelled'}
STATUS_FA = {'new': 'جدید', 'reviewing': 'در حال بررسی', 'done': 'انجام‌شده', 'cancelled': 'لغوشده'}
APPOINTMENT_STATUSES = {'confirmed', 'cancelled'}
APPOINTMENT_STATUS_FA = {'confirmed': 'رزروشده', 'cancelled': 'لغوشده'}

SERVICES = {
    'checkup': ('چکاپ', 15),
    'cleaning': ('جرم‌گیری', 30),
    'filling': ('ترمیم دندان', 45),
    'root_canal': ('درمان ریشه', 60),
    'extraction': ('کشیدن دندان', 45),
    'orthodontics': ('ارتودنسی', 30),
    'consultation': ('مشاوره دندان‌پزشکی', 15),
    'pain': ('معاینه به‌دلیل درد دندان', 30),
    'other': ('سایر درخواست‌های دندان‌پزشکی', 30),
}


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc, tb):
        result = super().__exit__(exc_type, exc, tb)
        self.close()
        return result


class HybridRow(dict):
    """Dictionary row that also supports SQLite-style integer indexes."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _hybrid_row_factory(cursor):
    # DDL and other commands can have no result description in psycopg.
    names = [column.name for column in cursor.description] if cursor.description else []
    return lambda values: HybridRow(zip(names, values))


class PostgresConnection:
    """Small compatibility layer for the existing qmark-based SQL code."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        statement = sql.strip()
        if statement.upper().startswith('PRAGMA '):
            return self.raw.execute('SELECT 1')
        statement = statement.replace('BEGIN IMMEDIATE', 'BEGIN')
        ignore_insert = statement.upper().startswith('INSERT OR IGNORE INTO')
        if ignore_insert:
            statement = re.sub(r'^INSERT OR IGNORE INTO', 'INSERT INTO', statement, flags=re.I)
            statement = statement.rstrip().rstrip(';') + ' ON CONFLICT DO NOTHING'
        statement = statement.replace('?', '%s')
        try:
            return self.raw.execute(statement, params)
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError(str(exc)) from exc

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.raw.commit()
            else:
                self.raw.rollback()
        finally:
            self.raw.close()


def db():
    if DATABASE_URL:
        return PostgresConnection(psycopg.connect(
            DATABASE_URL, connect_timeout=10, row_factory=_hybrid_row_factory
        ))
    conn = sqlite3.connect(DATABASE_PATH, timeout=20, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=20000')
    return conn


@contextmanager
def transaction(immediate: bool = False):
    conn = db()
    try:
        conn.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_postgres_db() -> None:
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS requests (
            id BIGSERIAL PRIMARY KEY,
            telegram_user_id BIGINT NOT NULL,
            username TEXT,
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            upload_token_hash TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS admins (
            user_id BIGINT PRIMARY KEY,
            role TEXT NOT NULL CHECK(role IN ('owner','admin')),
            added_at TEXT NOT NULL,
            added_by BIGINT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS admin_audit (
            id BIGSERIAL PRIMARY KEY, actor_id BIGINT NOT NULL,
            target_id BIGINT NOT NULL, action TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        c.execute("CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS clinic_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("""CREATE TABLE IF NOT EXISTS knowledge_entries (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL,
            content TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_enabled ON knowledge_entries(enabled, category)")
        c.execute("CREATE TABLE IF NOT EXISTS weekly_hours (weekday INTEGER PRIMARY KEY CHECK(weekday BETWEEN 0 AND 6), is_open INTEGER NOT NULL DEFAULT 0, start_time TEXT NOT NULL DEFAULT '09:00', end_time TEXT NOT NULL DEFAULT '17:00')")
        c.execute("CREATE TABLE IF NOT EXISTS hour_exceptions (jalali_date TEXT PRIMARY KEY, is_open INTEGER NOT NULL, start_time TEXT, end_time TEXT, note TEXT NOT NULL DEFAULT '')")
        c.execute("""CREATE TABLE IF NOT EXISTS services (
            service_key TEXT PRIMARY KEY, title TEXT NOT NULL,
            duration_min INTEGER NOT NULL CHECK(duration_min BETWEEN 5 AND 240),
            enabled INTEGER NOT NULL DEFAULT 1
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS appointments (
            id BIGSERIAL PRIMARY KEY,
            request_id BIGINT NOT NULL REFERENCES requests(id) ON DELETE RESTRICT,
            jalali_date TEXT NOT NULL,
            start_minute INTEGER NOT NULL,
            end_minute INTEGER NOT NULL,
            service_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'confirmed' CHECK(status IN ('confirmed','cancelled')),
            created_at TEXT NOT NULL,
            CHECK(end_minute > start_minute)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS booking_files (
            id BIGSERIAL PRIMARY KEY,
            request_id BIGINT NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
            filename TEXT NOT NULL, content_type TEXT NOT NULL,
            file_data BYTEA NOT NULL, uploaded_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_appointments_date_status ON appointments(jalali_date, status, start_minute, end_minute)")
        c.execute("""CREATE TABLE IF NOT EXISTS telegram_updates (
            update_id BIGINT PRIMARY KEY, received_at TEXT NOT NULL
        )""")
        now = datetime.now(TZ).isoformat(timespec='seconds')
        c.execute("UPDATE admins SET role='admin' WHERE role='owner' AND user_id<>?", (OWNER_ID,))
        c.execute("""INSERT INTO admins(user_id, role, added_at, added_by) VALUES(?, 'owner', ?, ?)
                     ON CONFLICT(user_id) DO UPDATE SET role='owner'""", (OWNER_ID, now, OWNER_ID))
        for legacy_id in LEGACY_ADMIN_IDS:
            if legacy_id != OWNER_ID:
                c.execute("INSERT OR IGNORE INTO admins(user_id, role, added_at, added_by) VALUES(?, 'admin', ?, ?)", (legacy_id, now, OWNER_ID))
        for key, (title, duration) in SERVICES.items():
            c.execute('INSERT OR IGNORE INTO services(service_key,title,duration_min,enabled) VALUES(?,?,?,1)', (key, title, duration))
        clinic_seed = {'clinic_name': CLINIC_NAME, 'doctor': CLINIC_DOCTOR, 'specialty': CLINIC_SPECIALTY, 'address': CLINIC_ADDRESS, 'phone': CLINIC_PHONE, 'description': CLINIC_DESCRIPTION}
        for key, value in clinic_seed.items():
            c.execute('INSERT INTO clinic_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING', (key, value))
        # Remove legacy placeholder text so optional clinic fields stay genuinely optional.
        c.execute("UPDATE clinic_settings SET value='' WHERE key='doctor' AND value='اطلاعات پزشک توسط مطب تکمیل می‌شود'")
        c.execute("UPDATE clinic_settings SET value='' WHERE key='specialty' AND value='دندان‌پزشکی'")
        c.execute("UPDATE clinic_settings SET value='' WHERE key='address' AND value='نشانی مطب هنوز ثبت نشده است'")
        c.execute("UPDATE clinic_settings SET value='' WHERE key='phone' AND value='شماره تماس مطب هنوز ثبت نشده است'")
        for weekday in range(7):
            is_open = 1 if weekday in WORK_DAYS else 0
            c.execute('INSERT INTO weekly_hours(weekday,is_open,start_time,end_time) VALUES(?,?,?,?) ON CONFLICT(weekday) DO NOTHING', (weekday, is_open, WORK_START, WORK_END))


def init_db() -> None:
    if DATABASE_URL:
        init_postgres_db()
        return
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('''CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_user_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            upload_token_hash TEXT
        )''')
        cols = {row['name'] for row in c.execute('PRAGMA table_info(requests)')}
        if 'status' not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN status TEXT NOT NULL DEFAULT 'new'")
        if 'upload_token_hash' not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN upload_token_hash TEXT")
        c.execute('''CREATE TABLE IF NOT EXISTS booking_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
            filename TEXT NOT NULL, content_type TEXT NOT NULL,
            file_data BLOB NOT NULL, uploaded_at TEXT NOT NULL
        )''')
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
        c.execute('CREATE TABLE IF NOT EXISTS clinic_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        c.execute("""CREATE TABLE IF NOT EXISTS knowledge_entries (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL,
            content TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_enabled ON knowledge_entries(enabled, category)")
        c.execute('CREATE TABLE IF NOT EXISTS weekly_hours (weekday INTEGER PRIMARY KEY CHECK(weekday BETWEEN 0 AND 6), is_open INTEGER NOT NULL DEFAULT 0, start_time TEXT NOT NULL DEFAULT \'09:00\', end_time TEXT NOT NULL DEFAULT \'17:00\')')
        c.execute('CREATE TABLE IF NOT EXISTS hour_exceptions (jalali_date TEXT PRIMARY KEY, is_open INTEGER NOT NULL, start_time TEXT, end_time TEXT, note TEXT NOT NULL DEFAULT \'\')')
        c.execute('''CREATE TABLE IF NOT EXISTS services (
            service_key TEXT PRIMARY KEY, title TEXT NOT NULL,
            duration_min INTEGER NOT NULL CHECK(duration_min BETWEEN 5 AND 240),
            enabled INTEGER NOT NULL DEFAULT 1
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE RESTRICT,
            jalali_date TEXT NOT NULL,
            start_minute INTEGER NOT NULL,
            end_minute INTEGER NOT NULL,
            service_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'confirmed' CHECK(status IN ('confirmed','cancelled')),
            created_at TEXT NOT NULL,
            CHECK(end_minute > start_minute)
        )''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_appointments_date_status ON appointments(jalali_date, status, start_minute, end_minute)')
        c.execute('''CREATE TRIGGER IF NOT EXISTS prevent_appointment_overlap_insert
            BEFORE INSERT ON appointments WHEN NEW.status='confirmed' AND EXISTS (
                SELECT 1 FROM appointments a WHERE a.jalali_date=NEW.jalali_date AND a.status='confirmed'
                AND NOT(a.end_minute<=NEW.start_minute OR a.start_minute>=NEW.end_minute)
            ) BEGIN SELECT RAISE(ABORT, 'appointment_overlap'); END''')
        c.execute('''CREATE TRIGGER IF NOT EXISTS prevent_appointment_overlap_update
            BEFORE UPDATE OF jalali_date,start_minute,end_minute,status ON appointments
            WHEN NEW.status='confirmed' AND EXISTS (
                SELECT 1 FROM appointments a WHERE a.jalali_date=NEW.jalali_date AND a.status='confirmed' AND a.id<>NEW.id
                AND NOT(a.end_minute<=NEW.start_minute OR a.start_minute>=NEW.end_minute)
            ) BEGIN SELECT RAISE(ABORT, 'appointment_overlap'); END''')
        c.execute('''CREATE TABLE IF NOT EXISTS telegram_updates (
            update_id INTEGER PRIMARY KEY, received_at TEXT NOT NULL
        )''')
        now = datetime.now(TZ).isoformat(timespec='seconds')
        # OWNER_ID is the authoritative owner configured in the hosting environment.
        # Reconcile it on every startup so changing OWNER_ID also repairs an old DB.
        c.execute("UPDATE admins SET role='admin' WHERE role='owner' AND user_id<>?", (OWNER_ID,))
        c.execute("""INSERT INTO admins(user_id, role, added_at, added_by) VALUES(?, 'owner', ?, ?)
                     ON CONFLICT(user_id) DO UPDATE SET role='owner'""", (OWNER_ID, now, OWNER_ID))
        # Import configured legacy admins on every startup (INSERT OR IGNORE is safe).
        # This also handles ADMIN_IDS being added after the first deployment.
        for legacy_id in LEGACY_ADMIN_IDS:
            if legacy_id != OWNER_ID:
                c.execute("INSERT OR IGNORE INTO admins(user_id, role, added_at, added_by) VALUES(?, 'admin', ?, ?)", (legacy_id, now, OWNER_ID))
        for key, (title, duration) in SERVICES.items():
            c.execute('INSERT OR IGNORE INTO services(service_key,title,duration_min,enabled) VALUES(?,?,?,1)', (key, title, duration))
        clinic_seed = {'clinic_name': CLINIC_NAME, 'doctor': CLINIC_DOCTOR, 'specialty': CLINIC_SPECIALTY, 'address': CLINIC_ADDRESS, 'phone': CLINIC_PHONE, 'description': CLINIC_DESCRIPTION}
        for key, value in clinic_seed.items():
            c.execute('INSERT OR IGNORE INTO clinic_settings(key,value) VALUES(?,?)', (key, value))
        for weekday in range(7):
            c.execute('INSERT OR IGNORE INTO weekly_hours(weekday,is_open,start_time,end_time) VALUES(?,?,?,?)', (weekday, 1 if weekday in WORK_DAYS else 0, WORK_START, WORK_END))


def is_admin(user_id: int) -> bool:
    with db() as c:
        return c.execute('SELECT 1 FROM admins WHERE user_id=?', (user_id,)).fetchone() is not None


def is_owner(user_id: int) -> bool:
    with db() as c:
        row = c.execute('SELECT role FROM admins WHERE user_id=?', (user_id,)).fetchone()
    return bool(row and row['role'] == 'owner')


def active_admin_ids() -> list[int]:
    with db() as c:
        return [r['user_id'] for r in c.execute('SELECT user_id FROM admins').fetchall()]


def normalize_digits(value: str) -> str:
    trans = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
    return value.translate(trans)


def jalali_today() -> jdatetime.date:
    return jdatetime.date.fromgregorian(date=datetime.now(TZ).date())


def time_to_minute(value: str) -> int:
    value = normalize_digits(str(value)).strip()
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
        raise ValueError('invalid time')
    h, m = map(int, value.split(':'))
    return h * 60 + m


def minute_to_time(value: int) -> str:
    return f'{value // 60:02d}:{value % 60:02d}'


def parse_requested_datetime(raw: str) -> tuple[str, int] | None:
    """Accept an explicit Jalali date and 24-hour time, e.g. 1405/09/22 15:00."""
    raw = normalize_digits(raw.strip())
    match = re.search(r'(?P<y>14\d{2})\s*[/.-]\s*(?P<m>\d{1,2})\s*[/.-]\s*(?P<d>\d{1,2})\s*(?:،|,|\s|ساعت\s*)(?P<h>\d{1,2})\s*:\s*(?P<mi>\d{2})', raw)
    if not match:
        return None
    try:
        date = jdatetime.date(int(match['y']), int(match['m']), int(match['d']))
        minute = int(match['h']) * 60 + int(match['mi'])
        if int(match['h']) > 23 or int(match['mi']) > 59:
            return None
        if date < jalali_today():
            return None
        return (f'{date.year:04d}/{date.month:02d}/{date.day:02d}', minute)
    except ValueError:
        return None


def fallback_classify(description: str) -> dict[str, Any]:
    t = description.casefold().replace('ي', 'ی').replace('ك', 'ک')
    if any(w in t for w in ['برنامه نویسی', 'برنامه‌نویسی', 'کامپیوتر', 'بازی', 'فوتبال', 'آشپزی', 'سیاست']):
        return {'in_scope': False, 'service_key': 'other', 'summary': ''}
    rules = [
        ('cleaning', ['جرم گیری', 'جرم‌گیری', 'جرمگیری', 'جرم دندان']),
        ('root_canal', ['عصب کشی', 'عصب‌کشی', 'درمان ریشه']),
        ('filling', ['ترمیم', 'پر کردن', 'پرکردن', 'پوسیدگی']),
        ('extraction', ['کشیدن دندان', 'کشیدن دندون', 'دندان عقل']),
        ('orthodontics', ['ارتودنسی', 'براکت']),
        ('checkup', ['چکاپ', 'معاینه', 'بررسی دندان']),
        ('consultation', ['مشاوره']),
        ('pain', ['درد دندان', 'دندون درد', 'دندان درد', 'لثه درد']),
    ]
    for key, words in rules:
        if any(w in t for w in words):
            return {'in_scope': True, 'service_key': key, 'summary': description[:180]}
    if any(w in t for w in ['دندان', 'دندون', 'لثه', 'دهان']):
        return {'in_scope': True, 'service_key': 'other', 'summary': description[:180]}
    return {'in_scope': False, 'service_key': 'other', 'summary': ''}


def classify_dental_request(description: str) -> dict[str, Any]:
    """Local rule-based classifier. It does not call an external AI service."""
    return fallback_classify(description)


def get_service(service_key: str) -> sqlite3.Row | None:
    with db() as c:
        return c.execute('SELECT * FROM services WHERE service_key=? AND enabled=1', (service_key,)).fetchone()


def is_slot_free(jdate: str, start: int, duration: int) -> bool:
    end = start + duration
    with db() as c:
        clash = c.execute('''SELECT 1 FROM appointments
            WHERE jalali_date=? AND status='confirmed'
            AND NOT(end_minute<=? OR start_minute>=?) LIMIT 1''', (jdate, start, end)).fetchone()
    return clash is None


def clinic_settings_map() -> dict[str, str]:
    with db() as c:
        rows = c.execute('SELECT key,value FROM clinic_settings').fetchall()
    return {r['key']: r['value'] for r in rows}


def hours_for_date(jdate: str) -> tuple[bool, str, str]:
    jd = jdatetime.date(*map(int, jdate.split('/')))
    with db() as c:
        exception = c.execute('SELECT is_open,start_time,end_time FROM hour_exceptions WHERE jalali_date=?', (jdate,)).fetchone()
        if exception:
            return bool(exception['is_open']), exception['start_time'] or '', exception['end_time'] or ''
        row = c.execute('SELECT is_open,start_time,end_time FROM weekly_hours WHERE weekday=?', (jd.weekday(),)).fetchone()
    if not row:
        return False, '', ''
    return bool(row['is_open']), row['start_time'], row['end_time']


def available_slots(jdate: str, duration: int, limit: int = 6) -> list[int]:
    opened, start_time, end_time = hours_for_date(jdate)
    if not opened:
        return []
    start_open, end_open = time_to_minute(start_time), time_to_minute(end_time)
    results = []
    for start in range(start_open, end_open - duration + 1, 15):
        if not validate_business_hours(jdate, start, duration) and is_slot_free(jdate, start, duration):
            results.append(start)
            if len(results) >= limit:
                break
    return results


def validate_business_hours(jdate: str, start: int, duration: int) -> str | None:
    try:
        jd = jdatetime.date(*map(int, jdate.split('/')))
    except ValueError:
        return 'تاریخ معتبر نیست.'
    if jd < jalali_today():
        return 'تاریخ انتخابی گذشته است.'
    opened, start_time, end_time = hours_for_date(jdate)
    if not opened:
        return 'مطب در این روز تعطیل است.'
    end = start + duration
    if start < time_to_minute(start_time) or end > time_to_minute(end_time):
        return f'ساعت کاری مطب {start_time} تا {end_time} است.'
    if jd == jalali_today():
        now = datetime.now(TZ)
        current = now.hour * 60 + now.minute
        if start <= current:
            return 'این ساعت گذشته است. یک ساعت آینده انتخاب کن.'
    return None


def find_appointment_conflict(jdate: str, start: int, end: int, c: sqlite3.Connection | None = None):
    own = c is None
    conn = c or db()
    try:
        if DATABASE_URL and c is not None:
            c.execute('SELECT pg_advisory_xact_lock(hashtext(?))', (jdate,))
        return conn.execute('''SELECT id FROM appointments WHERE jalali_date=? AND status='confirmed'
            AND NOT(end_minute<=? OR start_minute>=?) LIMIT 1''', (jdate, start, end)).fetchone()
    finally:
        if own:
            conn.close()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    buttons = [[InlineKeyboardButton('می‌پذیرم و ادامه می‌دهم', callback_data='consent_yes'),
                InlineKeyboardButton('لغو', callback_data='consent_no')]]
    await update.message.reply_text(
        'سلام. به پذیرش دندان‌پزشکی Time Book خوش آمدی.\n\n'
        'این ربات فقط برای ثبت و مدیریت نوبت دندان‌پزشکی است و تشخیص یا توصیه درمانی نمی‌دهد. '
        'در این نسخه، شرح درخواست با قواعد محلی دسته‌بندی می‌شود و به سرویس هوش مصنوعی خارجی ارسال نمی‌شود. '
        'با این حال برای آزمایش فقط اطلاعات ساختگی وارد کن. '
        'با ادامه، با ثبت نام، شماره تماس و درخواست برای پیگیری موافقت می‌کنی؟',
        reply_markup=InlineKeyboardMarkup(buttons))
    return CONSENT


async def consent_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == 'consent_no':
        await q.edit_message_text('درخواست ثبت نشد. هر زمان خواستی می‌توانی /start را بزنی.')
        return ConversationHandler.END
    await q.edit_message_text('لطفاً نام و نام خانوادگی خود را وارد کن:')
    return NAME


async def receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = (update.message.text or '').strip()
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
        phone = (update.message.text or '').strip()
        digits = ''.join(ch for ch in phone if ch.isdigit())
        if not 8 <= len(digits) <= 15:
            await update.message.reply_text('شماره واردشده معتبر به نظر نمی‌رسد. دوباره وارد کن:')
            return PHONE
    context.user_data['phone'] = phone
    await update.message.reply_text('در یک پیام کوتاه بگو برای چه خدمت دندان‌پزشکی نوبت می‌خواهی:',
        reply_markup=ReplyKeyboardRemove())
    return DESCRIPTION


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    description = (update.message.text or '').strip()
    if not 5 <= len(description) <= 1200:
        await update.message.reply_text('شرح درخواست باید بین ۵ تا ۱۲۰۰ نویسه باشد. دوباره بنویس:')
        return DESCRIPTION
    try:
        result = classify_dental_request(description)
    except Exception:
        log.exception('Local dental classification failed')
        await update.message.reply_text('در دسته‌بندی درخواست خطایی رخ داد. دوباره تلاش کن.')
        return DESCRIPTION
    if not result['in_scope']:
        context.user_data.clear()
        await update.message.reply_text('این ربات فقط درخواست‌های مربوط به دندان‌پزشکی را می‌پذیرد. درخواستت ثبت نشد.', reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END
    service = get_service(result['service_key'])
    if not service:
        await update.message.reply_text('این خدمت فعلاً در فهرست پذیرش فعال نیست. با پذیرش تماس بگیر.')
        return ConversationHandler.END
    context.user_data['description'] = description
    context.user_data['service_key'] = service['service_key']
    context.user_data['service_title'] = service['title']
    context.user_data['duration'] = service['duration_min']
    today = jalali_today()
    await update.message.reply_text(
        f'درخواستت در دسته «{service["title"]}» قرار گرفت. مدت پیش‌فرض این خدمت {service["duration_min"]} دقیقه است.\n\n'
        f'حالا تاریخ و ساعت دلخواهت را به شکل زیر بفرست:\n{today.year:04d}/{today.month:02d}/{today.day:02d} 15:00\n\n'
        'تاریخ باید شمسی و ساعت ۲۴ ساعته باشد. زمان نوبت را سامانه با تقویم مطب بررسی می‌کند.')
    return APPOINTMENT_DATETIME


async def receive_appointment_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or '').strip()
    parsed = parse_requested_datetime(raw)
    if not parsed:
        await update.message.reply_text('فرمت تاریخ و ساعت درست نیست. نمونه: ۱۴۰۵/۰۹/۲۲ ۱۵:۰۰')
        return APPOINTMENT_DATETIME
    jdate, start = parsed
    duration = int(context.user_data['duration'])
    if start % 15 != 0:
        await update.message.reply_text('برای هماهنگی تقویم، ساعت را روی مضرب ۱۵ دقیقه انتخاب کن؛ مثل ۱۵:۰۰ یا ۱۵:۱۵.')
        return APPOINTMENT_DATETIME
    issue = validate_business_hours(jdate, start, duration)
    if issue:
        await update.message.reply_text(issue + '\nتاریخ و ساعت دیگری بفرست:')
        return APPOINTMENT_DATETIME
    if not is_slot_free(jdate, start, duration):
        options = available_slots(jdate, duration, 6)
        suggestion = '، '.join(minute_to_time(x) for x in options) if options else 'در این روز زمان آزادی پیدا نشد.'
        await update.message.reply_text(f'این بازه با یک نوبت دیگر تداخل دارد. زمان‌های آزاد پیشنهادی همان روز: {suggestion}\nیک زمان دیگر بفرست:')
        return APPOINTMENT_DATETIME
    context.user_data['jalali_date'] = jdate
    context.user_data['start_minute'] = start
    context.user_data['end_minute'] = start + duration
    await update.message.reply_text(
        f'لطفاً اطلاعات نوبت را بررسی کن:\n\nخدمت: {context.user_data["service_title"]}\n'
        f'تاریخ: {jdate}\nساعت: {minute_to_time(start)} تا {minute_to_time(start + duration)}\n\n'
        'برای ثبت نهایی تأیید کن.',
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('تأیید و ثبت نوبت', callback_data='booking_yes'),
                                            InlineKeyboardButton('لغو', callback_data='booking_no')]]))
    return CONFIRM


async def confirm_appointment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == 'booking_no':
        context.user_data.clear()
        await q.edit_message_text('ثبت نوبت لغو شد.')
        return ConversationHandler.END
    user = update.effective_user
    data = context.user_data
    jdate = data['jalali_date']
    start = int(data['start_minute'])
    end = int(data['end_minute'])
    now = datetime.now(TZ).isoformat(timespec='seconds')
    try:
        with transaction(immediate=True) as c:
            if find_appointment_conflict(jdate, start, end, c):
                raise ValueError('conflict')
            cur = c.execute('''INSERT INTO requests
                (telegram_user_id, username, full_name, phone, description, category, created_at, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'new')''',
                (user.id, user.username, data['full_name'], data['phone'], data['description'], data['service_title'], now))
            cur = c.execute('SELECT currval(pg_get_serial_sequence(\'requests\', \'id\')) AS id') if DATABASE_URL else cur
            request_id = cur.fetchone()['id'] if DATABASE_URL else cur.lastrowid
            c.execute('''INSERT INTO appointments(request_id,jalali_date,start_minute,end_minute,service_key,status,created_at)
                VALUES(?,?,?,?,?,'confirmed',?)''',
                (request_id, jdate, start, end, data['service_key'], now))
    except (ValueError, sqlite3.IntegrityError):
        await q.edit_message_text('این زمان همین الان رزرو شد و دیگر آزاد نیست. دوباره تاریخ و ساعت دیگری انتخاب کن.')
        return APPOINTMENT_DATETIME
    await q.edit_message_text(f'نوبت با موفقیت ثبت شد.\nکد پیگیری: TB-{request_id:05d}\nخدمت: {data["service_title"]}\nتاریخ: {jdate}\nساعت: {minute_to_time(start)} تا {minute_to_time(end)}')
    note = (f'نوبت جدید Time Book\nکد: TB-{request_id:05d}\nنام: {data["full_name"]}\nشماره: {data["phone"]}\n'
            f'خدمت: {data["service_title"]}\nتاریخ: {jdate}\nساعت: {minute_to_time(start)} تا {minute_to_time(end)}\n'
            f'شرح: {data["description"]}\nشناسه تلگرام: {user.id}')
    for aid in active_admin_ids():
        try:
            await context.bot.send_message(aid, note)
        except Exception:
            log.exception('Could not notify admin %s', aid)
    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text('فرایند لغو شد.', reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the caller's numeric Telegram ID for safe OWNER_ID configuration."""
    user = update.effective_user
    if not user:
        return
    await update.message.reply_text(
        f'شناسه عددی تلگرام شما:\n{user.id}\n\n'
        'اگر مالک مطب هستی، همین عدد را در متغیر OWNER_ID در تنظیمات Render قرار بده؛ '
        'سپس سرویس را Deploy مجدد کن و دوباره /admin را اجرا کن.'
    )


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text('این بخش فقط برای مدیران فعال است.')
        return
    kb = [[InlineKeyboardButton('باز کردن پنل مدیریت', web_app=WebAppInfo(url=f'{BASE_URL}/admin'))]]
    await update.message.reply_text('پنل مدیریت Time Book', reply_markup=InlineKeyboardMarkup(kb))


async def requests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text('دسترسی غیرمجاز.')
        return
    with db() as c:
        rows = c.execute('SELECT id, full_name, category, status FROM requests ORDER BY id DESC LIMIT 10').fetchall()
    if not rows:
        await update.message.reply_text('هنوز درخواستی ثبت نشده است.')
        return
    lines = ['۱۰ درخواست آخر:'] + [f"TB-{r['id']:05d} | {r['full_name']} | {r['category']} | {STATUS_FA.get(r['status'], r['status'])}" for r in rows]
    await update.message.reply_text('\n'.join(lines))


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text('دسترسی غیرمجاز.')
        return
    with db() as c:
        total = c.execute('SELECT COUNT(*) FROM requests').fetchone()[0]
        today = jalali_today()
        day_count = c.execute("SELECT COUNT(*) FROM appointments WHERE jalali_date=? AND status='confirmed'", (f'{today.year:04d}/{today.month:02d}/{today.day:02d}',)).fetchone()[0]
    await update.message.reply_text(f'آمار Time Book\nکل درخواست‌ها: {total}\nنوبت‌های امروز: {day_count}')


async def require_owner(request: web.Request):
    user = await require_admin(request)
    if not is_owner(user['id']):
        raise web.HTTPForbidden(text='فقط مالک اصلی می‌تواند مدیران را تغییر دهد.')
    return user


def validate_init_data(init_data: str):
    if not BOT_ENABLED:
        return None
    user, error = validate_telegram_init_data(init_data, BOT_TOKEN)
    if error:
        # Never log the raw initData, user payload, or bot token.
        log.warning('Mini App initData validation failed: %s', error)
    return user


def create_web_session(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8')
    body = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    signature = hmac.new(WEB_SESSION_SECRET.encode('utf-8'), body.encode('ascii'), hashlib.sha256).digest()
    sig = base64.urlsafe_b64encode(signature).decode('ascii').rstrip('=')
    return f'{body}.{sig}'


def read_web_session(request: web.Request) -> dict[str, Any] | None:
    if not WEB_SESSION_SECRET:
        return None
    token = request.cookies.get('tb_admin_session', '')
    if not token or '.' not in token or len(token) > 4096:
        return None
    body, supplied_sig = token.split('.', 1)
    expected = hmac.new(WEB_SESSION_SECRET.encode('utf-8'), body.encode('ascii', errors='ignore'), hashlib.sha256).digest()
    expected_sig = base64.urlsafe_b64encode(expected).decode('ascii').rstrip('=')
    if not hmac.compare_digest(supplied_sig, expected_sig):
        return None
    try:
        raw = base64.urlsafe_b64decode(body + '=' * (-len(body) % 4))
        payload = json.loads(raw)
        if not isinstance(payload, dict) or int(payload.get('exp', 0)) < int(time.time()):
            return None
        if not isinstance(payload.get('uid'), int) or not isinstance(payload.get('csrf'), str):
            return None
        return payload
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def set_web_session_cookie(response: web.StreamResponse, token: str, request: web.Request) -> None:
    secure = BASE_URL.startswith('https://') or request.headers.get('X-Forwarded-Proto', '').lower() == 'https'
    response.set_cookie('tb_admin_session', token, max_age=8 * 60 * 60, httponly=True,
                        secure=secure, samesite='Strict', path='/')


async def api_web_login(request: web.Request):
    if not WEB_ADMIN_EMAIL or not WEB_ADMIN_PASSWORD or not WEB_SESSION_SECRET:
        raise web.HTTPServiceUnavailable(text='ورود وب هنوز پیکربندی نشده است. تنظیمات حساب مدیر باید در سرور تکمیل شود.')
    ip = request.remote or 'unknown'
    now = time.time()
    attempts = [stamp for stamp in request.app['web_login_attempts'].get(ip, []) if now - stamp < 900]
    if len(attempts) >= 5:
        raise web.HTTPTooManyRequests(text='تلاش‌های ورود بیش از حد است. ۱۵ دقیقه دیگر دوباره تلاش کنید.')
    attempts.append(now)
    request.app['web_login_attempts'][ip] = attempts
    try:
        body = await request.json()
        email = str(body.get('email', '')).strip()
        password = str(body.get('password', ''))
    except Exception:
        raise web.HTTPBadRequest(text='اطلاعات ورود معتبر نیست.')
    if len(email) > 254 or len(password) > 1024:
        raise web.HTTPBadRequest(text='اطلاعات ورود معتبر نیست.')
    valid_email = hmac.compare_digest(email.casefold(), WEB_ADMIN_EMAIL.casefold())
    valid_password = hmac.compare_digest(password, WEB_ADMIN_PASSWORD)
    if not (valid_email and valid_password):
        raise web.HTTPUnauthorized(text='ایمیل یا رمز عبور صحیح نیست.')
    request.app['web_login_attempts'][ip] = []
    csrf = secrets.token_urlsafe(32)
    token = create_web_session({'uid': OWNER_ID, 'exp': int(now) + 8 * 60 * 60, 'csrf': csrf})
    response = web.json_response({'ok': True})
    set_web_session_cookie(response, token, request)
    return response


async def api_web_me(request: web.Request):
    session = read_web_session(request)
    if not session or not is_admin(session['uid']):
        raise web.HTTPUnauthorized(text='نشست ورود معتبر نیست.')
    return web.json_response({'ok': True, 'csrf': session['csrf']})


async def api_web_logout(request: web.Request):
    session = read_web_session(request)
    if session and not hmac.compare_digest(session['csrf'], request.headers.get('X-CSRF-Token', '')):
        raise web.HTTPForbidden(text='درخواست تأیید نشد.')
    response = web.json_response({'ok': True})
    response.del_cookie('tb_admin_session', path='/')
    return response


async def require_admin(request: web.Request):
    session = read_web_session(request)
    if session:
        if not is_admin(session['uid']):
            raise web.HTTPUnauthorized(text='این حساب در فهرست مدیران مجاز نیست.')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and not hmac.compare_digest(
            session['csrf'], request.headers.get('X-CSRF-Token', '')
        ):
            raise web.HTTPForbidden(text='درخواست تأیید نشد. صفحه را تازه‌سازی کنید.')
        return {'id': session['uid'], 'auth_method': 'web'}
    init_data = request.headers.get('X-Telegram-Init-Data', '')
    user = validate_init_data(init_data)
    if not user or not isinstance(user.get('id'), int):
        raise web.HTTPUnauthorized(text='برای ورود به پنل، از حساب مدیر وب استفاده کنید.')
    if not is_admin(user['id']):
        raise web.HTTPUnauthorized(text='این حساب تلگرام در فهرست مدیران ثبت نشده است.')
    return user


async def admin_page(request: web.Request):
    return web.FileResponse(
        os.path.join(os.path.dirname(__file__), 'admin.html'),
        headers={'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0', 'Pragma': 'no-cache'},
    )



def render_clinic_template(filename: str) -> str:
    path = os.path.join(os.path.dirname(__file__), filename)
    with open(path, 'r', encoding='utf-8') as file:
        content = file.read()
    config = clinic_settings_map()
    clinic_name = config.get('clinic_name', CLINIC_NAME)
    doctor = config.get('doctor', CLINIC_DOCTOR)
    specialty = config.get('specialty', CLINIC_SPECIALTY)
    address = config.get('address', CLINIC_ADDRESS)
    phone = config.get('phone', CLINIC_PHONE)
    description = config.get('description', CLINIC_DESCRIPTION)
    phone_tel = re.sub(r'[^0-9+]', '', phone)
    values = {
        '{{CLINIC_NAME}}': html_escape(clinic_name),
        '{{CLINIC_DOCTOR}}': html_escape(doctor),
        '{{CLINIC_SPECIALTY}}': html_escape(specialty),
        '{{CLINIC_ADDRESS}}': html_escape(address),
        '{{CLINIC_PHONE}}': html_escape(phone),
        '{{CLINIC_PHONE_TEL}}': html_escape(phone_tel),
        '{{CLINIC_HOURS}}': html_escape(CLINIC_HOURS),
        '{{CLINIC_DESCRIPTION}}': html_escape(description),
        '{{SITE_URL}}': html_escape(BASE_URL or ''),
        '{{YEAR}}': str(datetime.now(TZ).year),
    }
    for key, value in values.items():
        content = content.replace(key, value)
    return content


async def home_page(request: web.Request):
    return web.Response(text=render_clinic_template('index.html'), content_type='text/html',
                        headers={'Cache-Control': 'public, max-age=60'} )


async def robots_page(request: web.Request):
    path = os.path.join(os.path.dirname(__file__), 'robots.txt')
    with open(path, 'r', encoding='utf-8') as file:
        return web.Response(text=file.read(), content_type='text/plain')


async def sitemap_page(request: web.Request):
    path = os.path.join(os.path.dirname(__file__), 'sitemap.xml')
    with open(path, 'r', encoding='utf-8') as file:
        return web.Response(text=file.read(), content_type='application/xml')


async def booking_page(request: web.Request):
    return web.Response(text=render_clinic_template('booking.html'), content_type='text/html',
                        headers={'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0', 'Pragma': 'no-cache'})


async def api_public_services(request: web.Request):
    with db() as c:
        rows = c.execute(
            'SELECT service_key,title,duration_min FROM services WHERE enabled=1 ORDER BY title'
        ).fetchall()
    return web.json_response({'items': [dict(r) for r in rows]}, headers={'Cache-Control': 'public, max-age=60'})


async def api_public_slots(request: web.Request):
    service_key = request.query.get('service', '').strip()
    raw_date = normalize_digits(request.query.get('date', '').strip())
    if not re.fullmatch(r'14\d{2}/\d{2}/\d{2}', raw_date):
        raise web.HTTPBadRequest(text='تاریخ را به شکل ۱۴۰۵/۰۹/۲۲ وارد کن.')
    try:
        jd = jdatetime.date(*map(int, raw_date.split('/')))
    except ValueError:
        raise web.HTTPBadRequest(text='تاریخ معتبر نیست.')
    normalized_date = f'{jd.year:04d}/{jd.month:02d}/{jd.day:02d}'
    if jd < jalali_today():
        return web.json_response({'items': [], 'message': 'تاریخ انتخابی گذشته است.'})

    # One database connection for service, calendar and bookings.
    with db() as c:
        service = c.execute(
            'SELECT duration_min FROM services WHERE service_key=? AND enabled=1',
            (service_key,),
        ).fetchone()
        if not service:
            raise web.HTTPBadRequest(text='خدمت انتخاب‌شده معتبر نیست.')
        exception = c.execute(
            'SELECT is_open,start_time,end_time FROM hour_exceptions WHERE jalali_date=?',
            (normalized_date,),
        ).fetchone()
        if exception:
            opened = bool(exception['is_open'])
            start_time = exception['start_time'] or ''
            end_time = exception['end_time'] or ''
        else:
            weekly = c.execute(
                'SELECT is_open,start_time,end_time FROM weekly_hours WHERE weekday=?',
                (jd.weekday(),),
            ).fetchone()
            opened = bool(weekly and weekly['is_open'])
            start_time = weekly['start_time'] if weekly else ''
            end_time = weekly['end_time'] if weekly else ''
        booked = c.execute(
            "SELECT start_minute,end_minute FROM appointments WHERE jalali_date=? AND status='confirmed'",
            (normalized_date,),
        ).fetchall()

    if not opened:
        return web.json_response({'items': [], 'message': 'مطب در این روز تعطیل است.'})
    duration = int(service['duration_min'])
    try:
        open_min, close_min = time_to_minute(start_time), time_to_minute(end_time)
    except ValueError:
        log.error('Invalid opening hours for Jalali date %s', normalized_date)
        return web.json_response({'items': [], 'message': 'ساعات کاری این روز معتبر نیست.'}, status=503)
    busy = [(int(x['start_minute']), int(x['end_minute'])) for x in booked]
    now = datetime.now(TZ)
    now_min = now.hour * 60 + now.minute if jd == jalali_today() else -1
    slots = []
    for slot_start in range(open_min, close_min - duration + 1, 15):
        slot_end = slot_start + duration
        if jd == jalali_today() and slot_start <= now_min:
            continue
        if any(not (busy_end <= slot_start or busy_start >= slot_end) for busy_start, busy_end in busy):
            continue
        slots.append(minute_to_time(slot_start))
    return web.json_response({'items': slots}, headers={'Cache-Control': 'no-store'})


async def api_public_booking(request: web.Request):
    now_epoch = time.time()
    ip = request.remote or 'unknown'
    attempts = request.app['public_booking_attempts']
    recent = [t for t in attempts.get(ip, []) if now_epoch - t < 3600]
    if len(recent) >= 5:
        raise web.HTTPTooManyRequests(text='تعداد درخواست‌ها زیاد است. یک ساعت دیگر دوباره تلاش کن.')
    recent.append(now_epoch)
    attempts[ip] = recent

    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text='اطلاعات ارسالی معتبر نیست.')
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='ساختار اطلاعات ارسالی معتبر نیست.')
    if body.get('website', '').strip():
        return web.json_response({'ok': True})
    if body.get('consent') is not True:
        raise web.HTTPBadRequest(text='برای ثبت نوبت باید با شرایط ثبت اطلاعات موافقت کنی.')

    full_name = str(body.get('full_name', '')).strip()
    phone = normalize_digits(str(body.get('phone', '')).strip())
    digits = ''.join(ch for ch in phone if ch.isdigit())
    description = str(body.get('description', '')).strip()
    service_key = str(body.get('service_key', '')).strip()
    raw_date = normalize_digits(str(body.get('jalali_date', '')).strip())
    raw_time = normalize_digits(str(body.get('start_time', '')).strip())

    if not 3 <= len(full_name) <= 100:
        raise web.HTTPBadRequest(text='نام باید بین ۳ تا ۱۰۰ نویسه باشد.')
    if not 8 <= len(digits) <= 15:
        raise web.HTTPBadRequest(text='شماره تماس معتبر نیست.')
    if len(description) > 300:
        raise web.HTTPBadRequest(text='توضیحات حداکثر ۳۰۰ نویسه باشد.')
    service = get_service(service_key)
    if not service:
        raise web.HTTPBadRequest(text='خدمت انتخاب‌شده معتبر نیست.')
    if not re.fullmatch(r'14\d{2}/\d{2}/\d{2}', raw_date):
        raise web.HTTPBadRequest(text='تاریخ شمسی معتبر نیست.')
    try:
        jd = jdatetime.date(*map(int, raw_date.split('/')))
        start = time_to_minute(raw_time)
    except ValueError:
        raise web.HTTPBadRequest(text='تاریخ یا ساعت معتبر نیست.')
    jdate = f'{jd.year:04d}/{jd.month:02d}/{jd.day:02d}'
    duration = int(service['duration_min'])
    if start % 15:
        raise web.HTTPBadRequest(text='ساعت باید روی فاصله‌های ۱۵ دقیقه‌ای باشد.')
    issue = validate_business_hours(jdate, start, duration)
    if issue:
        raise web.HTTPBadRequest(text=issue)

    now = datetime.now(TZ).isoformat(timespec='seconds')
    note = description or 'ثبت نوبت از طریق وب'
    try:
        with transaction(immediate=True) as c:
            if find_appointment_conflict(jdate, start, start + duration, c):
                raise ValueError('conflict')
            upload_token = secrets.token_urlsafe(32)
            upload_token_hash = hashlib.sha256(upload_token.encode('utf-8')).hexdigest()
            cur = c.execute(
                '''INSERT INTO requests
                (telegram_user_id, username, full_name, phone, description, category, created_at, status, upload_token_hash)
                VALUES (0, NULL, ?, ?, ?, ?, ?, 'new', ?)''',
                (full_name, phone, note, service['title'], now, upload_token_hash),
            )
            cur = c.execute('SELECT currval(pg_get_serial_sequence(\'requests\', \'id\')) AS id') if DATABASE_URL else cur
            request_id = cur.fetchone()['id'] if DATABASE_URL else cur.lastrowid
            c.execute(
                '''INSERT INTO appointments
                (request_id,jalali_date,start_minute,end_minute,service_key,status,created_at)
                VALUES(?,?,?,?,?,'confirmed',?)''',
                (request_id, jdate, start, start + duration, service_key, now),
            )
    except (ValueError, sqlite3.IntegrityError):
        raise web.HTTPConflict(text='این ساعت همین الان رزرو شد. زمان دیگری انتخاب کن.')

    message = (
        f'نوبت جدید از وب Time Book\nکد: TB-{request_id:05d}\n'
        f'نام: {full_name}\nشماره: {phone}\nخدمت: {service["title"]}\n'
        f'تاریخ: {jdate}\nساعت: {minute_to_time(start)} تا {minute_to_time(start + duration)}'
    )
    telegram_app = request.app.get('telegram')
    if telegram_app:
        for admin_id in active_admin_ids():
            try:
                await telegram_app.bot.send_message(admin_id, message)
            except Exception:
                log.exception('Could not notify admin %s about web booking', admin_id)

    return web.json_response({
        'ok': True, 'code': f'TB-{request_id:05d}', 'service': service['title'],
        'date': jdate, 'start_time': minute_to_time(start),
        'end_time': minute_to_time(start + duration), 'upload_token': upload_token,
    }, status=201)



async def api_public_uploads(request: web.Request):
    reader = await request.multipart()
    upload_token = ''
    uploads = []
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == 'upload_token':
            upload_token = (await part.text()).strip()
        elif part.name == 'files':
            filename = os.path.basename(part.filename or 'attachment')
            content_type = (part.headers.get('Content-Type') or '').lower()
            data = await part.read(decode=False)
            if not data:
                continue
            if len(data) > 8 * 1024 * 1024:
                raise web.HTTPRequestEntityTooLarge(max_size=8 * 1024 * 1024, actual_size=len(data))
            allowed = {'.pdf': 'application/pdf', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}
            extension = os.path.splitext(filename)[1].lower()
            if extension not in allowed or content_type not in (allowed[extension], 'application/octet-stream'):
                raise web.HTTPBadRequest(text='فقط فایل PDF یا تصویر JPG و PNG پذیرفته می‌شود.')
            uploads.append((filename[:180], allowed[extension], data))
            if len(uploads) > 5:
                raise web.HTTPBadRequest(text='حداکثر ۵ فایل می‌توانی بارگذاری کنی.')
    if not upload_token or not uploads:
        raise web.HTTPBadRequest(text='توکن بارگذاری یا فایل معتبر نیست.')
    token_hash = hashlib.sha256(upload_token.encode('utf-8')).hexdigest()
    now = datetime.now(TZ).isoformat(timespec='seconds')
    with transaction(immediate=True) as c:
        row = c.execute('SELECT id FROM requests WHERE upload_token_hash=?', (token_hash,)).fetchone()
        if not row:
            raise web.HTTPUnauthorized(text='مجوز بارگذاری معتبر نیست.')
        for filename, content_type, data in uploads:
            c.execute('''INSERT INTO booking_files(request_id,filename,content_type,file_data,uploaded_at)
                VALUES(?,?,?,?,?)''', (row['id'], filename, content_type, data, now))
    return web.json_response({'ok': True, 'uploaded': len(uploads)})


def require_sync_access(request: web.Request):
    supplied = request.headers.get('Authorization', '')
    expected = f'Bearer {SYNC_API_TOKEN}' if SYNC_API_TOKEN else ''
    if not expected or not hmac.compare_digest(supplied, expected):
        raise web.HTTPUnauthorized(text='مجوز همگام‌سازی معتبر نیست.')


async def api_sync_export(request: web.Request):
    require_sync_access(request)
    with db() as c:
        requests_rows = c.execute('SELECT * FROM requests ORDER BY id').fetchall()
        appointment_rows = c.execute('SELECT * FROM appointments ORDER BY id').fetchall()
        service_rows = c.execute('SELECT * FROM services ORDER BY service_key').fetchall()
        file_rows = c.execute('SELECT id,request_id,filename,content_type,uploaded_at FROM booking_files ORDER BY id').fetchall()
    return web.json_response({
        'exported_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'requests': [dict(row) for row in requests_rows],
        'appointments': [dict(row) for row in appointment_rows],
        'services': [dict(row) for row in service_rows],
        'files': [dict(row) for row in file_rows],
    })


async def api_sync_file(request: web.Request):
    require_sync_access(request)
    try:
        file_id = int(request.match_info['fid'])
    except ValueError:
        raise web.HTTPBadRequest(text='شناسه فایل معتبر نیست.')
    with db() as c:
        row = c.execute('SELECT filename,content_type,file_data FROM booking_files WHERE id=?', (file_id,)).fetchone()
    if not row:
        raise web.HTTPNotFound(text='فایل پیدا نشد.')
    return web.Response(
        body=bytes(row['file_data']),
        content_type=row['content_type'],
        headers={'Content-Disposition': f'attachment; filename="{row["filename"]}"',
                 'Cache-Control': 'no-store'},
    )


async def api_admins(request: web.Request):
    user = await require_admin(request)
    with db() as c:
        rows = c.execute("SELECT user_id, role, added_at FROM admins ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, added_at").fetchall()
    return web.json_response({'items': [dict(r) for r in rows], 'can_manage': is_owner(user['id'])})


async def api_add_admin(request: web.Request):
    actor = await require_owner(request)
    try:
        body = await request.json()
        target = int(str(body.get('user_id', '')).strip())
    except Exception:
        raise web.HTTPBadRequest(text='شناسه عددی معتبر وارد کن.')
    if target < 10000 or target > 999999999999999:
        raise web.HTTPBadRequest(text='شناسه عددی معتبر وارد کن.')
    if target == OWNER_ID:
        raise web.HTTPConflict(text='این شناسه از قبل مالک اصلی است.')
    now = datetime.now(TZ).isoformat(timespec='seconds')
    with transaction(immediate=True) as c:
        if c.execute('SELECT 1 FROM admins WHERE user_id=?', (target,)).fetchone():
            raise web.HTTPConflict(text='این کاربر از قبل مدیر است.')
        c.execute("INSERT INTO admins(user_id, role, added_at, added_by) VALUES(?, 'admin', ?, ?)", (target, now, actor['id']))
        c.execute('INSERT INTO admin_audit(actor_id,target_id,action,created_at) VALUES(?,?,?,?)', (actor['id'], target, 'add', now))
    return web.json_response({'ok': True, 'user_id': target})


async def api_remove_admin(request: web.Request):
    actor = await require_owner(request)
    try:
        target = int(request.match_info['uid'])
    except ValueError:
        raise web.HTTPBadRequest(text='شناسه نامعتبر است.')
    if target == OWNER_ID:
        raise web.HTTPForbidden(text='مالک اصلی قابل حذف نیست.')
    now = datetime.now(TZ).isoformat(timespec='seconds')
    with transaction(immediate=True) as c:
        row = c.execute('SELECT role FROM admins WHERE user_id=?', (target,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text='این مدیر پیدا نشد.')
        if row['role'] == 'owner':
            raise web.HTTPForbidden(text='مالک اصلی قابل حذف نیست.')
        c.execute('DELETE FROM admins WHERE user_id=?', (target,))
        c.execute('INSERT INTO admin_audit(actor_id,target_id,action,created_at) VALUES(?,?,?,?)', (actor['id'], target, 'remove', now))
    return web.json_response({'ok': True, 'user_id': target})


async def api_stats(request: web.Request):
    await require_admin(request)
    with db() as c:
        total = c.execute('SELECT COUNT(*) FROM requests').fetchone()[0]
        counts = {s: c.execute('SELECT COUNT(*) FROM requests WHERE status=?', (s,)).fetchone()[0] for s in VALID_STATUSES}
        appt_total = c.execute("SELECT COUNT(*) FROM appointments WHERE status='confirmed'").fetchone()[0]
        today = jalali_today()
        today_s = f'{today.year:04d}/{today.month:02d}/{today.day:02d}'
        today_count = c.execute("SELECT COUNT(*) FROM appointments WHERE status='confirmed' AND jalali_date=?", (today_s,)).fetchone()[0]
    return web.json_response({'total': total, 'counts': counts, 'appointments': appt_total, 'today_appointments': today_count})


async def api_requests(request: web.Request):
    await require_admin(request)
    q = request.query.get('q', '').strip()[:100]
    status = request.query.get('status', '').strip()
    sql = 'SELECT * FROM requests WHERE 1=1'
    args: list[Any] = []
    if q:
        sql += ' AND (CAST(id AS TEXT) LIKE ? OR full_name LIKE ? OR phone LIKE ? OR category LIKE ?)'
        args.extend([f'%{q}%'] * 4)
    if status in VALID_STATUSES:
        sql += ' AND status=?'
        args.append(status)
    sql += ' ORDER BY id DESC LIMIT 100'
    with db() as c:
        rows = c.execute(sql, args).fetchall()
    return web.json_response({'items': [dict(r) for r in rows], 'statuses': STATUS_FA})


async def api_update_status(request: web.Request):
    await require_admin(request)
    try:
        rid = int(request.match_info['rid'])
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text='درخواست نامعتبر')
    status = body.get('status')
    if status not in VALID_STATUSES:
        raise web.HTTPBadRequest(text='وضعیت نامعتبر')
    with transaction(immediate=True) as c:
        cur = c.execute('UPDATE requests SET status=? WHERE id=?', (status, rid))
        if cur.rowcount == 0:
            raise web.HTTPNotFound(text='درخواست پیدا نشد')
        if status == 'cancelled':
            c.execute("UPDATE appointments SET status='cancelled' WHERE request_id=? AND status='confirmed'", (rid,))
    return web.json_response({'ok': True})


async def api_appointments(request: web.Request):
    await require_admin(request)
    date = request.query.get('date', '').strip()
    with db() as c:
        if date:
            rows = c.execute('''SELECT a.*, r.full_name, r.phone, r.description, r.id AS request_code, s.title AS service_title
                FROM appointments a JOIN requests r ON r.id=a.request_id
                LEFT JOIN services s ON s.service_key=a.service_key
                WHERE a.jalali_date=? ORDER BY a.start_minute LIMIT 200''', (date,)).fetchall()
        else:
            rows = c.execute('''SELECT a.*, r.full_name, r.phone, r.description, r.id AS request_code, s.title AS service_title
                FROM appointments a JOIN requests r ON r.id=a.request_id
                LEFT JOIN services s ON s.service_key=a.service_key
                WHERE a.status='confirmed' ORDER BY a.jalali_date, a.start_minute LIMIT 200''').fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item['start_time'] = minute_to_time(item['start_minute'])
        item['end_time'] = minute_to_time(item['end_minute'])
        items.append(item)
    return web.json_response({'items': items})


async def api_cancel_appointment(request: web.Request):
    await require_admin(request)
    try:
        aid = int(request.match_info['aid'])
    except ValueError:
        raise web.HTTPBadRequest(text='شناسه نوبت نامعتبر است.')
    with transaction(immediate=True) as c:
        row = c.execute("SELECT request_id FROM appointments WHERE id=? AND status='confirmed'", (aid,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text='نوبت فعال پیدا نشد.')
        c.execute("UPDATE appointments SET status='cancelled' WHERE id=?", (aid,))
        c.execute("UPDATE requests SET status='cancelled' WHERE id=?", (row['request_id'],))
    return web.json_response({'ok': True})


async def api_services(request: web.Request):
    await require_admin(request)
    with db() as c:
        rows = c.execute('SELECT service_key,title,duration_min,enabled FROM services ORDER BY title').fetchall()
    return web.json_response({'items': [dict(r) for r in rows]})


async def api_clinic_settings(request: web.Request):
    await require_admin(request)
    with db() as c:
        settings = {r['key']: r['value'] for r in c.execute('SELECT key,value FROM clinic_settings').fetchall()}
        hours = [dict(r) for r in c.execute('SELECT weekday,is_open,start_time,end_time FROM weekly_hours ORDER BY weekday').fetchall()]
        exceptions = [dict(r) for r in c.execute('SELECT jalali_date,is_open,start_time,end_time,note FROM hour_exceptions ORDER BY jalali_date DESC LIMIT 90').fetchall()]
    return web.json_response({'settings': settings, 'weekly_hours': hours, 'exceptions': exceptions})



async def api_public_ai_chat(request: web.Request):
    if request.content_length and request.content_length > 16000:
        raise web.HTTPRequestEntityTooLarge(max_size=16000, actual_size=request.content_length)
    if not AI_ENABLED:
        raise web.HTTPServiceUnavailable(text='دستیار هوشمند هنوز پیکربندی نشده است.')
    ip = request.remote or 'unknown'
    now = time.time()
    attempts = [stamp for stamp in request.app['public_ai_attempts'].get(ip, []) if now - stamp < 600]
    if len(attempts) >= 12:
        raise web.HTTPTooManyRequests(text='تعداد پیام‌ها زیاد است. چند دقیقه بعد دوباره تلاش کنید.')
    attempts.append(now)
    request.app['public_ai_attempts'][ip] = attempts
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text='پیام معتبر نیست.')
    message = str(body.get('message') or '').strip()
    if not message or len(message) > 1000:
        raise web.HTTPBadRequest(text='پیام باید بین ۱ تا ۱۰۰۰ نویسه باشد.')
    raw_history = body.get('history', [])
    history = []
    if isinstance(raw_history, list):
        for item in raw_history[-6:]:
            if not isinstance(item, dict) or item.get('role') not in ('user', 'assistant'):
                continue
            content = str(item.get('content') or '').strip()
            if content and len(content) <= 1000:
                history.append({'role': item['role'], 'content': content})
    with db() as c:
        clinic = {r['key']: r['value'] for r in c.execute('SELECT key,value FROM clinic_settings').fetchall()}
        knowledge = [dict(r) for r in c.execute(
            'SELECT title,category,content FROM knowledge_entries WHERE enabled=1 ORDER BY category,title'
        ).fetchall()]
        services = [dict(r) for r in c.execute(
            'SELECT title,duration_min FROM services WHERE enabled=1 ORDER BY title'
        ).fetchall()]
        hours = [dict(r) for r in c.execute(
            'SELECT weekday,is_open,start_time,end_time FROM weekly_hours ORDER BY weekday'
        ).fetchall()]
    try:
        answer = await generate_ai_reply(message, history, clinic, knowledge, services, hours)
    except AIUnavailable:
        raise web.HTTPServiceUnavailable(text='سرویس پاسخ‌گویی موقتاً در دسترس نیست.')
    except Exception:
        log.exception('AI chat request failed')
        raise web.HTTPBadGateway(text='در دریافت پاسخ خطایی رخ داد. با مطب تماس بگیرید.')
    return web.json_response({'answer': answer}, headers={'Cache-Control': 'no-store'})


async def api_public_clinic(request: web.Request):
    with db() as c:
        settings = {r['key']: r['value'] for r in c.execute('SELECT key,value FROM clinic_settings').fetchall()}
        hours = [dict(r) for r in c.execute('SELECT weekday,is_open,start_time,end_time FROM weekly_hours ORDER BY weekday').fetchall()]
    return web.json_response({'settings': settings, 'weekly_hours': hours}, headers={'Cache-Control': 'public, max-age=60'})


async def api_update_clinic_settings(request: web.Request):
    await require_admin(request)
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text='اطلاعات مطب معتبر نیست.')
    allowed = {'clinic_name': 120, 'doctor': 120, 'specialty': 120, 'address': 300, 'phone': 40, 'description': 1000}
    now = datetime.now(TZ).isoformat(timespec='seconds')
    with transaction(immediate=True) as c:
        for key, max_len in allowed.items():
            if key in body:
                value = str(body[key] or '').strip()
                if len(value) > max_len:
                    raise web.HTTPBadRequest(text='طول یکی از فیلدها بیش از حد مجاز است.')
                c.execute('INSERT INTO clinic_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))
        c.execute('INSERT INTO app_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', ('clinic_settings_updated_at', now))
    return web.json_response({'ok': True})



async def api_admin_knowledge(request: web.Request):
    await require_admin(request)
    if request.method == 'GET':
        with db() as c:
            rows = c.execute(
                'SELECT id,title,category,content,enabled,updated_at FROM knowledge_entries ORDER BY updated_at DESC'
            ).fetchall()
        return web.json_response({'items': [dict(r) for r in rows]})
    try:
        body = await request.json()
        title = str(body.get('title') or '').strip()
        category = str(body.get('category') or 'عمومی').strip()
        content = str(body.get('content') or '').strip()
        enabled = 1 if body.get('enabled', True) else 0
        entry_id = str(body.get('id') or '').strip()
    except Exception:
        raise web.HTTPBadRequest(text='اطلاعات دانش معتبر نیست.')
    if not title or len(title) > 120 or not category or len(category) > 50 or not content or len(content) > 6000:
        raise web.HTTPBadRequest(text='عنوان، دسته یا متن دانش معتبر نیست.')
    now = datetime.now(TZ).isoformat(timespec='seconds')
    with transaction(immediate=True) as c:
        if entry_id:
            existing = c.execute('SELECT id FROM knowledge_entries WHERE id=?', (entry_id,)).fetchone()
            if not existing:
                raise web.HTTPNotFound(text='مورد دانش پیدا نشد.')
            c.execute(
                'UPDATE knowledge_entries SET title=?,category=?,content=?,enabled=?,updated_at=? WHERE id=?',
                (title, category, content, enabled, now, entry_id)
            )
        else:
            entry_id = secrets.token_hex(12)
            c.execute(
                'INSERT INTO knowledge_entries(id,title,category,content,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                (entry_id, title, category, content, enabled, now, now)
            )
    return web.json_response({'ok': True, 'id': entry_id})


async def api_delete_knowledge(request: web.Request):
    await require_admin(request)
    entry_id = request.match_info['kid']
    with transaction(immediate=True) as c:
        cur = c.execute('DELETE FROM knowledge_entries WHERE id=?', (entry_id,))
        if cur.rowcount == 0:
            raise web.HTTPNotFound(text='مورد دانش پیدا نشد.')
    return web.json_response({'ok': True})


async def ai_consent_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    if query.data == 'ai_consent_yes':
        context.user_data['ai_privacy_consent'] = True
        await query.edit_message_text(
            'موافقت شما ثبت شد. برای حفظ حریم خصوصی، اطلاعات شخصی یا جزئیات پزشکی نفرستید. حالا پرسش عمومی خود را دوباره ارسال کنید.'
        )
    else:
        context.user_data['ai_privacy_consent'] = False
        context.user_data.pop('ai_history', None)
        await query.edit_message_text('درخواست شما ثبت شد. پیام‌ها برای دستیار هوشمند ارسال نمی‌شوند.')


async def ai_faq_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_message or not update.effective_user or not update.effective_message.text:
        return
    if not AI_ENABLED:
        await update.effective_message.reply_text('دستیار هوشمند هنوز فعال نشده است. برای راهنمایی با مطب تماس بگیرید.')
        return
    if context.user_data.get('ai_privacy_consent') is not True:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton('موافقم', callback_data='ai_consent_yes'),
            InlineKeyboardButton('موافق نیستم', callback_data='ai_consent_no'),
        ]])
        await update.effective_message.reply_text(
            'برای پاسخ‌گویی، متن پیام شما به سرویس هوش مصنوعی OpenAI ارسال می‌شود. '
            'لطفاً اطلاعات شخصی، شماره تماس یا جزئیات پزشکی ارسال نکنید. آیا موافقید؟',
            reply_markup=keyboard
        )
        return
    message = update.effective_message.text.strip()
    if not message or len(message) > 1000:
        await update.effective_message.reply_text('لطفاً پیام کوتاه‌تری بفرستید.')
        return
    now = time.time()
    attempts = [stamp for stamp in context.user_data.get('ai_attempts', []) if now - stamp < 600]
    if len(attempts) >= 12:
        await update.effective_message.reply_text('تعداد پیام‌ها زیاد است. چند دقیقه بعد دوباره تلاش کنید.')
        return
    attempts.append(now)
    context.user_data['ai_attempts'] = attempts
    history = context.user_data.get('ai_history', [])
    with db() as c:
        clinic = {r['key']: r['value'] for r in c.execute('SELECT key,value FROM clinic_settings').fetchall()}
        knowledge = [dict(r) for r in c.execute(
            'SELECT title,category,content FROM knowledge_entries WHERE enabled=1 ORDER BY category,title'
        ).fetchall()]
        services = [dict(r) for r in c.execute(
            'SELECT title,duration_min FROM services WHERE enabled=1 ORDER BY title'
        ).fetchall()]
        hours = [dict(r) for r in c.execute(
            'SELECT weekday,is_open,start_time,end_time FROM weekly_hours ORDER BY weekday'
        ).fetchall()]
    try:
        answer = await generate_ai_reply(message, history, clinic, knowledge, services, hours)
    except Exception:
        log.exception('Telegram AI FAQ failed')
        await update.effective_message.reply_text('در حال حاضر امکان پاسخ‌گویی وجود ندارد. لطفاً با مطب تماس بگیرید.')
        return
    history = (history + [{'role': 'user', 'content': message}, {'role': 'assistant', 'content': answer}])[-8:]
    context.user_data['ai_history'] = history
    await update.effective_message.reply_text(answer)


async def api_update_weekly_hours(request: web.Request):
    await require_admin(request)
    try:
        body = await request.json()
        items = body.get('items')
        if not isinstance(items, list) or len(items) != 7:
            raise ValueError()
        normalized = []
        seen = set()
        for item in items:
            weekday = int(item['weekday'])
            opened = bool(item['is_open'])
            start_time = str(item.get('start_time') or '09:00')
            end_time = str(item.get('end_time') or '17:00')
            if weekday not in range(7) or weekday in seen:
                raise ValueError()
            seen.add(weekday)
            if opened and time_to_minute(end_time) <= time_to_minute(start_time):
                raise ValueError()
            normalized.append((weekday, 1 if opened else 0, start_time, end_time))
        if len(seen) != 7:
            raise ValueError()
    except Exception:
        raise web.HTTPBadRequest(text='برنامه هفتگی معتبر نیست. برای هر هفت روز ساعت صحیح وارد کن.')
    with transaction(immediate=True) as c:
        for item in normalized:
            c.execute('INSERT INTO weekly_hours(weekday,is_open,start_time,end_time) VALUES(?,?,?,?) ON CONFLICT(weekday) DO UPDATE SET is_open=excluded.is_open,start_time=excluded.start_time,end_time=excluded.end_time', item)
    return web.json_response({'ok': True})


async def api_upsert_hour_exception(request: web.Request):
    await require_admin(request)
    try:
        body = await request.json()
        jd = jdatetime.date(*map(int, normalize_digits(str(body.get('jalali_date',''))).split('/')))
        jdate = f'{jd.year:04d}/{jd.month:02d}/{jd.day:02d}'
        opened = bool(body.get('is_open'))
        start_time = str(body.get('start_time') or '09:00')
        end_time = str(body.get('end_time') or '17:00')
        note = str(body.get('note') or '').strip()[:200]
        if opened and time_to_minute(end_time) <= time_to_minute(start_time):
            raise ValueError()
    except Exception:
        raise web.HTTPBadRequest(text='تاریخ یا ساعت استثنا معتبر نیست.')
    with transaction(immediate=True) as c:
        c.execute('INSERT INTO hour_exceptions(jalali_date,is_open,start_time,end_time,note) VALUES(?,?,?,?,?) ON CONFLICT(jalali_date) DO UPDATE SET is_open=excluded.is_open,start_time=excluded.start_time,end_time=excluded.end_time,note=excluded.note', (jdate, 1 if opened else 0, start_time if opened else None, end_time if opened else None, note))
    return web.json_response({'ok': True, 'jalali_date': jdate})


async def api_delete_hour_exception(request: web.Request):
    await require_admin(request)
    jdate = normalize_digits(request.match_info['jdate'])
    with transaction(immediate=True) as c:
        cur = c.execute('DELETE FROM hour_exceptions WHERE jalali_date=?', (jdate,))
        if cur.rowcount == 0:
            raise web.HTTPNotFound(text='استثنا پیدا نشد.')
    return web.json_response({'ok': True})


async def api_create_service(request: web.Request):
    await require_admin(request)
    try:
        body = await request.json()
        title = str(body.get('title') or '').strip()
        duration = int(body.get('duration_min'))
        key = re.sub(r'[^a-z0-9_]+', '_', normalize_digits(title.lower()).replace(' ', '_')).strip('_')
        if not key:
            key = 'custom_' + secrets.token_hex(4)
        if len(title) < 2 or len(title) > 100 or not 5 <= duration <= 240:
            raise ValueError()
    except Exception:
        raise web.HTTPBadRequest(text='نام خدمت و مدت ۵ تا ۲۴۰ دقیقه معتبر نیست.')
    with transaction(immediate=True) as c:
        if c.execute('SELECT 1 FROM services WHERE service_key=?', (key,)).fetchone():
            key = key + '_' + secrets.token_hex(3)
        c.execute('INSERT INTO services(service_key,title,duration_min,enabled) VALUES(?,?,?,1)', (key, title, duration))
    return web.json_response({'ok': True, 'service_key': key}, status=201)


async def api_delete_service(request: web.Request):
    await require_admin(request)
    key = request.match_info['key']
    with transaction(immediate=True) as c:
        cur = c.execute('UPDATE services SET enabled=0 WHERE service_key=?', (key,))
        if cur.rowcount == 0:
            raise web.HTTPNotFound(text='خدمت پیدا نشد.')
    return web.json_response({'ok': True})


async def api_update_service(request: web.Request):
    await require_admin(request)
    key = request.match_info['key']
    try:
        body = await request.json()
        duration = int(body.get('duration_min'))
        title = str(body.get('title') or '').strip()
        enabled = 1 if body.get('enabled', True) else 0
    except Exception:
        raise web.HTTPBadRequest(text='اطلاعات خدمت معتبر نیست.')
    if not 5 <= duration <= 240 or (title and len(title) > 100):
        raise web.HTTPBadRequest(text='نام یا مدت خدمت معتبر نیست.')
    with transaction(immediate=True) as c:
        cur = c.execute('UPDATE services SET duration_min=?, title=CASE WHEN ?=\'\' THEN title ELSE ? END, enabled=? WHERE service_key=?', (duration, title, title, enabled, key))
        if cur.rowcount == 0:
            raise web.HTTPNotFound(text='خدمت پیدا نشد.')
    return web.json_response({'ok': True})


async def health(request: web.Request):
    # Lightweight readiness endpoint. External uptime monitors can request this URL.
    try:
        with db() as c:
            c.execute('SELECT 1').fetchone()
        return web.json_response(
            {'ok': True, 'service': 'timebook-dental', 'database': 'ok'},
            headers={'Cache-Control': 'no-store'},
        )
    except Exception:
        log.exception('Health check failed')
        return web.json_response(
            {'ok': False, 'service': 'timebook-dental', 'database': 'error'},
            status=503, headers={'Cache-Control': 'no-store'},
        )


async def telegram_webhook(request: web.Request):
    if not hmac.compare_digest(request.headers.get('X-Telegram-Bot-Api-Secret-Token', ''), WEBHOOK_SECRET):
        raise web.HTTPUnauthorized()
    try:
        data = await request.json()
        update_id = int(data.get('update_id', -1))
        if update_id < 0:
            raise ValueError('missing update_id')
        received = datetime.now(TZ).isoformat(timespec='seconds')
        with transaction(immediate=True) as c:
            cur = c.execute('INSERT OR IGNORE INTO telegram_updates(update_id,received_at) VALUES(?,?)', (update_id, received))
            c.execute('DELETE FROM telegram_updates WHERE received_at < ?', ((datetime.now(TZ) - timedelta(days=7)).isoformat(timespec='seconds'),))
        if cur.rowcount:
            update = Update.de_json(data, request.app['telegram'].bot)
            await request.app['telegram'].update_queue.put(update)
    except Exception:
        log.exception('Invalid Telegram update')
        raise web.HTTPBadRequest()
    return web.Response(text='ok')


async def main():
    init_db()
    application = None
    if BOT_ENABLED:
        application = Application.builder().token(BOT_TOKEN).concurrent_updates(False).build()
        conversation = ConversationHandler(
            entry_points=[CommandHandler('start', start)],
            states={
                CONSENT: [CallbackQueryHandler(consent_choice, pattern=r'^consent_(yes|no)$')],
                NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_name)],
                PHONE: [MessageHandler(filters.CONTACT, receive_phone), MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone)],
                DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description)],
                APPOINTMENT_DATETIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_appointment_datetime)],
                CONFIRM: [CallbackQueryHandler(confirm_appointment, pattern=r'^booking_(yes|no)$')],
            },
            fallbacks=[CommandHandler('cancel', cancel)], allow_reentry=True, per_chat=True, per_user=True)
        application.add_handler(CommandHandler(['myid', 'id'], myid), group=-1)
        application.add_handler(CallbackQueryHandler(ai_consent_callback, pattern=r'^ai_consent_(yes|no)
        application.add_handler(CommandHandler('admin', admin), group=-1)
        application.add_handler(CommandHandler('requests', requests_cmd), group=-1)
        application.add_handler(CommandHandler('stats', stats_cmd), group=-1)
        application.add_handler(conversation, group=0)
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ai_faq_message), group=0)
        await application.initialize()
        try:
            await application.bot.set_my_commands([BotCommand('start', 'شروع ثبت درخواست و نوبت')])
        except Exception:
            log.exception('Could not register Telegram command menu; handlers remain active')
        await application.start()
        await application.bot.set_webhook(url=f'{BASE_URL}/{WEBHOOK_PATH}', secret_token=WEBHOOK_SECRET,
                                          allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)

    app = web.Application(client_max_size=45 * 1024 * 1024)
    app['telegram'] = application
    app['public_booking_attempts'] = {}
    app['public_ai_attempts'] = {}
    app['web_login_attempts'] = {}
    app.router.add_get('/', home_page)
    app.router.add_get('/robots.txt', robots_page)
    app.router.add_get('/sitemap.xml', sitemap_page)
    app.router.add_get('/healthz', health)
    app.router.add_get('/readyz', health)
    if application:
        app.router.add_post(f'/{WEBHOOK_PATH}', telegram_webhook)
    app.router.add_get('/booking', booking_page)
    app.router.add_get('/api/public/services', api_public_services)
    app.router.add_get('/api/public/clinic', api_public_clinic)
    app.router.add_post('/api/public/ai-chat', api_public_ai_chat)
    app.router.add_get('/api/public/slots', api_public_slots)
    app.router.add_post('/api/public/bookings', api_public_booking)
    app.router.add_post('/api/public/bookings/files', api_public_uploads)
    app.router.add_get('/api/sync/export', api_sync_export)
    app.router.add_get('/api/sync/files/{fid}', api_sync_file)
    app.router.add_get('/admin', admin_page)
    app.router.add_post('/api/web/login', api_web_login)
    app.router.add_get('/api/web/me', api_web_me)
    app.router.add_post('/api/web/logout', api_web_logout)
    app.router.add_get('/api/admin/stats', api_stats)
    app.router.add_get('/api/admin/requests', api_requests)
    app.router.add_post('/api/admin/requests/{rid}/status', api_update_status)
    app.router.add_get('/api/admin/appointments', api_appointments)
    app.router.add_post('/api/admin/appointments/{aid}/cancel', api_cancel_appointment)
    app.router.add_get('/api/admin/services', api_services)
    app.router.add_post('/api/admin/services', api_create_service)
    app.router.add_delete('/api/admin/services/{key}', api_delete_service)
    app.router.add_get('/api/admin/knowledge', api_admin_knowledge)
    app.router.add_post('/api/admin/knowledge', api_admin_knowledge)
    app.router.add_delete('/api/admin/knowledge/{kid}', api_delete_knowledge)
    app.router.add_get('/api/admin/clinic', api_clinic_settings)
    app.router.add_post('/api/admin/clinic', api_update_clinic_settings)
    app.router.add_post('/api/admin/weekly-hours', api_update_weekly_hours)
    app.router.add_post('/api/admin/hour-exceptions', api_upsert_hour_exception)
    app.router.add_delete('/api/admin/hour-exceptions/{jdate}', api_delete_hour_exception)
    app.router.add_post('/api/admin/services/{key}', api_update_service)
    app.router.add_get('/api/admin/admins', api_admins)
    app.router.add_post('/api/admin/admins', api_add_admin)
    app.router.add_delete('/api/admin/admins/{uid}', api_remove_admin)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    mode = 'web + Telegram' if application else 'independent web'
    log.info('TimeBook %s service started on port %s', mode, PORT)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        if application:
            await application.stop()
            await application.shutdown()


if __name__ == '__main__':
    asyncio.run(main())
), group=-1)
        application.add_handler(CommandHandler('admin', admin), group=-1)
        application.add_handler(CommandHandler('requests', requests_cmd), group=-1)
        application.add_handler(CommandHandler('stats', stats_cmd), group=-1)
        application.add_handler(conversation, group=0)
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ai_faq_message), group=0)
        await application.initialize()
        try:
            await application.bot.set_my_commands([BotCommand('start', 'شروع ثبت درخواست و نوبت')])
        except Exception:
            log.exception('Could not register Telegram command menu; handlers remain active')
        await application.start()
        await application.bot.set_webhook(url=f'{BASE_URL}/{WEBHOOK_PATH}', secret_token=WEBHOOK_SECRET,
                                          allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)

    app = web.Application(client_max_size=45 * 1024 * 1024)
    app['telegram'] = application
    app['public_booking_attempts'] = {}
    app['public_ai_attempts'] = {}
    app['web_login_attempts'] = {}
    app.router.add_get('/', home_page)
    app.router.add_get('/robots.txt', robots_page)
    app.router.add_get('/sitemap.xml', sitemap_page)
    app.router.add_get('/healthz', health)
    app.router.add_get('/readyz', health)
    if application:
        app.router.add_post(f'/{WEBHOOK_PATH}', telegram_webhook)
    app.router.add_get('/booking', booking_page)
    app.router.add_get('/api/public/services', api_public_services)
    app.router.add_get('/api/public/clinic', api_public_clinic)
    app.router.add_post('/api/public/ai-chat', api_public_ai_chat)
    app.router.add_get('/api/public/slots', api_public_slots)
    app.router.add_post('/api/public/bookings', api_public_booking)
    app.router.add_post('/api/public/bookings/files', api_public_uploads)
    app.router.add_get('/api/sync/export', api_sync_export)
    app.router.add_get('/api/sync/files/{fid}', api_sync_file)
    app.router.add_get('/admin', admin_page)
    app.router.add_post('/api/web/login', api_web_login)
    app.router.add_get('/api/web/me', api_web_me)
    app.router.add_post('/api/web/logout', api_web_logout)
    app.router.add_get('/api/admin/stats', api_stats)
    app.router.add_get('/api/admin/requests', api_requests)
    app.router.add_post('/api/admin/requests/{rid}/status', api_update_status)
    app.router.add_get('/api/admin/appointments', api_appointments)
    app.router.add_post('/api/admin/appointments/{aid}/cancel', api_cancel_appointment)
    app.router.add_get('/api/admin/services', api_services)
    app.router.add_post('/api/admin/services', api_create_service)
    app.router.add_delete('/api/admin/services/{key}', api_delete_service)
    app.router.add_get('/api/admin/knowledge', api_admin_knowledge)
    app.router.add_post('/api/admin/knowledge', api_admin_knowledge)
    app.router.add_delete('/api/admin/knowledge/{kid}', api_delete_knowledge)
    app.router.add_get('/api/admin/clinic', api_clinic_settings)
    app.router.add_post('/api/admin/clinic', api_update_clinic_settings)
    app.router.add_post('/api/admin/weekly-hours', api_update_weekly_hours)
    app.router.add_post('/api/admin/hour-exceptions', api_upsert_hour_exception)
    app.router.add_delete('/api/admin/hour-exceptions/{jdate}', api_delete_hour_exception)
    app.router.add_post('/api/admin/services/{key}', api_update_service)
    app.router.add_get('/api/admin/admins', api_admins)
    app.router.add_post('/api/admin/admins', api_add_admin)
    app.router.add_delete('/api/admin/admins/{uid}', api_remove_admin)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    mode = 'web + Telegram' if application else 'independent web'
    log.info('TimeBook %s service started on port %s', mode, PORT)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        if application:
            await application.stop()
            await application.shutdown()


if __name__ == '__main__':
    asyncio.run(main())
