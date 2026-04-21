from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from datetime import datetime, timedelta
from functools import wraps
import json, os, base64, hashlib, hmac, secrets, warnings, logging
from binascii import Error as BinasciiError
from urllib.parse import urlparse

from dotenv import load_dotenv
import psycopg2
from psycopg2 import pool
from psycopg2.extras import Json

load_dotenv()

# Validate critical environment variables in production
if not os.getenv('DEBUG', 'True').lower() == 'true':
    secret_key = os.getenv('SECRET_KEY', '')
    if not secret_key or secret_key == 'ilm_nuri_v7_ultra_2025':
        warnings.warn(
            "SECURITY WARNING: SECRET_KEY is not set or using default value in production! "
            "Set a strong SECRET_KEY environment variable.",
            UserWarning
        )
    
    # Warn if using data.json in production
    if not os.getenv('DATABASE_URL'):
        warnings.warn(
            "SECURITY WARNING: Using data.json for storage in production. "
            "Consider using PostgreSQL for better security and scalability.",
            UserWarning
        )

# Configure logging
# Use StreamHandler only — compatible with Vercel serverless (no filesystem writes)
_log_handlers = [logging.StreamHandler()]
if os.getenv('DEBUG', 'False').lower() == 'true' and not os.getenv('VERCEL'):
    try:
        _log_handlers.append(logging.FileHandler('app.log'))
    except Exception:
        pass
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=_log_handlers
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'ilm_nuri_v7_ultra_2025')
app.jinja_env.globals.update(zip=zip, int=int, len=len, enumerate=enumerate)

# Unified SECRET_KEY for both Flask and API
SECRET_KEY = app.secret_key

# CSRF Protection
csrf = CSRFProtect(app)
BASE_DIR = os.path.dirname(__file__)
DATA_FILE = os.path.join(BASE_DIR, 'data.json')

if os.getenv('VERCEL'):
    import shutil
    _tmp_data = '/tmp/data.json'
    if not os.path.exists(_tmp_data) and os.path.exists(DATA_FILE):
        try:
            shutil.copy(DATA_FILE, _tmp_data)
        except Exception:
            pass
    DATA_FILE = _tmp_data

STATE_KEY = 'main'

# Rate Limiter - Brute force hujumlaridan himoya
limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=["200 per day", "50 per hour"],
    storage_uri="memory://"
)

# Secret admin path for security (makes admin URL unpredictable)
ADMIN_SECRET_PATH = os.getenv('ADMIN_SECRET_PATH', 'admin-panel-secure-2024')

# Session timeout (24 hours in seconds)
SESSION_TIMEOUT = int(os.getenv('SESSION_TIMEOUT', '86400'))

# Session security configuration
# Vercel always uses HTTPS — auto-enable secure cookies
_https_enabled = os.getenv('HTTPS_ENABLED', 'False').lower() == 'true' or bool(os.getenv('VERCEL'))
app.config['SESSION_COOKIE_SECURE'] = _https_enabled
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(seconds=SESSION_TIMEOUT)
# Database Connection Pool
db_pool = None

def init_db_pool():
    """Initialize database connection pool"""
    global db_pool
    db_url = get_database_url()
    if db_url and db_pool is None:
        try:
            db_pool = pool.SimpleConnectionPool(
                minconn=1,
                maxconn=10,
                dsn=db_url,
                sslmode=os.getenv('PGSSLMODE', 'require')
            )
            logger.info("Database connection pool initialized")
        except Exception as e:
            logger.error(f"Failed to initialize database pool: {e}")
            db_pool = None

def get_db_connection():
    """Get connection from pool or create new one"""
    global db_pool
    if db_pool:
        try:
            return db_pool.getconn()
        except Exception:
            logger.warning("Pool connection failed, creating new connection")
            db_pool = None
    return _connect_db()

def release_db_connection(conn):
    """Release connection back to pool"""
    global db_pool
    if db_pool and conn:
        try:
            db_pool.putconn(conn)
        except Exception as e:
            logger.error(f"Error releasing connection: {e}")
            try:
                conn.close()
            except Exception:
                pass

# Prevent direct access to sensitive files
@app.after_request
def prevent_sensitive_file_access(response):
    """Block direct access to sensitive files"""
    from flask import request
    sensitive_paths = ['/data.json', '/.env', '/.git', '/requirements.txt']
    if request.path in sensitive_paths:
        from flask import abort
        abort(403)
    # Security headers
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    if not os.getenv('DEBUG', 'True').lower() == 'true':
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    return response

# ══════════════════════════════════════
#  DATA HELPERS
# ══════════════════════════════════════
def _normalize_database_url(url):
    if not url:
        return None
    if url.startswith('postgres://'):
        return 'postgresql://' + url[len('postgres://'):]
    return url

def get_database_url():
    return _normalize_database_url(os.getenv('DATABASE_URL'))

def using_remote_db():
    return bool(get_database_url())

def _connect_db():
    db_url = get_database_url()
    if not db_url:
        return None
    connect_kwargs = {'dsn': db_url, 'sslmode': os.getenv('PGSSLMODE', 'require')}
    try:
        return psycopg2.connect(**connect_kwargs)
    except TypeError:
        try:
            return psycopg2.connect(db_url)
        except Exception:
            return None
    except Exception:
        return None

def _ensure_db_table(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_state (
                state_key TEXT PRIMARY KEY,
                data JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    conn.commit()

def load_data():
    if using_remote_db():
        conn = _connect_db()
        if conn is not None:
            try:
                _ensure_db_table(conn)
                with conn.cursor() as cur:
                    cur.execute('SELECT data FROM app_state WHERE state_key = %s', (STATE_KEY,))
                    row = cur.fetchone()
                    if row and row[0]:
                        data = row[0]
                        if ensure_security_state(data) or ensure_student_security_state(data) or ensure_notification_state(data) or ensure_finance_state(data):
                            cur.execute(
                                """
                                INSERT INTO app_state (state_key, data, updated_at)
                                VALUES (%s, %s, NOW())
                                ON CONFLICT (state_key) DO UPDATE
                                SET data = EXCLUDED.data, updated_at = NOW()
                                """,
                                (STATE_KEY, Json(data))
                            )
                            conn.commit()
                        return data
                    default_data = get_default_data()
                    cur.execute(
                        """
                        INSERT INTO app_state (state_key, data, updated_at)
                        VALUES (%s, %s, NOW())
                        ON CONFLICT (state_key) DO UPDATE
                        SET data = EXCLUDED.data, updated_at = NOW()
                        """,
                        (STATE_KEY, Json(default_data))
                    )
                    conn.commit()
                    return default_data
            finally:
                conn.close()

    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if ensure_security_state(data) or ensure_student_security_state(data) or ensure_notification_state(data) or ensure_finance_state(data):
            save_data(data)
        return data
    d = get_default_data()
    ensure_security_state(d)
    ensure_student_security_state(d)
    ensure_notification_state(d)
    ensure_finance_state(d)
    save_data(d)
    return d

def save_data(data):
    if using_remote_db():
        conn = _connect_db()
        try:
            _ensure_db_table(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO app_state (state_key, data, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (state_key) DO UPDATE
                    SET data = EXCLUDED.data, updated_at = NOW()
                    """,
                    (STATE_KEY, Json(data))
                )
            conn.commit()
            return
        finally:
            conn.close()

    # Set restrictive file permissions before writing (Unix-like systems)
    try:
        old_umask = os.umask(0o077)  # Owner read/write only
    except (AttributeError, OSError):
        old_umask = None
    
    try:
        with open(DATA_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logger.error(f"Failed to write DATA_FILE {DATA_FILE}: {e}")
    finally:
        if old_umask is not None:
            os.umask(old_umask)

PASSWORD_SCHEME = 'pbkdf2_sha256'
PASSWORD_ITERATIONS = 260000


def hash_password(password, *, salt=None, iterations=PASSWORD_ITERATIONS):
    """Hash password with PBKDF2-SHA256"""
    password = '' if password is None else str(password)
    
    # Password policy validation
    if len(password) < 8:
        raise ValueError("Parol kamida 8 ta belgidan iborat bo'lishi kerak")
    
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), iterations)
    return f"{PASSWORD_SCHEME}${iterations}${salt}${base64.b64encode(dk).decode('ascii')}"


def is_hashed_password(value):
    return isinstance(value, str) and value.startswith(f"{PASSWORD_SCHEME}$")




def detect_image_mime(payload: bytes):
    if not payload:
        return None
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if payload.startswith(b"GIF87a") or payload.startswith(b"GIF89a"):
        return "image/gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def uploaded_image_to_data_uri(file_storage, *, max_bytes=2 * 1024 * 1024):
    """Securely convert uploaded image to data URI with validation"""
    if not file_storage:
        return None
    
    # Get and validate filename
    filename = getattr(file_storage, 'filename', None) or getattr(file_storage, 'name', '') or ''
    if not filename.strip():
        logger.warning("File upload rejected: empty filename")
        return None
    
    # Validate file extension
    allowed_extensions = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
    file_ext = os.path.splitext(filename)[1].lower()
    if file_ext not in allowed_extensions:
        logger.warning(f"File upload rejected: invalid extension {file_ext}")
        raise ValueError(f"Faqat PNG, JPG, JPEG, WEBP yoki GIF rasmlar qabul qilinadi.")
    
    # Read payload
    payload = file_storage.read()
    try:
        file_storage.stream.seek(0)
    except Exception:
        pass
    
    if not payload:
        logger.warning("File upload rejected: empty file")
        return None
    
    # Validate file size
    if len(payload) > max_bytes:
        logger.warning(f"File upload rejected: file too large ({len(payload)} bytes)")
        raise ValueError("Rasm hajmi 2 MB dan oshmasligi kerak.")
    
    # Validate MIME type from magic bytes
    mime = detect_image_mime(payload)
    if not mime:
        logger.warning("File upload rejected: invalid file type (magic bytes mismatch)")
        raise ValueError("Faqat PNG, JPG, JPEG, WEBP yoki GIF rasmlar qabul qilinadi.")
    
    # Double-check: extension must match MIME type
    mime_to_ext = {
        'image/png': ['.png'],
        'image/jpeg': ['.jpg', '.jpeg'],
        'image/gif': ['.gif'],
        'image/webp': ['.webp']
    }
    if file_ext not in mime_to_ext.get(mime, []):
        logger.warning(f"File upload rejected: extension {file_ext} doesn't match MIME type {mime}")
        raise ValueError("Fayl turi va kengaytmasi mos kelmaydi.")
    
    logger.info(f"File upload accepted: {filename} ({mime}, {len(payload)} bytes)")
    encoded = base64.b64encode(payload).decode('ascii')
    return f"data:{mime};base64,{encoded}"


def teacher_avatar_or_initial(teacher):
    if not teacher:
        return ''
    return teacher.get('photo') or teacher.get('icon') or (teacher.get('name', 'U')[:1].upper())


def parse_money(value, default=0):
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    digits = ''.join(ch for ch in str(value) if ch.isdigit())
    return int(digits) if digits else default


def format_money(value):
    return f"{int(value):,}"

def sanitize_input(text):
    """Sanitize user input to prevent XSS attacks"""
    if not text:
        return ''
    text = str(text)
    text = text.replace('&', '&amp;')
    text = text.replace('<', '&lt;')
    text = text.replace('>', '&gt;')
    text = text.replace('"', '&quot;')
    text = text.replace("'", '&#x27;')
    return text.strip()


def infer_weekly_lessons(schedule_text):
    text = (schedule_text or '').lower()
    days = ['dushanba','seshanba','chorshanba','payshanba','juma','shanba','yakshanba']
    count = sum(1 for day in days if day in text)
    return count or 3


def ensure_payment_cycle(enroll, course=None, now=None):
    now = now or datetime.now()
    month_key = now.strftime('%Y-%m')
    cycle = enroll.setdefault('payment_cycle', {})
    monthly_due = parse_money(enroll.get('monthly_fee') or (course or {}).get('price') or cycle.get('monthly_due') or 0)
    weekly_lessons = infer_weekly_lessons((course or {}).get('schedule') or enroll.get('course_schedule') or '')
    monthly_lessons = max(4, weekly_lessons * 4)
    per_lesson = max(1, round(monthly_due / monthly_lessons)) if monthly_due else 0
    if cycle.get('current_month') != month_key:
        cycle.clear()
        cycle.update({
            'current_month': month_key,
            'paid_this_month': 0,
            'consumed_this_month': 0,
            'attendance_units_this_month': 0,
            'last_lessons_done_snapshot': int(enroll.get('lessons_done', 0) or 0),
            'reminder_sent_at': '',
        })
    cycle['monthly_due'] = monthly_due
    cycle['weekly_lessons'] = weekly_lessons
    cycle['monthly_lessons'] = monthly_lessons
    cycle['per_lesson_charge'] = per_lesson
    paid = parse_money(cycle.get('paid_this_month', 0))
    consumed = parse_money(cycle.get('consumed_this_month', 0))
    remaining_credit = max(0, paid - consumed)
    debt_amount = max(0, consumed - paid)
    outstanding_month = max(0, monthly_due - paid)
    cycle['remaining_credit'] = remaining_credit
    cycle['debt_amount'] = debt_amount
    cycle['outstanding_month'] = outstanding_month
    if paid >= monthly_due and debt_amount == 0:
        enroll['payment_status'] = 'tolangan'
    elif paid > 0:
        enroll['payment_status'] = 'qisman'
    else:
        enroll['payment_status'] = 'tolanmagan'
    enroll['payment_amount'] = format_money(paid) if paid else ''
    return cycle


def enrollment_finance_snapshot(enroll, course=None):
    cycle = ensure_payment_cycle(enroll, course)
    return {
        'monthly_due': cycle.get('monthly_due', 0),
        'paid_this_month': cycle.get('paid_this_month', 0),
        'consumed_this_month': cycle.get('consumed_this_month', 0),
        'remaining_credit': cycle.get('remaining_credit', 0),
        'debt_amount': cycle.get('debt_amount', 0),
        'outstanding_month': cycle.get('outstanding_month', 0),
        'per_lesson_charge': cycle.get('per_lesson_charge', 0),
        'monthly_lessons': cycle.get('monthly_lessons', 0),
        'attendance_units_this_month': cycle.get('attendance_units_this_month', 0),
        'current_month': cycle.get('current_month', ''),
    }


def apply_attendance_charge(enroll, course=None):
    cycle = ensure_payment_cycle(enroll, course)
    current_lessons = int(enroll.get('lessons_done', 0) or 0)
    last_snapshot = int(cycle.get('last_lessons_done_snapshot', current_lessons) or 0)
    delta = current_lessons - last_snapshot
    if delta > 0 and cycle.get('per_lesson_charge', 0) > 0:
        cycle['attendance_units_this_month'] = int(cycle.get('attendance_units_this_month', 0) or 0) + delta
        cycle['consumed_this_month'] = int(cycle.get('consumed_this_month', 0) or 0) + delta * int(cycle.get('per_lesson_charge', 0) or 0)
    cycle['last_lessons_done_snapshot'] = current_lessons
    ensure_payment_cycle(enroll, course)


def record_payment_for_enrollment(data, enroll, amount, method='naqd', note='', actor='Admin'):
    course = next((c for c in data.get('courses', []) if c.get('title') == enroll.get('course')), None)
    cycle = ensure_payment_cycle(enroll, course)
    nid = data.get('next_payment_id', 1)
    amount_int = parse_money(amount)
    cycle['paid_this_month'] = int(cycle.get('paid_this_month', 0) or 0) + amount_int
    ensure_payment_cycle(enroll, course)
    p = {
        'id': nid,
        'enrollment_id': enroll['id'],
        'name': enroll['name'],
        'phone': enroll['phone'],
        'course': enroll['course'],
        'amount': format_money(amount_int),
        'method': method,
        'note': note,
        'date': datetime.now().strftime('%Y-%m-%d %H:%M'),
        'period': cycle.get('current_month', ''),
        'running_paid': cycle.get('paid_this_month', 0),
        'remaining_credit': cycle.get('remaining_credit', 0),
        'debt_amount': cycle.get('debt_amount', 0),
        'actor': actor,
    }
    data.setdefault('payments', []).insert(0, p)
    data['next_payment_id'] = nid + 1
    enroll['payment_note'] = note
    return p


def ensure_finance_state(data):
    changed = False
    for enroll in data.get('enrollments', []):
        course = next((c for c in data.get('courses', []) if c.get('title') == enroll.get('course')), None)
        before = json.dumps(enroll.get('payment_cycle', {}), ensure_ascii=False, sort_keys=True)
        ensure_payment_cycle(enroll, course)
        after = json.dumps(enroll.get('payment_cycle', {}), ensure_ascii=False, sort_keys=True)
        if before != after:
            changed = True
    data.setdefault('payments', [])
    data.setdefault('next_payment_id', 1)
    return changed

def verify_password(password, stored_value):
    """Verify password against stored hash"""
    password = '' if password is None else str(password)
    if not stored_value:
        return False
    if not is_hashed_password(stored_value):
        return hmac.compare_digest(str(stored_value), password)
    try:
        parts = stored_value.split('$', 3)
        if len(parts) != 4:
            logger.error("Invalid password hash format")
            return False
        _, iterations, salt, digest = parts
        expected = base64.b64decode(digest.encode('ascii'))
        actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), int(iterations))
        return hmac.compare_digest(actual, expected)
    except ValueError as e:
        logger.error(f"Password verification error: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error during password verification: {e}")
        return False


def password_session_token(stored_value):
    if not stored_value:
        return ''
    return hashlib.sha256(str(stored_value).encode('utf-8')).hexdigest()


def ensure_security_state(data):
    changed = False
    # Use environment variable for default admin credentials with secure fallback
    default_admin_user = os.getenv('DEFAULT_ADMIN_USERNAME', 'admin')
    default_admin_pass = os.getenv('DEFAULT_ADMIN_PASSWORD', 'ChangeMe2024!Secure')
    admin = data.setdefault('admin', {'username': default_admin_user, 'password': default_admin_pass})
    admin.setdefault('username', default_admin_user)
    admin.setdefault('password', default_admin_pass)
    if not is_hashed_password(admin.get('password')):
        admin['password'] = hash_password(admin.get('password', default_admin_pass))
        changed = True

    users = data.setdefault('admin_users', [])
    if not users:
        users.extend([
            {'id': 1, 'username': admin.get('username', default_admin_user), 'password': admin['password'], 'name': 'Superadmin', 'role': 'superadmin', 'active': True},
            {'id': 2, 'username': 'menejer', 'password': hash_password(os.getenv('DEFAULT_MANAGER_PASSWORD', 'Menejer2024!Secure')), 'name': 'Menejer Hamid', 'role': 'manager', 'active': True},
            {'id': 3, 'username': 'resepshen', 'password': hash_password(os.getenv('DEFAULT_RECEPTIONIST_PASSWORD', 'Resepshen2024!Secure')), 'name': 'Resepshen Malika', 'role': 'receptionist', 'active': True},
        ])
        changed = True

    seen = set()
    normalized = []
    superadmin_synced = False
    for user in users:
        if not isinstance(user, dict):
            continue
        username = str(user.get('username', '')).strip()
        if not username:
            continue
        if username in seen:
            changed = True
            continue
        seen.add(username)
        user['username'] = username
        user.setdefault('name', username)
        user.setdefault('role', 'manager')
        user['active'] = bool(user.get('active', True))
        if not is_hashed_password(user.get('password')):
            user['password'] = hash_password(user.get('password', ''))
            changed = True
        if user.get('role') == 'superadmin' or username == admin.get('username'):
            user['role'] = 'superadmin'
            if user['username'] != admin.get('username'):
                user['username'] = admin.get('username', 'admin')
                changed = True
            if user.get('password') != admin['password']:
                user['password'] = admin['password']
                changed = True
            user['active'] = True
            superadmin_synced = True
        normalized.append(user)
    if not superadmin_synced:
        normalized.insert(0, {'id': 1, 'username': admin.get('username', 'admin'), 'password': admin['password'], 'name': 'Superadmin', 'role': 'superadmin', 'active': True})
        changed = True
    # reassign ids if missing/duplicate
    next_id = 1
    used_ids = set()
    for user in normalized:
        uid = user.get('id')
        if not isinstance(uid, int) or uid in used_ids:
            while next_id in used_ids:
                next_id += 1
            user['id'] = next_id
            changed = True
            uid = next_id
        used_ids.add(uid)
        next_id = max(next_id, uid + 1)
    data['admin_users'] = normalized
    data['next_admin_user_id'] = max(data.get('next_admin_user_id', 4), max((u['id'] for u in normalized), default=0) + 1)
    return changed


def get_admin_users(data):
    ensure_security_state(data)
    return data.get('admin_users', [])


def get_superadmin_user(data):
    admin = data.setdefault('admin', {'username': 'admin', 'password': hash_password('admin123')})
    ensure_security_state(data)
    return next((u for u in data.get('admin_users', []) if u.get('role') == 'superadmin' and u.get('username') == admin.get('username')), None)


def get_admin_user_for_session(data):
    username = session.get('admin_login')
    role = session.get('admin_role')
    if not username:
        return None
    if role == 'superadmin':
        user = get_superadmin_user(data)
        if user and user.get('username') == username:
            return user
    return next((u for u in get_admin_users(data) if u.get('username') == username), None)


def generate_portal_temp_code():
    return ''.join(secrets.choice('23456789') for _ in range(8))


def normalize_student_accounts(data):
    accounts = data.get('student_accounts')
    changed = False
    if not isinstance(accounts, dict):
        accounts = {}
        data['student_accounts'] = accounts
        changed = True
    valid = {}
    for raw_phone, account in list(accounts.items()):
        phone = normalize_phone(raw_phone)
        if not phone or not isinstance(account, dict):
            changed = True
            continue
        item = dict(account)
        item['phone'] = phone
        if item.get('password') and not is_hashed_password(item.get('password')):
            item['password'] = hash_password(item.get('password'))
            changed = True
        if item.get('temp_code') and not is_hashed_password(item.get('temp_code')):
            item['temp_code'] = hash_password(item.get('temp_code'))
            changed = True
        item['failed_attempts'] = int(item.get('failed_attempts', 0) or 0)
        if item.get('lock_until') and not isinstance(item.get('lock_until'), str):
            item['lock_until'] = ''
            changed = True
        item['admin_unlock_required'] = bool(item.get('admin_unlock_required', False))
        if item.get('locked_at') and not isinstance(item.get('locked_at'), str):
            item['locked_at'] = ''
            changed = True
        if item.get('lock_reason') and not isinstance(item.get('lock_reason'), str):
            item['lock_reason'] = ''
            changed = True
        valid[phone] = item
        if phone != raw_phone:
            changed = True
    if valid != accounts:
        data['student_accounts'] = valid
        changed = True
    return changed


def ensure_student_account(data, phone, *, name=''):
    phone = normalize_phone(phone)
    if not phone:
        return None, False
    normalize_student_accounts(data)
    accounts = data.get('student_accounts')
    if not isinstance(accounts, dict):
        accounts = {}
        data['student_accounts'] = accounts
        changed = True
    account = accounts.get(phone)
    changed = False
    if not account:
        temp_plain = generate_portal_temp_code()
        account = {
            'phone': phone,
            'name': name or '',
            'password': '',
            'temp_code': hash_password(temp_plain),
            'temp_code_plain': temp_plain,
            'must_change_password': True,
            'failed_attempts': 0,
            'lock_until': '',
            'admin_unlock_required': False,
            'locked_at': '',
            'lock_reason': '',
            'password_changed_at': '',
            'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
        }
        accounts[phone] = account
        changed = True
    else:
        if name and not account.get('name'):
            account['name'] = name
            changed = True
        if account.get('password') and not is_hashed_password(account.get('password')):
            account['password'] = hash_password(account.get('password'))
            changed = True
        if account.get('temp_code') and not is_hashed_password(account.get('temp_code')):
            account['temp_code'] = hash_password(account.get('temp_code'))
            changed = True
        if not account.get('password') and not account.get('temp_code'):
            temp_plain = generate_portal_temp_code()
            account['temp_code'] = hash_password(temp_plain)
            account['temp_code_plain'] = temp_plain
            account['must_change_password'] = True
            changed = True
    return account, changed


def ensure_student_security_state(data):
    changed = normalize_student_accounts(data)
    for enrollment in data.get('enrollments', []):
        _, created = ensure_student_account(data, enrollment.get('phone', ''), name=enrollment.get('name', ''))
        changed = changed or created
    return changed


def get_student_account(data, phone):
    phone = normalize_phone(phone)
    if not phone:
        return None
    normalize_student_accounts(data)
    accounts = data.get('student_accounts')
    if not isinstance(accounts, dict):
        data['student_accounts'] = {}
        return None
    return accounts.get(phone)


def is_student_account_locked(account):
    if not isinstance(account, dict):
        return False
    if account.get('admin_unlock_required'):
        return True
    lock_until = account.get('lock_until')
    if not lock_until:
        return False
    try:
        return datetime.now() < datetime.strptime(lock_until, '%Y-%m-%d %H:%M:%S')
    except Exception:
        account['lock_until'] = ''
        return False


def remaining_student_lock_seconds(account):
    if not is_student_account_locked(account):
        return 0
    if isinstance(account, dict) and account.get('admin_unlock_required'):
        return 0
    try:
        return max(0, int((datetime.strptime(account['lock_until'], '%Y-%m-%d %H:%M:%S') - datetime.now()).total_seconds()))
    except Exception:
        return 0


def set_student_password(account, new_password, *, clear_temp=True):
    account['password'] = hash_password(new_password)
    if clear_temp:
        account['temp_code'] = ''
        account['temp_code_plain'] = ''
    account['must_change_password'] = False
    account['failed_attempts'] = 0
    account['lock_until'] = ''
    account['admin_unlock_required'] = False
    account['locked_at'] = ''
    account['lock_reason'] = ''
    account['password_changed_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')
    account['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')


def reset_student_temp_code(account):
    temp_plain = generate_portal_temp_code()
    account['temp_code'] = hash_password(temp_plain)
    account['temp_code_plain'] = temp_plain
    account['must_change_password'] = True
    account['failed_attempts'] = 0
    account['lock_until'] = ''
    account['admin_unlock_required'] = False
    account['locked_at'] = ''
    account['lock_reason'] = ''
    account['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')
    return temp_plain

def unlock_student_account(account):
    account['failed_attempts'] = 0
    account['lock_until'] = ''
    account['admin_unlock_required'] = False
    account['locked_at'] = ''
    account['lock_reason'] = ''
    account['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')


def validate_new_portal_password(password):
    value = (password or '').strip()
    if value != (password or ''):
        return False, "Parol boshida yoki oxirida bo'sh joy bo'lmasligi kerak."
    if len(value) < 8:
        return False, "Parol kamida 8 ta belgidan iborat bo'lishi kerak."
    if value.isdigit() or value.isalpha():
        return False, "Parol harf va raqamlardan iborat bo'lishi kerak."
    easy = {'12345678', '123456789', 'password', 'parol123', 'qwerty123', '11111111'}
    if value.lower() in easy:
        return False, "Juda oson parol tanlandi. Murakkabroq parol kiriting."
    return True, ''

def bootstrap_remote_db():
    """Create the app_state table and push local data.json if remote DB is empty."""
    db_url = get_database_url()
    if not db_url:
        raise RuntimeError('DATABASE_URL topilmadi')

    local_data = None
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            local_data = json.load(f)

    conn = _connect_db()
    try:
        _ensure_db_table(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT COUNT(*) FROM app_state WHERE state_key = %s', (STATE_KEY,))
            exists = cur.fetchone()[0] > 0
            payload = local_data or get_default_data()
            if not exists:
                cur.execute(
                    'INSERT INTO app_state (state_key, data, updated_at) VALUES (%s, %s, NOW())',
                    (STATE_KEY, Json(payload))
                )
                conn.commit()
                return 'created'
            return 'exists'
    finally:
        conn.close()

def get_default_data():
    return {
        "courses": [
            {"id":1,"title":"Veb Dasturlash Pro","subtitle":"HTML · CSS · JavaScript · React","description":"Zamonaviy veb-saytlar va ilovalar yaratishni o'rganasiz. Frontend dan Backend gacha to'liq yo'nalish.","duration":"6 oy","lessons":120,"students":340,"price":"1,200,000","level":"Boshlang'ich","icon":"💻","category":"Dasturlash","active":True,"teacher_id":1,"schedule":"Dushanba, Chorshanba, Juma — 10:00–12:00"},
            {"id":2,"title":"Python & AI/ML","subtitle":"Python · NumPy · TensorFlow · OpenAI","description":"Sun'iy intellekt va mashinali o'rganish sohasida chuqur bilim oling.","duration":"8 oy","lessons":160,"students":215,"price":"1,800,000","level":"O'rta","icon":"🤖","category":"AI/ML","active":True,"teacher_id":2,"schedule":"Seshanba, Payshanba — 14:00–17:00"},
            {"id":3,"title":"UI/UX Dizayn Masterclass","subtitle":"Figma · Prototyping · User Research","description":"Foydalanuvchilarni maftun etadigan dizaynlar yarating.","duration":"4 oy","lessons":85,"students":290,"price":"950,000","level":"Boshlang'ich","icon":"🎨","category":"Dizayn","active":True,"teacher_id":3,"schedule":"Dushanba, Chorshanba — 15:00–17:00"},
            {"id":4,"title":"Mobil Dasturlash","subtitle":"Flutter · Dart · iOS & Android","description":"Bitta kod bazasidan iOS va Android ilovalar yarating.","duration":"7 oy","lessons":140,"students":175,"price":"1,500,000","level":"O'rta","icon":"📱","category":"Mobil","active":True,"teacher_id":1,"schedule":"Shanba, Yakshanba — 09:00–13:00"},
            {"id":5,"title":"Kiberxavfsizlik","subtitle":"Network Security · Ethical Hacking · CTF","description":"Kompyuter tarmoqlarini himoya qilishni o'rganasiz.","duration":"6 oy","lessons":110,"students":130,"price":"1,400,000","level":"Ilg'or","icon":"🛡️","category":"Security","active":True,"teacher_id":4,"schedule":"Seshanba, Payshanba — 18:00–20:00"},
            {"id":6,"title":"Ma'lumotlar Tahlili","subtitle":"SQL · Power BI · Excel · Tableau","description":"Ma'lumotlardan qimmatli xulosalar chiqaring.","duration":"5 oy","lessons":95,"students":260,"price":"1,100,000","level":"Boshlang'ich","icon":"📊","category":"Data","active":True,"teacher_id":4,"schedule":"Dushanba, Chorshanba, Juma — 09:00–10:30"}
        ],
        "teachers": [
            {"id":1,"name":"Jasur Toshmatov","phone":"+998901234001","email":"jasur@ilmnuri.uz","role":"Senior Full-Stack Developer","company":"Google","experience":"8 yil","bio":"Google da 8 yil tajriba. React, Node.js, Python mutaxassisi.","specialization":"Veb Dasturlash, Mobil","icon":"J","rating":4.9,"students_count":1200,"courses_count":2,"salary":"5,000,000","active":True,"joined":"2022-01-15","telegram":"@jasur_dev","portal_password":"ustoz123"},
            {"id":2,"name":"Nilufar Yusupova","phone":"+998901234002","email":"nilufar@ilmnuri.uz","role":"AI/ML Engineer","company":"Yandex","experience":"6 yil","bio":"Yandex da ML muhandisi. TensorFlow, PyTorch mutaxassisi.","specialization":"Python, AI/ML, Data Science","icon":"N","rating":4.8,"students_count":890,"courses_count":1,"salary":"6,000,000","active":True,"joined":"2022-03-10","telegram":"@nilufar_ai","portal_password":"ustoz123"},
            {"id":3,"name":"Bobur Rahimov","phone":"+998901234003","email":"bobur@ilmnuri.uz","role":"Lead UI/UX Designer","company":"Figma","experience":"7 yil","bio":"Figma da lead dizayner. 300+ product loyihasi.","specialization":"UI/UX, Figma, Product Design","icon":"B","rating":4.7,"students_count":950,"courses_count":1,"salary":"4,500,000","active":True,"joined":"2022-06-01","telegram":"@bobur_design","portal_password":"ustoz123"},
            {"id":4,"name":"Zulfiya Mirzayeva","phone":"+998901234004","email":"zulfiya@ilmnuri.uz","role":"Data Science Lead","company":"Uzum Market","experience":"5 yil","bio":"Uzum Market da Data Science rahbari.","specialization":"Data Analysis, Security, SQL","icon":"Z","rating":4.6,"students_count":670,"courses_count":2,"salary":"5,500,000","active":True,"joined":"2023-01-20","telegram":"@zulfiya_data","portal_password":"ustoz123"}
        ],
        "enrollments": [],
        "announcements": [],
        "homeworks": [],         # [{id, title, desc, course, due_date, created_by, time, submissions:[{enrollment_id, done, note, date}]}]
        "notifications": [],     # [{id, enrollment_id, phone, title, body, type, read, time}]
        "teacher_notifications": [],  # [{id, teacher_id, title, body, type, section, read, time}]
        "admin_alerts": [],          # [{id, title, body, type, section, read, time}]
        "certificates": [],      # [{id, enrollment_id, name, course, date, number}]
        "payments": [],
        "activity_log": [],
        "alumni": [
            {"id":1,"name":"Sherzod Aliyev","course":"Veb Dasturlash Pro","company":"Click","role":"Frontend Developer","text":"ILM NURI da o'qib, 3 oyda birinchi ishimga joylashtim. Jasur ustoz juda yaxshi tushuntiradi!","icon":"S","year":"2024"},
            {"id":2,"name":"Mohira Karimova","course":"UI/UX Dizayn Masterclass","company":"Payme","role":"UI/UX Designer","text":"Dizayn kursidan keyin portfolio yaratdim va dream job oldim. Rahmat ILM NURI!","icon":"M","year":"2024"},
            {"id":3,"name":"Eldor Nazarov","course":"Python & AI/ML","company":"IT Park","role":"Python Developer","text":"AI/ML kursini tugatib, o'z startupimni boshladim. Endi 5 kishi bilan ishlayman.","icon":"E","year":"2024"},
            {"id":4,"name":"Dilnoza Yusupova","course":"Ma'lumotlar Tahlili","company":"Uzum Market","role":"Data Analyst","text":"SQL va Power BI o'rganib, oyiga 3 million topayapman. Zo'r kurs!","icon":"D","year":"2023"},
            {"id":5,"name":"Husan Tursunov","course":"Mobil Dasturlash","company":"Epam Systems","role":"Flutter Developer","text":"Kursdan keyin darhol xorij kompaniyasiga oldim. Ish haqi kutganimdan 2x ko'p!","icon":"H","year":"2024"},
            {"id":6,"name":"Zilola Hasanova","course":"Kiberxavfsizlik","company":"Uzcard","role":"Security Engineer","text":"Xavfsizlik sohasida ish qidirish qiyin edi, lekin kurs yordamida maqsadga yetdim.","icon":"Z","year":"2023"},
        ],
        "blog_posts": [
            {"id":1,"title":"2025 yilda eng ko'p talab qilinadigan IT kasblar","excerpt":"Qaysi sohalarda ish topish osonroq? Dasturchi, dizayner yoki data analitik?","body":"IT sohasida 2025 yilda eng ko'p talab qilinadigan mutaxassislar: Python dasturchilari, AI/ML muhandislari, Frontend developerlar, va kiberxavfsizlik mutaxassislari. O'zbekistonda IT sohasida ish haqi oyiga 3-15 million so'm orasida. IT Park va Astrum kabi kompaniyalar juda ko'p mutaxassis izlamoqda.","category":"Karyera","author":"Jasur Toshmatov","author_icon":"J","emoji":"💼","time":"2025-02-01 10:00","published":True,"views":234},
            {"id":2,"title":"Python o'rganish uchun 7 ta eng yaxshi manba","excerpt":"Bepul va to'lov resurslari, YouTube kanallar, kitoblar va amaliy loyihalar.","body":"Python o'rganish uchun: 1) docs.python.org rasmiy hujjatlar, 2) CS50P Harvard kursi (bepul), 3) Automate the Boring Stuff (kitob), 4) LeetCode (amaliyot), 5) Kaggle (data science), 6) Real Python (blog), 7) YouTube: Corey Schafer kanali. Eng muhimi — har kuni kod yozing!","category":"Ta'lim","author":"Nilufar Yusupova","author_icon":"N","emoji":"🐍","time":"2025-02-10 11:00","published":True,"views":189},
            {"id":3,"title":"Portfolio qanday yaratiladi? Dizayner uchun to'liq qo'llanma","excerpt":"Ish topish uchun portfolio eng muhim vosita. Qanday ajralib turish mumkin?","body":"Dizayner portfolio uchun: 1) Behance yoki personal sayt, 2) 5-10 ta sifatli loyiha, 3) Har bir loyiha uchun case study, 4) O'z dizayn jarayonini ko'rsating, 5) Figma prototiplari ulang, 6) CV bilan birga yuboring. Miqdordan ko'ra sifat muhim — bitta zo'r loyiha 10 ta o'rtachadan yaxshi.","category":"Dizayn","author":"Bobur Rahimov","author_icon":"B","emoji":"🎨","time":"2025-02-18 09:00","published":True,"views":142},
        ],
        "faq": [
            {"q":"Kurslar qancha turadi?","a":"Kurslar oyiga 950,000 so'mdan 1,800,000 so'mgacha. Batafsil /kurslar sahifasida ko'ring."},
            {"q":"Bepul sinov darsi bormi?","a":"Ha! 'Ochiq Dars' bo'limidan bepul trial darsga yozilishingiz mumkin. Hech qanday majburiyat yo'q."},
            {"q":"Sertifikat beriladi?","a":"Ha! Kursni muvaffaqiyatli tugatgan har bir o'quvchiga rasmiy ILM NURI sertifikati beriladi."},
            {"q":"Onlayn o'qish mumkinmi?","a":"Ha, barcha darslarni onlayn formatda o'rganish mumkin. Video darslar, materiallar, vazifalar hammasi onlayn."},
            {"q":"Ustoz bilan aloqa qanday?","a":"O'quvchi portalidan to'g'ridan-to'g'ri ustoz bilan chat orqali muloqot qilish mumkin."},
            {"q":"To'lov qanday amalga oshiriladi?","a":"Naqd, karta, Click, Payme, yoki bank o'tkazmasi orqali to'lash mumkin. Oylik to'lov imkoni bor."},
            {"q":"Kurs qanchaga davom etadi?","a":"Kurslar 4 oydan 8 oygacha. Har kursning davomiyligi alohida ko'rsatilgan."},
        ],
        "trial_bookings": [],
        "next_enrollment_id": 1,
        "next_course_id": 7,
        "next_activity_id": 1,
        "next_announcement_id": 1,
        "next_teacher_id": 5,
        "next_homework_id": 1,
        "next_notification_id": 1,
        "next_teacher_notification_id": 1,
        "next_admin_alert_id": 1,
        "next_certificate_id": 1,
        "next_payment_id": 1,
        "next_blog_id": 4,
        "next_alumni_id": 7,
        "next_trial_id": 1,
        "admin": {"username": "admin", "password": "admin123"}
    }



def ensure_notification_state(data):
    changed = False
    tns = data.setdefault('teacher_notifications', [])
    als = data.setdefault('admin_alerts', [])
    if not isinstance(tns, list):
        data['teacher_notifications'] = []
        tns = data['teacher_notifications']
        changed = True
    if not isinstance(als, list):
        data['admin_alerts'] = []
        als = data['admin_alerts']
        changed = True
    data['next_teacher_notification_id'] = max(int(data.get('next_teacher_notification_id', 1) or 1), max((int(n.get('id', 0) or 0) for n in tns), default=0) + 1)
    data['next_admin_alert_id'] = max(int(data.get('next_admin_alert_id', 1) or 1), max((int(n.get('id', 0) or 0) for n in als), default=0) + 1)
    for n in tns:
        if not isinstance(n, dict):
            continue
        n.setdefault('read', False)
        n.setdefault('type', 'info')
        n.setdefault('section', 'general')
        n.setdefault('time', datetime.now().strftime('%Y-%m-%d %H:%M'))
    for n in als:
        if not isinstance(n, dict):
            continue
        n.setdefault('read', False)
        n.setdefault('type', 'info')
        n.setdefault('section', 'general')
        n.setdefault('time', datetime.now().strftime('%Y-%m-%d %H:%M'))
    return changed


def add_admin_alert(data, title, body, atype='info', section='general'):
    ensure_notification_state(data)
    nid = data.get('next_admin_alert_id', 1)
    data.setdefault('admin_alerts', []).insert(0, {
        'id': nid, 'title': title, 'body': body,
        'type': atype, 'section': section, 'read': False,
        'time': datetime.now().strftime('%Y-%m-%d %H:%M')
    })
    data['admin_alerts'] = data['admin_alerts'][:100]
    data['next_admin_alert_id'] = nid + 1


def add_teacher_notification(data, teacher_id, title, body, ntype='info', section='general'):
    if not teacher_id:
        return
    ensure_notification_state(data)
    nid = data.get('next_teacher_notification_id', 1)
    data.setdefault('teacher_notifications', []).insert(0, {
        'id': nid, 'teacher_id': int(teacher_id), 'title': title, 'body': body,
        'type': ntype, 'section': section, 'read': False,
        'time': datetime.now().strftime('%Y-%m-%d %H:%M')
    })
    data['teacher_notifications'] = data['teacher_notifications'][:200]
    data['next_teacher_notification_id'] = nid + 1


def get_unread_admin_alert_counts(data):
    counts = {'enrollments': 0, 'trials': 0, 'notifications': 0}
    for n in data.get('admin_alerts', []):
        if n.get('read'):
            continue
        sec = n.get('section', 'general')
        if sec == 'enrollments':
            counts['enrollments'] += 1
        elif sec == 'trials':
            counts['trials'] += 1
        else:
            counts['notifications'] += 1
    return counts


def get_teacher_notification_counts(data, teacher_id):
    counts = {'students': 0, 'homeworks': 0, 'chat': 0, 'announcements': 0, 'notifications': 0}
    for n in data.get('teacher_notifications', []):
        if int(n.get('teacher_id', 0) or 0) != int(teacher_id or 0) or n.get('read'):
            continue
        sec = n.get('section', 'notifications')
        counts[sec] = counts.get(sec, 0) + 1
        counts['notifications'] += 1
    return counts


def get_portal_notification_counts(data, phone):
    ph = normalize_phone(phone)
    counts = {'homeworks': 0, 'chat': 0, 'notifications': 0}
    for n in data.get('notifications', []):
        if n.get('phone') != ph or n.get('read'):
            continue
        ntype = n.get('type')
        if ntype == 'homework':
            counts['homeworks'] += 1
        elif ntype == 'message':
            counts['chat'] += 1
        else:
            counts['notifications'] += 1
    counts['notifications'] += counts['homeworks'] + counts['chat']
    return counts


def mark_admin_alerts_read(data, section):
    changed = False
    for n in data.get('admin_alerts', []):
        if n.get('section') == section and not n.get('read'):
            n['read'] = True
            changed = True
    return changed


def mark_teacher_notifications_read(data, teacher_id, section):
    changed = False
    for n in data.get('teacher_notifications', []):
        if int(n.get('teacher_id', 0) or 0) == int(teacher_id or 0) and n.get('section') == section and not n.get('read'):
            n['read'] = True
            changed = True
    return changed

def add_activity(data, action, detail, atype="update"):
    aid = data.get('next_activity_id', 1)
    data.setdefault('activity_log', []).insert(0, {
        "id": aid, "action": action, "detail": detail,
        "time": datetime.now().strftime('%Y-%m-%d %H:%M'), "type": atype
    })
    data['activity_log'] = data['activity_log'][:100]
    data['next_activity_id'] = aid + 1

def add_notification(data, phone, title, body, ntype="info"):
    nid = data.get('next_notification_id', 1)
    data.setdefault('notifications', []).insert(0, {
        "id": nid, "phone": normalize_phone(phone),
        "title": title, "body": body,
        "type": ntype, "read": False,
        "time": datetime.now().strftime('%Y-%m-%d %H:%M')
    })
    data['next_notification_id'] = nid + 1

def normalize_phone(p):
    return ''.join(filter(str.isdigit, str(p)))

def get_testimonials():
    return [
        {"name":"Sherzod Aliyev","role":"Frontend Developer @ Click","text":"ILM NURI da o'qib, 3 oyda birinchi ishimga joylashtim.","initial":"S"},
        {"name":"Mohira Karimova","role":"UI/UX Designer @ Payme","text":"Dizayn kursidan keyin portfolio yaratdim va dream job oldim.","initial":"M"},
        {"name":"Eldor Nazarov","role":"Python Developer @ IT Park","text":"AI/ML kursini tugatib, o'z startupimni boshladim.","initial":"E"}
    ]

# ══════════════════════════════════════
#  AUTH DECORATORS
# ══════════════════════════════════════
def admin_required(f):
    @wraps(f)
    def d(*a, **kw):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        
        # Check session timeout
        session_created = session.get('session_created_at', 0)
        if datetime.now().timestamp() - session_created > SESSION_TIMEOUT:
            session.clear()
            flash("Sessiya muddati tugadi. Iltimos, qayta kiring.", "error")
            return redirect(url_for('admin_login'))
        
        data = load_data()
        user = get_admin_user_for_session(data)
        if not user or not user.get('active', True):
            session.pop('admin_logged_in', None)
            session.pop('admin_role', None)
            session.pop('admin_username', None)
            session.pop('admin_login', None)
            session.pop('admin_auth_token', None)
            return redirect(url_for('admin_login'))
        if session.get('admin_auth_token') != password_session_token(user.get('password', '')):
            session.pop('admin_logged_in', None)
            session.pop('admin_role', None)
            session.pop('admin_username', None)
            session.pop('admin_login', None)
            session.pop('admin_auth_token', None)
            flash("Sessiya xavfsizlik sabab yangilandi. Iltimos, qayta kiring.", "error")
            return redirect(url_for('admin_login'))
        return f(*a, **kw)
    return d

def student_required(f):
    @wraps(f)
    def d(*a, **kw):
        ph = session.get('student_phone')
        token = session.get('student_auth_token')
        if not ph:
            return redirect(url_for('portal_login'))
        data = load_data()
        account = get_student_account(data, ph)
        if not account:
            session.pop('student_phone',None); session.pop('student_name',None); session.pop('student_auth_token',None)
            flash("Portal sessiyasi topilmadi. Qayta kiring.", "error")
            return redirect(url_for('portal_login'))
        expected = password_session_token(account.get('password') or account.get('temp_code'))
        if not token or token != expected:
            session.pop('student_phone',None); session.pop('student_name',None); session.pop('student_auth_token',None)
            flash("Xavfsizlik sabab qayta kirish talab qilindi.", "error")
            return redirect(url_for('portal_login'))
        return f(*a, **kw)
    return d

def teacher_required(f):
    @wraps(f)
    def d(*a, **kw):
        if not session.get('teacher_id'): return redirect(url_for('ustoz_login'))
        return f(*a, **kw)
    return d

# ══════════════════════════════════════
#  PUBLIC ROUTES
# ══════════════════════════════════════
@app.route('/')
def index():
    data = load_data()
    total_students = sum(c.get('students', 0) for c in data['courses'])
    return render_template('index.html',
        courses=[c for c in data['courses'] if c.get('active')][:3],
        teachers=[t for t in data.get('teachers',[]) if t.get('active')][:4],
        alumni=data.get('alumni', [])[:6],
        blog_posts=[p for p in data.get('blog_posts',[]) if p.get('published')][:3],
        faq=data.get('faq', []),
        testimonials=get_testimonials(),
        total_students=total_students,
        total_courses=len([c for c in data['courses'] if c.get('active')]),
        total_alumni=len(data.get('alumni',[])),
        year=datetime.now().year)

@app.route('/blog')
def blog():
    data = load_data()
    cat = request.args.get('cat', '')
    posts = [p for p in data.get('blog_posts',[]) if p.get('published')]
    if cat: posts = [p for p in posts if p.get('category','') == cat]
    cats = sorted(set(p.get('category','') for p in data.get('blog_posts',[]) if p.get('published')))
    return render_template('blog.html', posts=posts, categories=cats,
        active_cat=cat, year=datetime.now().year)

@app.route('/blog/<int:bid>')
def blog_detail(bid):
    data = load_data()
    post = next((p for p in data.get('blog_posts',[]) if p['id']==bid and p.get('published')), None)
    if not post: return redirect(url_for('blog'))
    post['views'] = post.get('views', 0) + 1
    save_data(data)
    related = [p for p in data.get('blog_posts',[])
               if p.get('published') and p['id']!=bid and p.get('category')==post.get('category')][:2]
    return render_template('blog_detail.html', post=post, related=related, year=datetime.now().year)

@app.route('/ochiq-dars', methods=['GET','POST'])
def ochiq_dars():
    data = load_data()
    if request.method == 'POST':
        nid = data.get('next_trial_id', 1)
        booking = {
            'id': nid, 'name': sanitize_input(request.form.get('name','')),
            'phone': sanitize_input(request.form.get('phone','')),
            'course': sanitize_input(request.form.get('course','')),
            'date': request.form.get('date',''),
            'time_slot': sanitize_input(request.form.get('time_slot','')),
            'note': sanitize_input(request.form.get('note','')),
            'status': 'new',
            'time': datetime.now().strftime('%Y-%m-%d %H:%M')
        }
        data.setdefault('trial_bookings',[]).insert(0, booking)
        data['next_trial_id'] = nid + 1
        add_activity(data, "Trial ariza", f"{booking['name']} — {booking['course']}", "new")
        add_admin_alert(data, "Yangi ochiq dars arizasi", f"{booking['name']} — {booking['course']}", 'trial', 'trials')
        save_data(data)
        flash("✅ Tabriklaymiz! Bepul darsga yozildingiz. Tez orada bog'lanamiz.", 'success')
        return redirect(url_for('ochiq_dars'))
    active_courses = [c for c in data['courses'] if c.get('active')]
    return render_template('ochiq_dars.html', courses=active_courses,
        today=datetime.now().strftime('%Y-%m-%d'), year=datetime.now().year)

@app.route('/api/faq')
def api_faq():
    data = load_data()
    q = request.args.get('q','').lower().strip()
    if not q: return jsonify({'answer': None})
    for item in data.get('faq',[]):
        keywords = item['q'].lower().split()
        if any(k in q for k in keywords if len(k) > 2):
            return jsonify({'answer': item['a'], 'question': item['q']})
    return jsonify({'answer': "Kechirasiz, javob topilmadi. Admin bilan bog'laning: +998 90 123 45 67 yoki /boglanish sahifasida."})

@app.route('/alumni')
def alumni_page():
    data = load_data()
    return render_template('alumni.html',
        alumni=data.get('alumni',[]), year=datetime.now().year)

@app.route('/kurslar')
def kurslar():
    data = load_data()
    cat = request.args.get('category', 'Barchasi')
    active = [c for c in data['courses'] if c.get('active')]
    filtered = active if cat == 'Barchasi' else [c for c in active if c['category'] == cat]
    return render_template('kurslar.html', courses=filtered,
        categories=['Barchasi'] + sorted(set(c['category'] for c in active)),
        active_category=cat,
        teachers_map={t['id']:t for t in data.get('teachers',[])},
        year=datetime.now().year)

@app.route('/haqimizda')
def haqimizda():
    data = load_data()
    return render_template('haqimizda.html',
        teachers=[t for t in data.get('teachers',[]) if t.get('active')],
        year=datetime.now().year)

@app.route('/boglanish', methods=['GET','POST'])
def boglanish():
    if request.method == 'POST':
        flash(f"Rahmat, {request.form.get('name','')}! Tez orada bog'lanamiz.", 'success')
        return redirect(url_for('boglanish'))
    return render_template('boglanish.html', year=datetime.now().year)

@app.route('/kurs/<int:cid>')
def kurs_detail(cid):
    data = load_data()
    course = next((c for c in data['courses'] if c['id']==cid), None)
    if not course: return redirect(url_for('kurslar'))
    teacher = next((t for t in data.get('teachers',[]) if t['id']==course.get('teacher_id')), None)
    return render_template('kurs_detail.html', course=course, teacher=teacher, year=datetime.now().year)

@app.route('/yozilish', methods=['POST'])
@csrf.exempt  # AJAX requests handle CSRF via X-CSRFToken header
def yozilish():
    data = load_data()
    body = request.get_json()
    nid = data.get('next_enrollment_id', 1)
    course_obj = next((c for c in data['courses'] if c['title']==body.get('course','')), None)
    enroll = {
        'id':nid, 'name':body.get('name',''), 'phone':body.get('phone',''),
        'course':body.get('course',''), 'message':body.get('message',''),
        'status':'yangi', 'time':datetime.now().strftime('%Y-%m-%d %H:%M'),
        'contacted':False, 'note':'', 'admin_message':'',
        'progress':0, 'lessons_done':0, 'attendance':0,
        'start_date':'', 'grades':[],
        'teacher_id': course_obj.get('teacher_id') if course_obj else None,
        'payment_status':'tolanmagan', 'payment_amount':'', 'payment_note':'',
        'monthly_fee': course_obj.get('price','') if course_obj else '',
        'certificate_id': None,
    }
    data['enrollments'].insert(0, enroll)
    data['next_enrollment_id'] = nid + 1
    ensure_student_account(data, enroll.get('phone',''), name=enroll.get('name',''))
    add_activity(data, "Yangi ariza", f"{enroll['name']} — {enroll['course']}", "new")
    add_admin_alert(data, "Yangi ariza", f"{enroll['name']} — {enroll['course']}", 'enrollment', 'enrollments')
    if enroll.get('teacher_id'):
        add_teacher_notification(data, enroll.get('teacher_id'), "Yangi o'quvchi arizasi", f"{enroll['name']} — {enroll['course']}", 'enrollment', 'students')
    save_data(data)
    return jsonify({'status':'success'})

# ══════════════════════════════════════
#  STUDENT PORTAL
# ══════════════════════════════════════
@app.route('/portal')
@app.route('/portal/login', methods=['GET','POST'])
@limiter.limit("10 per minute")
def portal_login():
    if session.get('student_phone'):
        return redirect(url_for('portal_dashboard'))
    error = None
    helper = None
    if request.method == 'POST':
        ph = normalize_phone(request.form.get('phone',''))
        password = request.form.get('password','')
        data = load_data()
        found = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph]
        if found:
            account, changed = ensure_student_account(data, ph, name=found[0].get('name',''))
            if changed:
                save_data(data)
            if is_student_account_locked(account):
                if account.get('admin_unlock_required'):
                    error = "Hisobingiz xavfsizlik sabab bloklandi. Iltimos, blokni ochish uchun admin bilan bog'laning."
                else:
                    secs = remaining_student_lock_seconds(account)
                    mins = max(1, (secs + 59) // 60)
                    error = f"Ko'p marotaba noto'g'ri urinish bo'ldi. {mins} daqiqadan keyin qayta urinib ko'ring."
            elif verify_password(password, account.get('password')) or verify_password(password, account.get('temp_code')):
                session['student_phone'] = ph
                session['student_name'] = found[0]['name']
                session['student_auth_token'] = password_session_token(account.get('password') or account.get('temp_code'))
                account['failed_attempts'] = 0
                account['lock_until'] = ''
                account['name'] = found[0].get('name','') or account.get('name','')
                account['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')
                save_data(data)
                if verify_password(password, account.get('temp_code')):
                    flash("Vaqtinchalik kod bilan kirildi. Xavfsizlik uchun endi yangi parol o'rnating.", "success")
                    return redirect(url_for('portal_profile'))
                return redirect(url_for('portal_dashboard'))
            else:
                account['failed_attempts'] = int(account.get('failed_attempts', 0) or 0) + 1
                if account['failed_attempts'] >= 5:
                    account['admin_unlock_required'] = True
                    account['locked_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    account['lock_reason'] = "5 ta noto'g'ri parol urinishidan keyin bloklandi"
                    account['lock_until'] = ''
                    account['failed_attempts'] = 0
                    error = "Hisobingiz xavfsizlik sabab bloklandi. Iltimos, blokni ochish uchun admin bilan bog'laning."
                else:
                    left = max(0, 5 - account['failed_attempts'])
                    error = f"Telefon yoki parol noto'g'ri. Qolgan urinishlar: {left}."
                save_data(data)
        else:
            error = "Bu telefon raqam bilan ariza topilmadi. Avval saytdan kursga yoziling."
        helper = "Birinchi kirish uchun admin bergan vaqtinchalik koddan foydalaning."
    return render_template('portal/login.html', error=error, helper=helper, year=datetime.now().year)

@app.route('/portal/logout')
def portal_logout():
    session.pop('student_phone',None); session.pop('student_name',None); session.pop('student_auth_token',None)
    return redirect(url_for('portal_login'))

@app.route('/portal/dashboard')
@student_required
def portal_dashboard():
    data = load_data()
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph]
    # Get student photo from first enrollment or account
    student_photo = ''
    account, changed = ensure_student_account(data, ph, name=session.get('student_name',''))
    if account.get('photo'):
        student_photo = account['photo']
    elif enrollments and enrollments[0].get('photo'):
        student_photo = enrollments[0]['photo']
    finance_changed = False
    finance_cards = []
    total_paid = total_due = total_consumed = total_debt = 0
    for e in enrollments:
        course = next((c for c in data['courses'] if c['title']==e['course']), None)
        before = json.dumps(e.get('payment_cycle', {}), ensure_ascii=False, sort_keys=True)
        snap = enrollment_finance_snapshot(e, course)
        after = json.dumps(e.get('payment_cycle', {}), ensure_ascii=False, sort_keys=True)
        if before != after:
            finance_changed = True
        e['_finance'] = snap
        finance_cards.append({'id': e['id'], 'course': e['course'], 'status': e.get('payment_status','tolanmagan'), **snap})
        total_paid += snap['paid_this_month']
        total_due += snap['monthly_due']
        total_consumed += snap['consumed_this_month']
        total_debt += snap['debt_amount']
    if finance_changed:
        save_data(data)
    my_courses = [e['course'] for e in enrollments]
    announcements = [a for a in data.get('announcements',[])
                     if a.get('target')=='all' or a.get('course','') in my_courses]
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    my_homeworks = []
    for hw in data.get('homeworks',[]):
        if hw.get('course','') in my_courses:
            sub = next((s for s in hw.get('submissions',[]) if s['phone']==ph), None)
            my_homeworks.append({**hw, '_sub': sub})
    pending_hw = sum(1 for hw in my_homeworks if not hw.get('_sub') or not hw['_sub'].get('done'))
    return render_template('portal/dashboard.html',
        enrollments=enrollments, announcements=announcements[:6],
        teachers_map=teachers_map, notif_count=len(notifs),
        pending_hw=pending_hw, finance_cards=finance_cards,
        finance_totals={'paid': total_paid, 'due': total_due, 'consumed': total_consumed, 'debt': total_debt},
        student_name=session.get('student_name',''), student_photo=student_photo, year=datetime.now().year)

@app.route('/portal/ariza/<int:eid>')
@student_required
def portal_enrollment(eid):
    data = load_data()
    ph = session['student_phone']
    enroll = next((e for e in data['enrollments'] if e['id']==eid and normalize_phone(e['phone'])==ph), None)
    if not enroll: flash("Ariza topilmadi.","error"); return redirect(url_for('portal_dashboard'))
    course = next((c for c in data['courses'] if c['title']==enroll['course']), None)
    finance = enrollment_finance_snapshot(enroll, course)
    teacher = None
    tid = enroll.get('teacher_id') or (course.get('teacher_id') if course else None)
    if tid: teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    cert = None
    if enroll.get('certificate_id'):
        cert = next((c for c in data.get('certificates',[]) if c['id']==enroll['certificate_id']), None)
    payment_history = [p for p in data.get('payments', []) if p.get('enrollment_id') == eid][:8]
    save_data(data)
    return render_template('portal/enrollment.html',
        enroll=enroll, course=course, teacher=teacher, certificate=cert, finance=finance,
        payment_history=payment_history,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/vazifalar')
@student_required
def portal_homeworks():
    data = load_data()
    ph = session['student_phone']
    changed = False
    for n in data.get('notifications', []):
        if n.get('phone') == ph and n.get('type') == 'homework' and not n.get('read'):
            n['read'] = True
            changed = True
    if changed:
        save_data(data)
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph]
    my_courses = [e['course'] for e in enrollments]
    my_homeworks = []
    for hw in data.get('homeworks',[]):
        if hw.get('course','') in my_courses:
            sub = next((s for s in hw.get('submissions',[]) if s['phone']==ph), None)
            my_homeworks.append({**hw, '_sub': sub})
    return render_template('portal/homeworks.html',
        homeworks=my_homeworks,
        today=datetime.now().strftime('%Y-%m-%d'),
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/vazifa/<int:hwid>/topshir', methods=['POST'])
@student_required
def portal_submit_homework(hwid):
    data = load_data()
    ph = session['student_phone']
    for hw in data.get('homeworks',[]):
        if hw['id'] == hwid:
            # Remove existing submission
            hw.setdefault('submissions',[])
            hw['submissions'] = [s for s in hw['submissions'] if s['phone'] != ph]
            hw['submissions'].append({
                'phone': ph,
                'name': session.get('student_name',''),
                'done': True,
                'note': request.form.get('note',''),
                'date': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            enroll = next((e for e in data.get('enrollments', []) if normalize_phone(e.get('phone')) == ph and e.get('course') == hw.get('course')), None)
            if enroll and enroll.get('teacher_id'):
                _sname = session.get('student_name', "O'quvchi")
                add_teacher_notification(data, enroll.get('teacher_id'), "Yangi vazifa topshirildi", f"{_sname} — {hw.get('title','Vazifa')}", 'homework', 'homeworks')
            break
    save_data(data)
    flash("Vazifa topshirildi! ✅","success")
    return redirect(url_for('portal_homeworks'))

@app.route('/portal/bildirishnomalar')
@student_required
def portal_notifications():
    data = load_data()
    ph = session['student_phone']
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph]
    # Mark all as read
    for n in data.get('notifications',[]):
        if n['phone']==ph: n['read'] = True
    save_data(data)
    return render_template('portal/notifications.html',
        notifications=notifs,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/sertifikat/<int:cert_id>')
@student_required
def portal_certificate(cert_id):
    data = load_data()
    ph = session['student_phone']
    cert = next((c for c in data.get('certificates',[]) if c['id']==cert_id), None)
    if not cert or normalize_phone(cert.get('phone','')) != ph:
        flash("Sertifikat topilmadi.","error")
        return redirect(url_for('portal_dashboard'))
    return render_template('portal/certificate.html',
        cert=cert, student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/profil', methods=['GET','POST'])
@student_required
def portal_profile():
    data = load_data()
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph]
    account, changed = ensure_student_account(data, ph, name=session.get('student_name',''))
    if request.method == 'POST':
        form_type = request.form.get('form_type', 'profile')
        if form_type == 'password':
            current_password = request.form.get('current_password','')
            new_password = request.form.get('new_password','')
            confirm_password = request.form.get('confirm_password','')
            current_ok = verify_password(current_password, account.get('password')) or verify_password(current_password, account.get('temp_code'))
            if not current_ok:
                flash("Joriy parol yoki vaqtinchalik kod noto'g'ri.", "error")
                return redirect(url_for('portal_profile'))
            valid, msg = validate_new_portal_password(new_password)
            if not valid:
                flash(msg, "error")
                return redirect(url_for('portal_profile'))
            if new_password != confirm_password:
                flash("Yangi parollar bir xil emas.", "error")
                return redirect(url_for('portal_profile'))
            set_student_password(account, new_password)
            session['student_auth_token'] = password_session_token(account.get('password'))
            save_data(data)
            flash("Portal paroli muvaffaqiyatli yangilandi.", "success")
            return redirect(url_for('portal_profile'))
        
        # Handle photo upload
        try:
            student_photo = uploaded_image_to_data_uri(request.files.get('photo'))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for('portal_profile'))
        
        new_name = request.form.get('name','').strip()
        if new_name:
            for e in data['enrollments']:
                if normalize_phone(e['phone'])==ph:
                    e['name']=new_name
            session['student_name'] = new_name
            account['name'] = new_name
        
        # Save photo if uploaded
        if student_photo:
            account['photo'] = student_photo
            # Also update in enrollments for consistency
            for e in data['enrollments']:
                if normalize_phone(e['phone'])==ph:
                    e['photo'] = student_photo
        
        save_data(data)
        flash("Profil yangilandi!", "success")
        return redirect(url_for('portal_profile'))
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    certs = [c for c in data.get('certificates',[]) if normalize_phone(c.get('phone',''))==ph]
    must_change_password = bool(account.get('must_change_password')) or not account.get('password')
    # Get student photo
    student_photo = account.get('photo', '')
    return render_template('portal/profile.html',
        enrollments=enrollments, teachers_map=teachers_map, certificates=certs,
        student_name=session.get('student_name',''), student_photo=student_photo, year=datetime.now().year,
        must_change_password=must_change_password)

# ══════════════════════════════════════
#  TEACHER PORTAL (USTOZ)
# ══════════════════════════════════════
@app.route('/ustoz')
@app.route('/ustoz/login', methods=['GET','POST'])
@limiter.limit("10 per minute")
def ustoz_login():
    if session.get('teacher_id'): return redirect(url_for('ustoz_dashboard'))
    error = None
    if request.method == 'POST':
        ph = normalize_phone(request.form.get('phone',''))
        pw = request.form.get('password','')
        data = load_data()
        teacher = next((t for t in data.get('teachers',[])
                        if normalize_phone(t['phone'])==ph and t.get('portal_password','')==pw and t.get('active')), None)
        if teacher:
            session['teacher_id'] = teacher['id']
            session['teacher_name'] = teacher['name']
            return redirect(url_for('ustoz_dashboard'))
        error = "Telefon yoki parol noto'g'ri!"
    return render_template('ustoz/login.html', error=error, year=datetime.now().year)

@app.route('/ustoz/logout')
def ustoz_logout():
    session.pop('teacher_id',None); session.pop('teacher_name',None)
    return redirect(url_for('ustoz_login'))

@app.route('/ustoz/dashboard')
@teacher_required
def ustoz_dashboard():
    data = load_data()
    tid = session['teacher_id']
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    my_courses = [c for c in data['courses'] if c.get('teacher_id')==tid]
    my_enrollments = [e for e in data['enrollments'] if e.get('teacher_id')==tid]
    my_students = [e for e in my_enrollments if e['status']=='yozildi']
    my_homeworks = [hw for hw in data.get('homeworks',[]) if hw.get('teacher_id')==tid]
    today = datetime.now().strftime('%Y-%m-%d')
    stats = {
        'students': len(my_students),
        'courses': len(my_courses),
        'homeworks': len(my_homeworks),
        'avg_progress': int(sum(s.get('progress',0) for s in my_students)/len(my_students)) if my_students else 0,
        'payment_ok': len([s for s in my_students if s.get('payment_status')=='tolangan']),
        'attendance_avg': int(sum(s.get('attendance',0) for s in my_students)/len(my_students)) if my_students else 0,
    }
    # Pending homework submissions
    pending_subs = 0
    for hw in my_homeworks:
        pending_subs += len(hw.get('submissions',[])) 
    return render_template('ustoz/dashboard.html',
        teacher=teacher, stats=stats,
        my_courses=my_courses, recent_students=my_students[:5],
        my_homeworks=my_homeworks[:4], pending_subs=pending_subs,
        teacher_name=session.get('teacher_name',''))

@app.route('/ustoz/oquvchilar')
@teacher_required
def ustoz_students():
    data = load_data()
    tid = session['teacher_id']
    if mark_teacher_notifications_read(data, tid, 'students'):
        save_data(data)
    students = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi']
    q = request.args.get('q','').lower()
    pf = request.args.get('payment','')
    if q: students = [s for s in students if q in s['name'].lower() or q in s['phone']]
    if pf: students = [s for s in students if s.get('payment_status','tolanmagan')==pf]
    return render_template('ustoz/students.html',
        students=students, search=q, payment_filter=pf,
        teacher_name=session.get('teacher_name',''))

@app.route('/ustoz/oquvchi/<int:eid>', methods=['GET','POST'])
@teacher_required
def ustoz_student_detail(eid):
    data = load_data()
    tid = session['teacher_id']
    enroll = next((e for e in data['enrollments'] if e['id']==eid and e.get('teacher_id')==tid), None)
    if not enroll: flash("O'quvchi topilmadi.","error"); return redirect(url_for('ustoz_students'))
    # Get student photo
    student_photo = enroll.get('photo', '')
    if request.method == 'POST':
        enroll['progress'] = int(request.form.get('progress', enroll.get('progress',0)) or 0)
        enroll['lessons_done'] = int(request.form.get('lessons_done', enroll.get('lessons_done',0)) or 0)
        enroll['attendance'] = int(request.form.get('attendance', enroll.get('attendance',0)) or 0)
        apply_attendance_charge(enroll, next((c for c in data['courses'] if c['title']==enroll['course']), None))
        grade_text = request.form.get('new_grade','').strip()
        if grade_text:
            enroll.setdefault('grades',[]).append({
                'text':grade_text, 'score':request.form.get('new_score',''),
                'date':datetime.now().strftime('%Y-%m-%d')
            })
        # Teacher note to student
        teacher_msg = request.form.get('teacher_message','').strip()
        if teacher_msg:
            enroll['admin_message'] = teacher_msg
            add_notification(data, enroll['phone'], "Ustoz xabari",
                             f"{session.get('teacher_name','Ustoz')}: {teacher_msg[:60]}","message")
        add_activity(data, "Ustoz yangiladi", f"{enroll['name']} — {session.get('teacher_name','')}", "teacher")
        save_data(data)
        flash("Saqlandi!","success")
        return redirect(url_for('ustoz_student_detail', eid=eid))
    course = next((c for c in data['courses'] if c['title']==enroll['course']), None)
    my_homeworks = [hw for hw in data.get('homeworks',[]) if hw.get('course','')==enroll['course']]
    for hw in my_homeworks:
        hw['_sub'] = next((s for s in hw.get('submissions',[]) if s['phone']==normalize_phone(enroll['phone'])), None)
    return render_template('ustoz/student_detail.html',
        enroll=enroll, course=course, my_homeworks=my_homeworks,
        teacher_name=session.get('teacher_name',''), student_photo=student_photo)

@app.route('/ustoz/vazifalar')
@teacher_required
def ustoz_homeworks():
    data = load_data()
    tid = session['teacher_id']
    if mark_teacher_notifications_read(data, tid, 'homeworks'):
        save_data(data)
    my_courses = [c['title'] for c in data['courses'] if c.get('teacher_id')==tid]
    homeworks = [hw for hw in data.get('homeworks',[]) if hw.get('teacher_id')==tid]
    for hw in homeworks:
        hw['_done_count'] = len([s for s in hw.get('submissions',[]) if s.get('done')])
        hw['_total'] = len([e for e in data['enrollments'] if e['course']==hw.get('course') and e['status']=='yozildi'])
    return render_template('ustoz/homeworks.html',
        homeworks=homeworks, my_courses=my_courses,
        teacher_name=session.get('teacher_name',''))

@app.route('/ustoz/vazifa/yangi', methods=['POST'])
@teacher_required
def ustoz_add_homework():
    data = load_data()
    tid = session['teacher_id']
    nid = data.get('next_homework_id',1)
    hw = {
        'id':nid, 'title':request.form.get('title',''),
        'description':request.form.get('description',''),
        'course':request.form.get('course',''),
        'due_date':request.form.get('due_date',''),
        'teacher_id':tid,
        'created_by':session.get('teacher_name','Ustoz'),
        'time':datetime.now().strftime('%Y-%m-%d %H:%M'),
        'submissions':[]
    }
    data.setdefault('homeworks',[]).insert(0,hw)
    data['next_homework_id'] = nid+1
    # Notify all students of this course
    for e in data['enrollments']:
        if e['course']==hw['course'] and e['status']=='yozildi':
            add_notification(data, e['phone'], "Yangi vazifa",
                             f"{hw['course']}: {hw['title']}", "homework")
    add_activity(data, "Vazifa qo'shildi", f"{hw['title']} — {hw['course']}", "homework")
    save_data(data)
    flash("Vazifa qo'shildi!","success")
    return redirect(url_for('ustoz_homeworks'))

@app.route('/ustoz/vazifa/<int:hwid>/delete', methods=['POST'])
@teacher_required
def ustoz_delete_homework(hwid):
    data = load_data()
    data['homeworks'] = [h for h in data.get('homeworks',[]) if h['id']!=hwid]
    save_data(data)
    flash("Vazifa o'chirildi.","success")
    return redirect(url_for('ustoz_homeworks'))

# ══════════════════════════════════════════════════════════
#  PORTAL — VIDEO DARSLAR
# ══════════════════════════════════════════════════════════
DEFAULT_VIDEOS = [
    {"id":1,"title":"HTML & CSS Asoslari","desc":"Veb sahifa tuzilishini o'rganamiz","course":"Veb Dasturlash Pro","url":"https://www.youtube.com/embed/dQw4w9WgXcQ","video_type":"youtube","duration":"45:00","order":1,"teacher_id":1,"time":"2025-01-10","views":120},
    {"id":2,"title":"JavaScript ES6+","desc":"Zamonaviy JS sintaksisi","course":"Veb Dasturlash Pro","url":"https://www.youtube.com/embed/dQw4w9WgXcQ","video_type":"youtube","duration":"60:00","order":2,"teacher_id":1,"time":"2025-01-15","views":98},
    {"id":3,"title":"Python Asoslari","desc":"Python o'zgaruvchilar va funksiyalar","course":"Python & AI/ML","url":"https://www.youtube.com/embed/dQw4w9WgXcQ","video_type":"youtube","duration":"55:00","order":1,"teacher_id":2,"time":"2025-01-12","views":145},
]
DEFAULT_QUIZZES = [
    {"id":1,"title":"HTML Asoslari Testi","course":"Veb Dasturlash Pro","teacher_id":1,"time_limit":15,"published":True,"time":"2025-01-20",
     "questions":[
        {"q":"HTML nima?","options":["HyperText Markup Language","High Tech Modern Language","HyperText Modern Loader","High Text Markup Language"],"correct":0,"points":10},
        {"q":"CSS nimaga ishlatiladi?","options":["Kontent yaratish","Sahifa bezash","Ma'lumotlar saqlash","Server boshqarish"],"correct":1,"points":10},
        {"q":"<h1> tegi nimani anglatadi?","options":["Havola","Rasm","Eng katta sarlavha","Jadval"],"correct":2,"points":10},
     ]},
    {"id":2,"title":"Python Bilimlar Testi","course":"Python & AI/ML","teacher_id":2,"time_limit":20,"published":True,"time":"2025-01-22",
     "questions":[
        {"q":"Python da ro'yxat qanday belgilanadi?","options":["{}","()","[]","<>"],"correct":2,"points":10},
        {"q":"Python da izoh qanday yoziladi?","options":["// izoh","/* izoh */","# izoh","-- izoh"],"correct":2,"points":10},
        {"q":"print() funksiyasi nima qiladi?","options":["O'qiydi","Chiqaradi","Saqlaydi","O'chiradi"],"correct":1,"points":10},
     ]},
]
DEFAULT_MATERIALS = [
    {"id":1,"title":"HTML & CSS Qo'llanma (PDF)","course":"Veb Dasturlash Pro","type":"pdf","url":"#","desc":"To'liq HTML/CSS reference qo'llanma","teacher_id":1,"size":"2.4 MB","time":"2025-01-10","downloads":45},
    {"id":2,"title":"JavaScript Cheat Sheet","course":"Veb Dasturlash Pro","type":"pdf","url":"#","desc":"JS tezkor eslatma varag'i","teacher_id":1,"size":"800 KB","time":"2025-01-15","downloads":67},
    {"id":3,"title":"Python Kurs Slaydlari","course":"Python & AI/ML","type":"pptx","url":"#","desc":"Barcha darslar uchun prezentatsiyalar","teacher_id":2,"size":"5.1 MB","time":"2025-01-12","downloads":89},
]

XP_RULES = {"video":20,"homework":30,"material":10,"goal":100}
LEVEL_NAMES = [(0,"🌱 Yangi Boshlovchi"),(100,"📖 O'rganuvchi"),(300,"🚀 Rivojlanuvchi"),(600,"⭐ Malakali"),(1000,"💎 Expert"),(2000,"🔥 Usta"),(4000,"👑 Master")]
BADGE_NAMES = {
    "first_homework":"📝 Birinchi Vazifa","homework_master":"🏆 Vazifa Ustasi",
    "video_fan":"🎬 Video Muxlisi","bookworm":"📚 Kitobxon",
    "first_quiz":"🎯 Birinchi Test","quiz_star":"⭐ Test Yulduzi",
    "graduate":"🎓 Bitiruvchi","goal_getter":"🎯 Maqsadga Yetdi",
    "referral_king":"👑 Referal Shoh",
}

def get_xp_info(data, phone):
    xp_data = data.get('xp', {}).get(phone, {"xp":0,"level":0,"streak":0})
    xp = xp_data.get('xp', 0)
    level_name = LEVEL_NAMES[0][1]
    next_xp = LEVEL_NAMES[1][0]
    for i, (req, name) in enumerate(LEVEL_NAMES):
        if xp >= req:
            level_name = name
            next_xp = LEVEL_NAMES[i+1][0] if i+1 < len(LEVEL_NAMES) else req
    progress = min(100, int((xp / next_xp) * 100)) if next_xp > 0 else 100
    return {"xp":xp, "level_name":level_name, "next_xp":next_xp, "progress":progress, "streak":xp_data.get('streak',0)}

def add_xp(data, phone, amount, reason=""):
    xp_store = data.setdefault('xp', {})
    info = xp_store.get(phone, {"xp":0,"level":0,"streak":0})
    info['xp'] = info.get('xp',0) + amount
    xp_store[phone] = info
    add_notification(data, phone, f"⚡ +{amount} XP", reason or f"+{amount} XP qo'shildi", "xp")

def award_badge(data, phone, badge_key):
    badges = data.setdefault('badges', [])
    if not any(b['phone']==phone and b['badge']==badge_key for b in badges):
        badges.append({"phone":phone,"badge":badge_key,"date":datetime.now().strftime('%Y-%m-%d')})
        name = BADGE_NAMES.get(badge_key, badge_key)
        add_notification(data, phone, f"🏅 Yangi nishon!", f"{name} nishoni olindi!", "badge")

@app.route('/portal/videolar')
@student_required
def portal_videos():
    data = load_data()
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    all_videos = data.get('videos', DEFAULT_VIDEOS)
    my_videos = [v for v in all_videos if v['course'] in my_courses]
    progress_map = data.get('video_progress', {})
    # Attach progress
    for v in my_videos:
        key = f"{ph}-{v['id']}"
        v['_progress'] = progress_map.get(key, {})
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    return render_template('portal/videos.html',
        videos=my_videos, my_courses=my_courses,
        notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/video/<int:vid>')
@student_required
def portal_video_watch(vid):
    data = load_data()
    ph = session['student_phone']
    all_videos = data.get('videos', DEFAULT_VIDEOS)
    video = next((v for v in all_videos if v['id']==vid), None)
    if not video: return redirect(url_for('portal_videos'))
    # Check access
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    if video['course'] not in my_courses: return redirect(url_for('portal_videos'))
    # Mark progress
    key = f"{ph}-{vid}"
    prog = data.setdefault('video_progress', {})
    if key not in prog:
        prog[key] = {"watched": False, "percent": 0, "date": datetime.now().strftime('%Y-%m-%d')}
        # +XP first watch
        add_xp(data, ph, XP_RULES['video'], f"Video ko'rildi: {video['title']}")
        award_badge(data, ph, 'video_fan')
    video['views'] = video.get('views',0) + 1
    save_data(data)
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    related = [v for v in all_videos if v['course']==video['course'] and v['id']!=vid][:3]
    return render_template('portal/video_watch.html',
        video=video, related=related,
        watch_progress=prog.get(key,{}),
        notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/video/<int:vid>/done', methods=['POST'])
@student_required
def portal_video_done(vid):
    data = load_data()
    ph = session['student_phone']
    key = f"{ph}-{vid}"
    prog = data.setdefault('video_progress', {})
    prog[key] = {"watched": True, "percent": 100, "date": datetime.now().strftime('%Y-%m-%d')}
    save_data(data)
    return jsonify({"ok": True})

# ══════════════════════════════════════════════════════════
#  PORTAL — TESTLAR (QUIZ)
# ══════════════════════════════════════════════════════════
@app.route('/portal/testlar')
@student_required
def portal_quizzes():
    data = load_data()
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    all_quizzes = data.get('quizzes', DEFAULT_QUIZZES)
    my_quizzes = [q for q in all_quizzes if q['course'] in my_courses and q.get('published')]
    results = data.get('quiz_results', [])
    for q in my_quizzes:
        q['_result'] = next((r for r in results if r['quiz_id']==q['id'] and r['phone']==ph), None)
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    return render_template('portal/quizzes.html',
        quizzes=my_quizzes, notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/test/<int:qid>/boshlash')
@student_required
def portal_quiz_take(qid):
    data = load_data()
    ph = session['student_phone']
    all_quizzes = data.get('quizzes', DEFAULT_QUIZZES)
    quiz = next((q for q in all_quizzes if q['id']==qid and q.get('published')), None)
    if not quiz: return redirect(url_for('portal_quizzes'))
    # Already done?
    result = next((r for r in data.get('quiz_results',[]) if r['quiz_id']==qid and r['phone']==ph), None)
    if result: return redirect(url_for('portal_quiz_result', qid=qid))
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    pending_hw = 0
    return render_template('portal/quiz_take.html',
        quiz=quiz, notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/test/<int:qid>/topshir', methods=['POST'])
@student_required
def portal_quiz_submit(qid):
    data = load_data()
    ph = session['student_phone']
    all_quizzes = data.get('quizzes', DEFAULT_QUIZZES)
    quiz = next((q for q in all_quizzes if q['id']==qid), None)
    if not quiz: return redirect(url_for('portal_quizzes'))
    # Score answers
    answers = {}
    score = 0
    total = 0
    for i, question in enumerate(quiz.get('questions',[])):
        ans = request.form.get(f'q{i}', '')
        answers[str(i)] = ans
        total += question.get('points', 10)
        try:
            if int(ans) == question.get('correct', -1):
                score += question.get('points', 10)
        except: pass
    percent = int((score / total) * 100) if total > 0 else 0
    # Save result
    nid = data.get('next_quiz_result_id', 1)
    result = {
        "id": nid, "quiz_id": qid, "phone": ph,
        "name": session.get('student_name',''), "score": score,
        "total": total, "percent": percent, "answers": answers,
        "date": datetime.now().strftime('%Y-%m-%d %H:%M')
    }
    data.setdefault('quiz_results', []).insert(0, result)
    data['next_quiz_result_id'] = nid + 1
    # XP
    xp_earn = max(5, percent // 2)
    add_xp(data, ph, xp_earn, f"Test topshirildi: {quiz['title']} — {percent}%")
    award_badge(data, ph, 'first_quiz')
    if percent >= 90: award_badge(data, ph, 'quiz_star')
    save_data(data)
    return redirect(url_for('portal_quiz_result', qid=qid))

@app.route('/portal/test/<int:qid>/natija')
@student_required
def portal_quiz_result(qid):
    data = load_data()
    ph = session['student_phone']
    all_quizzes = data.get('quizzes', DEFAULT_QUIZZES)
    quiz = next((q for q in all_quizzes if q['id']==qid), None)
    if not quiz: return redirect(url_for('portal_quizzes'))
    result = next((r for r in data.get('quiz_results',[]) if r['quiz_id']==qid and r['phone']==ph), None)
    if not result: return redirect(url_for('portal_quizzes'))
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    pending_hw = 0
    return render_template('portal/quiz_result.html',
        quiz=quiz, result=result, notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

# ══════════════════════════════════════════════════════════
#  PORTAL — MATERIALLAR
# ══════════════════════════════════════════════════════════
@app.route('/portal/materiallar')
@student_required
def portal_materials():
    data = load_data()
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    all_mats = data.get('materials', DEFAULT_MATERIALS)
    my_mats = [m for m in all_mats if m['course'] in my_courses]
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    return render_template('portal/materials.html',
        materials=my_mats, notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/material/<int:mid>/yuklab')
@student_required
def portal_material_download(mid):
    data = load_data()
    ph = session['student_phone']
    all_mats = data.get('materials', DEFAULT_MATERIALS)
    mat = next((m for m in all_mats if m['id']==mid), None)
    if not mat: return redirect(url_for('portal_materials'))
    mat['downloads'] = mat.get('downloads',0) + 1
    add_xp(data, ph, XP_RULES['material'], f"Material yuklab olindi: {mat['title']}")
    award_badge(data, ph, 'bookworm')
    save_data(data)
    flash(f"✅ '{mat['title']}' yuklab olindi! +{XP_RULES['material']} XP", "success")
    return redirect(url_for('portal_materials'))

# ══════════════════════════════════════════════════════════
#  PORTAL — GAMIFIKATSIYA (XP / NISHONLAR)
# ══════════════════════════════════════════════════════════
@app.route('/portal/gamifikatsiya')
@student_required
def portal_gamification():
    data = load_data()
    ph = session['student_phone']
    xp_info = get_xp_info(data, ph)
    my_badges = [b for b in data.get('badges',[]) if b['phone']==ph]
    # Leaderboard position
    xp_map = data.get('xp', {})
    sorted_xp = sorted(xp_map.items(), key=lambda x: x[1].get('xp',0), reverse=True)
    my_rank = next((i+1 for i,(p,_) in enumerate(sorted_xp) if p==ph), '—')
    # All badges info
    all_badges = [{"key":k,"name":v,"earned":any(b['badge']==k for b in my_badges)} for k,v in BADGE_NAMES.items()]
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    return render_template('portal/gamification.html',
        xp_info=xp_info, my_badges=my_badges, all_badges=all_badges,
        my_rank=my_rank, levels=LEVEL_NAMES,
        notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

# ══════════════════════════════════════════════════════════
#  PORTAL — MAQSADLAR (GOALS)
# ══════════════════════════════════════════════════════════
@app.route('/portal/maqsadlar', methods=['GET','POST'])
@student_required
def portal_goals():
    data = load_data()
    ph = session['student_phone']
    if request.method == 'POST':
        nid = data.get('next_goal_id', 1)
        goal = {
            "id": nid, "phone": ph,
            "title":    request.form.get('title',''),
            "target":   int(request.form.get('target', 10)),
            "current":  0,
            "unit":     request.form.get('unit','soat'),
            "deadline": request.form.get('deadline',''),
            "done":     False,
            "created":  datetime.now().strftime('%Y-%m-%d'),
        }
        data.setdefault('goals',[]).insert(0, goal)
        data['next_goal_id'] = nid + 1
        save_data(data)
        flash("✅ Yangi maqsad qo'shildi!", "success")
        return redirect(url_for('portal_goals'))
    my_goals = [g for g in data.get('goals',[]) if g['phone']==ph]
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    return render_template('portal/goals.html',
        goals=my_goals, notif_count=len(notifs), pending_hw=pending_hw,
        today=datetime.now().strftime('%Y-%m-%d'),
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/maqsad/<int:gid>/yangilash', methods=['POST'])
@student_required
def portal_goal_update(gid):
    data = load_data()
    ph = session['student_phone']
    for g in data.get('goals',[]):
        if g['id']==gid and g['phone']==ph:
            g['current'] = min(g['target'], int(request.form.get('current', g['current'])))
            if g['current'] >= g['target'] and not g['done']:
                g['done'] = True
                add_xp(data, ph, XP_RULES['goal'], f"Maqsadga yetildi: {g['title']}")
                award_badge(data, ph, 'goal_getter')
            break
    save_data(data)
    return redirect(url_for('portal_goals'))

@app.route('/portal/maqsad/<int:gid>/ochir', methods=['POST'])
@student_required
def portal_goal_delete(gid):
    data = load_data()
    ph = session['student_phone']
    data['goals'] = [g for g in data.get('goals',[]) if not (g['id']==gid and g['phone']==ph)]
    save_data(data)
    return redirect(url_for('portal_goals'))

# ══════════════════════════════════════════════════════════
#  PORTAL — REFERAL TIZIMI
# ══════════════════════════════════════════════════════════
import random, string

def gen_referral_code(name):
    prefix = (name[:3] if name else 'ILM').upper()
    suffix = ''.join(random.choices(string.digits, k=4))
    return f"{prefix}{suffix}"

@app.route('/portal/referal')
@student_required
def portal_referral():
    data = load_data()
    ph = session['student_phone']
    referrals = data.get('referrals', [])
    my_ref = next((r for r in referrals if r['phone']==ph), None)
    if not my_ref:
        nid = data.get('next_referral_id', 1)
        my_ref = {"id":nid,"phone":ph,"name":session.get('student_name',''),
                  "code":gen_referral_code(session.get('student_name','')),"referred":[],"reward_used":False}
        referrals.insert(0, my_ref)
        data['referrals'] = referrals
        data['next_referral_id'] = nid + 1
        save_data(data)
    notifs = [n for n in data.get('notifications',[]) if n['phone']==ph and not n['read']]
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    my_courses = [e['course'] for e in enrollments]
    pending_hw = sum(1 for hw in data.get('homeworks',[])
        if hw.get('course','') in my_courses
        and not any(s['phone']==ph and s.get('done') for s in hw.get('submissions',[])))
    ref_count = len(my_ref.get('referred', []))
    if ref_count >= 3: award_badge(data, ph, 'referral_king'); save_data(data)
    return render_template('portal/referral.html',
        my_ref=my_ref, ref_count=ref_count,
        notif_count=len(notifs), pending_hw=pending_hw,
        student_name=session.get('student_name',''), year=datetime.now().year)

# ══════════════════════════════════════
#  ADMIN AUTH  (Multi-Role)
# ══════════════════════════════════════
ROLE_LABELS = {'superadmin':'Superadmin','manager':'Menejer','receptionist':'Resepshen'}
ROLE_COLORS = {'superadmin':'#4F46E5','manager':'#0D9488','receptionist':'#D97706'}

def get_admin_role():
    return session.get('admin_role','superadmin')

def role_can(section):
    """Check if current role can access a section"""
    role = get_admin_role()
    perms = {
        'superadmin': ['all'],
        'manager': ['dashboard','enrollments','students','finance','reports','notifications','bulk','announcements','attendance','search','leaderboard'],
        'receptionist': ['dashboard','enrollments','students','search','announcements','notifications'],
    }
    allowed = perms.get(role, [])
    return 'all' in allowed or section in allowed

@app.route('/control-4cab5d02b42fc18f/login', methods=['GET','POST'])
@limiter.limit("5 per minute")
def admin_login():
    error = None
    if request.method == 'POST':
        data = load_data()
        ensure_security_state(data)
        uname = request.form.get('username','').strip()
        pw = request.form.get('password','')
        user = next((u for u in get_admin_users(data)
                     if u.get('username') == uname and u.get('active') and verify_password(pw, u.get('password',''))), None)
        if user:
            session.clear()
            session['admin_logged_in'] = True
            session['admin_username']  = user.get('name', uname)
            session['admin_role']      = user.get('role','superadmin')
            session['admin_login']     = user.get('username', uname)
            session['admin_auth_token'] = password_session_token(user.get('password',''))
            session['session_created_at'] = datetime.now().timestamp()
            add_activity(data, "Admin kirdi", f"{user.get('name',uname)} ({user.get('role','')})", "login")
            save_data(data)
            return redirect(url_for('admin_dashboard'))
        error = "Login yoki parol noto'g'ri!"
    return render_template('admin/login.html', error=error)

@app.route('/control-4cab5d02b42fc18f/logout')
def admin_logout():
    session.pop('admin_logged_in',None)
    session.pop('admin_role',None)
    session.pop('admin_username',None)
    session.pop('admin_login',None)
    session.pop('admin_auth_token',None)
    return redirect(url_for('admin_login'))

# ══════════════════════════════════════
#  ADMIN DASHBOARD
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f')
@app.route('/control-4cab5d02b42fc18f/dashboard')
@admin_required
def admin_dashboard():
    data = load_data()
    enr = data['enrollments']
    today = datetime.now().strftime('%Y-%m-%d')
    active_t = [t for t in data.get('teachers',[]) if t.get('active')]
    # Revenue
    paid = [e for e in enr if e.get('payment_status')=='tolangan' and e['status']=='yozildi']
    total_revenue = sum(int(''.join(filter(str.isdigit, e.get('payment_amount') or e.get('monthly_fee','0').replace(',','')))) for e in paid if (e.get('payment_amount') or e.get('monthly_fee')))
    stats = {
        'total':len(enr), 'new':len([e for e in enr if e['status']=='yangi']),
        'enrolled':len([e for e in enr if e['status']=='yozildi']),
        'active_courses':len([c for c in data['courses'] if c.get('active')]),
        'teachers':len(active_t),
        'today':len([e for e in enr if e['time'].startswith(today)]),
        'payment_pending':len([e for e in enr if e.get('payment_status','tolanmagan')=='tolanmagan' and e['status']=='yozildi']),
        'revenue':f"{total_revenue:,}",
    }
    chart_labels,chart_values = [],[]
    for i in range(6,-1,-1):
        day=(datetime.now()-timedelta(days=i)).strftime('%Y-%m-%d')
        chart_labels.append((datetime.now()-timedelta(days=i)).strftime('%d/%m'))
        chart_values.append(len([e for e in enr if e['time'].startswith(day)]))
    course_stats = {}
    for e in enr: course_stats[e['course']]=course_stats.get(e['course'],0)+1
    top_courses = sorted(course_stats.items(), key=lambda x:x[1], reverse=True)[:5]
    # Monthly revenue (last 6 months)
    rev_labels, rev_values = [],[]
    for i in range(5,-1,-1):
        m = (datetime.now()-timedelta(days=30*i)).strftime('%Y-%m')
        lbl = (datetime.now()-timedelta(days=30*i)).strftime('%b %Y')
        month_rev = 0
        for p in data.get('payments',[]):
            if p.get('date','').startswith(m):
                try: month_rev += int(''.join(filter(str.isdigit, p.get('amount','0'))))
                except: pass
        rev_labels.append(lbl); rev_values.append(month_rev)
    return render_template('admin/dashboard.html',
        stats=stats, recent=enr[:6],
        chart_labels=json.dumps(chart_labels), chart_values=json.dumps(chart_values),
        rev_labels=json.dumps(rev_labels), rev_values=json.dumps(rev_values),
        top_courses=top_courses, activity=data.get('activity_log',[])[:10],
        announcements=data.get('announcements',[])[:4],
        admin_alert_counts=get_unread_admin_alert_counts(data),
        username=session.get('admin_username','Admin'))

# ══════════════════════════════════════
#  ADMIN FINANCE
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/moliya')
@admin_required
def admin_finance():
    data = load_data()
    enr = data['enrollments']
    enrolled = [e for e in enr if e['status']=='yozildi']
    paid = [e for e in enrolled if e.get('payment_status')=='tolangan']
    partial = [e for e in enrolled if e.get('payment_status')=='qisman']
    unpaid = [e for e in enrolled if e.get('payment_status','tolanmagan')=='tolanmagan']
    payments = data.get('payments',[])
    monthly = {}
    total_collected = expected = total_debt = total_consumed = 0
    finance_changed = False
    debtors = []
    for e in enrolled:
        course = next((c for c in data['courses'] if c['title'] == e['course']), None)
        before = json.dumps(e.get('payment_cycle', {}), ensure_ascii=False, sort_keys=True)
        snap = enrollment_finance_snapshot(e, course)
        after = json.dumps(e.get('payment_cycle', {}), ensure_ascii=False, sort_keys=True)
        if before != after:
            finance_changed = True
        e['_finance'] = snap
        expected += snap['monthly_due']
        total_debt += max(snap['debt_amount'], snap['outstanding_month'])
        total_consumed += snap['consumed_this_month']
        if snap['outstanding_month'] > 0 or snap['debt_amount'] > 0:
            debtors.append(e)
    if finance_changed:
        save_data(data)
    for p in payments:
        m = p.get('period') or p.get('date','')[:7]
        if m:
            monthly[m] = monthly.get(m,0) + parse_money(p.get('amount','0'))
    months_sorted = sorted(monthly.items(), reverse=True)[:6]
    total_collected = sum(monthly.values())
    debtors = sorted(debtors, key=lambda e: (e['_finance']['outstanding_month'] + e['_finance']['debt_amount']), reverse=True)
    return render_template('admin/finance.html',
        enrolled=enrolled, paid=paid, partial=partial, unpaid=unpaid,
        payments=payments[:20], months=months_sorted,
        total_collected=f"{total_collected:,}", expected=f"{expected:,}",
        total_debt=f"{total_debt:,}", total_consumed=f"{total_consumed:,}", debtors=debtors,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/moliya/tolov', methods=['POST'])
@admin_required
def admin_add_payment():
    data = load_data()
    eid = int(request.form.get('enrollment_id',0) or 0)
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if enroll:
        amount_raw = request.form.get('amount','')
        p = record_payment_for_enrollment(data, enroll, amount_raw, request.form.get('method','naqd'), request.form.get('note',''), session.get('admin_username','Admin'))
        finance = enrollment_finance_snapshot(enroll, next((c for c in data['courses'] if c['title']==enroll['course']), None))
        add_notification(data, enroll['phone'], "To'lov qabul qilindi",
                         f"Bu oy {p['amount']} so'm qabul qilindi. Qolgan qarzdorlik: {format_money(finance['outstanding_month'] + finance['debt_amount'])} so'm", "payment")
        add_activity(data, "To'lov qabul qilindi", f"{enroll['name']} — {p['amount']} so'm", "payment")
        save_data(data)
        flash("To'lov qabul qilindi!","success")
    return redirect(url_for('admin_finance'))

@app.route('/control-4cab5d02b42fc18f/moliya/eslatma/<int:eid>', methods=['POST'])
@admin_required
def admin_send_debt_reminder(eid):
    data = load_data()
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if not enroll:
        flash("O'quvchi topilmadi.", "error")
        return redirect(url_for('admin_finance'))
    finance = enrollment_finance_snapshot(enroll, next((c for c in data['courses'] if c['title']==enroll['course']), None))
    debt_total = finance['outstanding_month'] + finance['debt_amount']
    add_notification(data, enroll['phone'], "To'lov eslatmasi", f"Hurmatli {enroll['name']}, joriy oy uchun qarzdorligingiz {format_money(debt_total)} so'm. Iltimos, to'lovni yangilang.", 'payment')
    enroll.setdefault('payment_cycle', {})['reminder_sent_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')
    add_activity(data, "To'lov eslatmasi yuborildi", f"{enroll['name']} — {format_money(debt_total)} so'm", "payment")
    save_data(data)
    flash("To'lov eslatmasi yuborildi!", "success")
    return redirect(url_for('admin_finance'))

# ══════════════════════════════════════
#  ADMIN HOMEWORKS
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/vazifalar')
@admin_required
def admin_homeworks():
    data = load_data()
    homeworks = data.get('homeworks',[])
    for hw in homeworks:
        hw['_done_count'] = len([s for s in hw.get('submissions',[]) if s.get('done')])
        hw['_total'] = len([e for e in data['enrollments'] if e['course']==hw.get('course') and e['status']=='yozildi'])
    courses_list = [c['title'] for c in data['courses'] if c.get('active')]
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    return render_template('admin/homeworks.html',
        homeworks=homeworks, courses_list=courses_list, teachers_map=teachers_map,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/vazifalar/yangi', methods=['POST'])
@admin_required
def admin_add_homework():
    data = load_data()
    nid = data.get('next_homework_id',1)
    hw = {
        'id':nid, 'title':request.form.get('title',''),
        'description':request.form.get('description',''),
        'course':request.form.get('course',''),
        'due_date':request.form.get('due_date',''),
        'teacher_id': None,
        'created_by':'Admin',
        'time':datetime.now().strftime('%Y-%m-%d %H:%M'),
        'submissions':[]
    }
    data.setdefault('homeworks',[]).insert(0,hw)
    data['next_homework_id'] = nid+1
    for e in data['enrollments']:
        if e['course']==hw['course'] and e['status']=='yozildi':
            add_notification(data, e['phone'], "Yangi vazifa",
                             f"{hw['course']}: {hw['title']}", "homework")
    add_activity(data, "Vazifa qo'shildi", hw['title'], "homework")
    save_data(data)
    flash("Vazifa qo'shildi!","success")
    return redirect(url_for('admin_homeworks'))

@app.route('/control-4cab5d02b42fc18f/vazifalar/<int:hwid>/delete', methods=['POST'])
@admin_required
def admin_delete_homework(hwid):
    data = load_data()
    data['homeworks'] = [h for h in data.get('homeworks',[]) if h['id']!=hwid]
    save_data(data); flash("O'chirildi.","success")
    return redirect(url_for('admin_homeworks'))

# ══════════════════════════════════════
#  ADMIN CERTIFICATES
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/sertifikatlar')
@admin_required
def admin_certificates():
    data = load_data()
    certs = data.get('certificates',[])
    # Eligible students (progress >= 80 and status == yozildi and no cert yet)
    eligible = [e for e in data['enrollments']
                if e['status']=='yozildi' and e.get('progress',0)>=80 and not e.get('certificate_id')]
    return render_template('admin/certificates.html',
        certificates=certs, eligible=eligible,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/sertifikat/berish', methods=['POST'])
@admin_required
def admin_issue_certificate():
    data = load_data()
    eid = int(request.form.get('enrollment_id',0))
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if enroll and not enroll.get('certificate_id'):
        nid = data.get('next_certificate_id',1)
        cert_num = f"ILMNURI-{datetime.now().strftime('%Y')}-{nid:04d}"
        cert = {
            'id':nid, 'enrollment_id':eid,
            'phone':normalize_phone(enroll['phone']),
            'name':enroll['name'], 'course':enroll['course'],
            'number':cert_num,
            'date':datetime.now().strftime('%Y-%m-%d'),
            'issued_by':session.get('admin_username','Admin'),
            'note':request.form.get('note','')
        }
        data.setdefault('certificates',[]).insert(0,cert)
        data['next_certificate_id'] = nid+1
        enroll['certificate_id'] = nid
        if enroll.get('progress',0) < 100: enroll['progress'] = 100
        add_notification(data, enroll['phone'], "🏆 Sertifikat tayyor!",
                         f"{enroll['course']} kursini muvaffaqiyatli tugatdingiz! Sertifikat raqami: {cert_num}", "certificate")
        add_activity(data, "Sertifikat berildi", f"{enroll['name']} — {enroll['course']}", "certificate")
        save_data(data)
        flash(f"Sertifikat berildi! #{cert_num}","success")
    return redirect(url_for('admin_certificates'))

# ══════════════════════════════════════
#  ADMIN TEACHERS
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/ustozlar')
@admin_required
def admin_teachers():
    data = load_data()
    teachers = data.get('teachers',[])
    teacher_stats={}
    for e in data['enrollments']:
        tid=e.get('teacher_id')
        if tid:
            if tid not in teacher_stats: teacher_stats[tid]={'arizalar':0,'oquvchilar':0}
            teacher_stats[tid]['arizalar']+=1
            if e['status']=='yozildi': teacher_stats[tid]['oquvchilar']+=1
    course_counts={};
    for c in data['courses']:
        tid=c.get('teacher_id')
        if tid: course_counts[tid]=course_counts.get(tid,0)+1
    for t in teachers:
        t['_stats']=teacher_stats.get(t['id'],{'arizalar':0,'oquvchilar':0})
        t['_course_count']=course_counts.get(t['id'],0)
    return render_template('admin/teachers.html',teachers=teachers,username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/ustozlar/yangi', methods=['GET','POST'])
@admin_required
def admin_add_teacher():
    if request.method == 'POST':
        data = load_data()
        nid = data.get('next_teacher_id', len(data.get('teachers',[]))+1)
        try:
            teacher_photo = uploaded_image_to_data_uri(request.files.get('photo'))
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template('admin/teacher_form.html',teacher=None,action='yangi',username=session.get('admin_username','Admin'))
        t = {'id':nid,'name':request.form.get('name',''),'phone':request.form.get('phone',''),
             'email':request.form.get('email',''),'role':request.form.get('role',''),
             'company':request.form.get('company',''),'experience':request.form.get('experience',''),
             'bio':request.form.get('bio',''),'specialization':request.form.get('specialization',''),
             'icon':request.form.get('name','T')[0].upper(),
             'photo': teacher_photo,
             'rating':float(request.form.get('rating',5.0) or 5.0),
             'students_count':int(request.form.get('students_count',0) or 0),
             'courses_count':0,'salary':request.form.get('salary',''),
             'active':request.form.get('active')=='1',
             'joined':datetime.now().strftime('%Y-%m-%d'),
             'telegram':request.form.get('telegram',''),
             'portal_password':request.form.get('portal_password','ustoz123')}
        data.setdefault('teachers',[]).append(t)
        data['next_teacher_id']=nid+1
        add_activity(data,"Ustoz qo'shildi",t['name'],"teacher")
        save_data(data); flash(f"'{t['name']}' qo'shildi!","success")
        return redirect(url_for('admin_teachers'))
    return render_template('admin/teacher_form.html',teacher=None,action='yangi',username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/ustozlar/<int:tid>/tahrir', methods=['GET','POST'])
@admin_required
def admin_edit_teacher(tid):
    data = load_data()
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    if not teacher: return redirect(url_for('admin_teachers'))
    if request.method == 'POST':
        try:
            teacher_photo = uploaded_image_to_data_uri(request.files.get('photo'))
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template('admin/teacher_form.html',teacher=teacher,action='tahrir',username=session.get('admin_username','Admin'))
        for t in data['teachers']:
            if t['id']==tid:
                t.update({'name':request.form.get('name',t['name']),'phone':request.form.get('phone',t['phone']),
                    'email':request.form.get('email',t.get('email','')),'role':request.form.get('role',t['role']),
                    'company':request.form.get('company',t['company']),'experience':request.form.get('experience',t['experience']),
                    'bio':request.form.get('bio',t['bio']),'specialization':request.form.get('specialization',t['specialization']),
                    'icon':request.form.get('name',t['name'])[0].upper(),
                    'rating':float(request.form.get('rating',t.get('rating',5.0)) or 5.0),
                    'students_count':int(request.form.get('students_count',t.get('students_count',0)) or 0),
                    'salary':request.form.get('salary',t.get('salary','')),'active':request.form.get('active')=='1',
                    'telegram':request.form.get('telegram',t.get('telegram','')),
                    'portal_password':request.form.get('portal_password',t.get('portal_password','ustoz123'))})
                if teacher_photo:
                    t['photo'] = teacher_photo
                break
        add_activity(data,"Ustoz yangilandi",teacher['name'],"teacher")
        save_data(data); flash("Yangilandi!","success")
        return redirect(url_for('admin_teachers'))
    return render_template('admin/teacher_form.html',teacher=teacher,action='tahrir',username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/ustozlar/<int:tid>')
@admin_required
def admin_teacher_detail(tid):
    data = load_data()
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    if not teacher: return redirect(url_for('admin_teachers'))
    my_courses = [c for c in data['courses'] if c.get('teacher_id')==tid]
    my_students = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi']
    all_enr = [e for e in data['enrollments'] if e.get('teacher_id')==tid]
    return render_template('admin/teacher_detail.html',
        teacher=teacher,my_courses=my_courses,my_students=my_students,all_enrollments=all_enr,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/ustozlar/<int:tid>/delete', methods=['POST'])
@admin_required
def admin_delete_teacher(tid):
    data = load_data()
    t = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    for c in data['courses']:
        if c.get('teacher_id')==tid: c['teacher_id']=None
    data['teachers']=[x for x in data.get('teachers',[]) if x['id']!=tid]
    if t: add_activity(data,"Ustoz o'chirildi",t['name'],"teacher")
    save_data(data); flash("O'chirildi.","success")
    return redirect(url_for('admin_teachers'))

@app.route('/control-4cab5d02b42fc18f/ustozlar/<int:tid>/toggle', methods=['POST'])
@admin_required
def admin_toggle_teacher(tid):
    data = load_data()
    for t in data.get('teachers',[]):
        if t['id']==tid: t['active']=not t.get('active',True); break
    save_data(data); return redirect(url_for('admin_teachers'))

# ══════════════════════════════════════
#  ADMIN ENROLLMENTS
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/arizalar')
@admin_required
def admin_enrollments():
    data = load_data()
    if mark_admin_alerts_read(data, 'enrollments'):
        save_data(data)
    enr = data['enrollments']
    sf=request.args.get('status',''); cf=request.args.get('course','')
    q=request.args.get('q','').lower(); pf=request.args.get('payment','')
    filtered=enr
    if sf: filtered=[e for e in filtered if e['status']==sf]
    if cf: filtered=[e for e in filtered if e['course']==cf]
    if pf: filtered=[e for e in filtered if e.get('payment_status','tolanmagan')==pf]
    if q:  filtered=[e for e in filtered if q in e['name'].lower() or q in e['phone']]
    return render_template('admin/enrollments.html',
        enrollments=filtered, courses_list=sorted(set(e['course'] for e in enr)),
        teachers_map={t['id']:t for t in data.get('teachers',[])},
        status_filter=sf, course_filter=cf, search=q, payment_filter=pf,
        total=len(enr), username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/arizalar/<int:eid>')
@admin_required
def admin_enrollment_detail(eid):
    data = load_data()
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if not enroll: flash('Topilmadi.','error'); return redirect(url_for('admin_enrollments'))
    course = next((c for c in data['courses'] if c['title']==enroll['course']), None)
    tid = enroll.get('teacher_id') or (course.get('teacher_id') if course else None)
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None) if tid else None
    all_teachers = [t for t in data.get('teachers',[]) if t.get('active')]
    account, changed = ensure_student_account(data, enroll.get('phone',''), name=enroll.get('name',''))
    finance = enrollment_finance_snapshot(enroll, course)
    # Get student photo
    student_photo = account.get('photo', '') or enroll.get('photo', '')
    if changed:
        save_data(data)
    return render_template('admin/enrollment_detail.html',
        enroll=enroll, course=course, teacher=teacher, all_teachers=all_teachers,
        username=session.get('admin_username','Admin'), finance=finance,
        student_account=account, portal_temp_code=account.get('temp_code_plain',''),
        student_photo=student_photo)


@app.route('/control-4cab5d02b42fc18f/arizalar/<int:eid>/portal-access/unlock', methods=['POST'])
@admin_required
def admin_unlock_student_portal_access(eid):
    data = load_data()
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if not enroll:
        flash('Topilmadi.','error')
        return redirect(url_for('admin_enrollments'))
    account, _ = ensure_student_account(data, enroll.get('phone',''), name=enroll.get('name',''))
    unlock_student_account(account)
    save_data(data)
    flash("O'quvchi akkaunti blokdan chiqarildi.", "success")
    return redirect(url_for('admin_enrollment_detail', eid=eid))


@app.route('/control-4cab5d02b42fc18f/arizalar/<int:eid>/portal-access/reset', methods=['POST'])
@admin_required
def admin_reset_student_portal_access(eid):
    data = load_data()
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if not enroll:
        flash('Topilmadi.','error')
        return redirect(url_for('admin_enrollments'))
    account, _ = ensure_student_account(data, enroll.get('phone',''), name=enroll.get('name',''))
    reset_student_temp_code(account)
    save_data(data)
    flash("O'quvchi uchun yangi vaqtinchalik kod yaratildi.", "success")
    return redirect(url_for('admin_enrollment_detail', eid=eid))

@app.route('/control-4cab5d02b42fc18f/arizalar/<int:eid>/update', methods=['POST'])
@admin_required
def admin_update_enrollment(eid):
    data = load_data()
    for e in data['enrollments']:
        if e['id']==eid:
            old_status = e['status']
            e['status']=request.form.get('status',e['status'])
            e['contacted']=request.form.get('contacted')=='1'
            e['note']=request.form.get('note',e.get('note',''))
            e['admin_message']=request.form.get('admin_message',e.get('admin_message',''))
            e['progress']=int(request.form.get('progress',e.get('progress',0)) or 0)
            e['lessons_done']=int(request.form.get('lessons_done',e.get('lessons_done',0)) or 0)
            e['attendance']=int(request.form.get('attendance',e.get('attendance',0)) or 0)
            e['start_date']=request.form.get('start_date',e.get('start_date',''))
            e['payment_status']=request.form.get('payment_status',e.get('payment_status','tolanmagan'))
            e['payment_amount']=request.form.get('payment_amount',e.get('payment_amount',''))
            e['payment_note']=request.form.get('payment_note',e.get('payment_note',''))
            cycle = ensure_payment_cycle(e, next((c for c in data['courses'] if c['title']==e['course']), None))
            manual_paid = parse_money(request.form.get('payment_amount', e.get('payment_amount','')))
            if manual_paid and manual_paid != cycle.get('paid_this_month', 0):
                cycle['paid_this_month'] = manual_paid
                ensure_payment_cycle(e, next((c for c in data['courses'] if c['title']==e['course']), None))
            old_teacher_id = e.get('teacher_id')
            tid_raw=request.form.get('teacher_id','')
            if tid_raw and tid_raw.isdigit():
                e['teacher_id']=int(tid_raw)
            grade_text=request.form.get('new_grade','').strip()
            if grade_text:
                e.setdefault('grades',[]).append({'text':grade_text,'score':request.form.get('new_score',''),'date':datetime.now().strftime('%Y-%m-%d')})
            
            # Handle student photo upload/delete
            delete_photo = request.form.get('delete_photo') == '1'
            if delete_photo:
                # Remove photo from enrollment
                if 'photo' in e:
                    del e['photo']
                # Also remove from student account
                account, _ = ensure_student_account(data, e.get('phone',''), name=e.get('name',''))
                if 'photo' in account:
                    del account['photo']
                flash("Profil rasmi o'chirildi!", "success")
            else:
                # Try to upload new photo
                try:
                    student_photo = uploaded_image_to_data_uri(request.files.get('student_photo'))
                    if student_photo:
                        e['photo'] = student_photo
                        # Also update in student account
                        account, _ = ensure_student_account(data, e.get('phone',''), name=e.get('name',''))
                        account['photo'] = student_photo
                        flash("Profil rasmi yangilandi!", "success")
                except ValueError as exc:
                    flash(str(exc), "error")
            
            teacher_changed = bool(tid_raw and str(old_teacher_id or '') != str(e.get('teacher_id') or ''))
            if old_status!=e['status']:
                add_activity(data,"Holat yangilandi",f"{e['name']} — {e['status']}","update")
                if e['status']=='yozildi' and not e.get('start_date'):
                    e['start_date']=datetime.now().strftime('%Y-%m-%d')
                add_notification(data, e['phone'], "Ariza holati o'zgardi",
                                 f"Sizning '{e['course']}' kursiga arizangiz holati: {e['status']}", "status")
                if e.get('teacher_id'):
                    add_teacher_notification(data, e.get('teacher_id'), "Ariza holati yangilandi", f"{e['name']} — {e['course']} ({e['status']})", 'status', 'students')
            if teacher_changed and e.get('teacher_id'):
                add_teacher_notification(data, e.get('teacher_id'), "Sizga o'quvchi biriktirildi", f"{e['name']} — {e['course']}", 'assignment', 'students')
            if e.get('admin_message') and e['admin_message'] != request.form.get('_old_msg',''):
                add_notification(data, e['phone'], "Admin xabari", e['admin_message'][:80], "message")
            break
    save_data(data); flash("Saqlandi!","success")
    return redirect(url_for('admin_enrollment_detail', eid=eid))

@app.route('/control-4cab5d02b42fc18f/arizalar/<int:eid>/delete', methods=['POST'])
@admin_required
def admin_delete_enrollment(eid):
    data = load_data()
    data['enrollments']=[e for e in data['enrollments'] if e['id']!=eid]
    save_data(data); flash("O'chirildi.","success")
    return redirect(url_for('admin_enrollments'))

# ══════════════════════════════════════
#  ADMIN STUDENTS + ANNOUNCEMENTS + COURSES
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/oquvchilar')
@admin_required
def admin_students():
    data = load_data()
    students=[e for e in data['enrollments'] if e['status']=='yozildi']
    cf=request.args.get('course',''); tf=request.args.get('teacher','')
    q=request.args.get('q','').lower(); pf=request.args.get('payment','')
    if cf: students=[s for s in students if s['course']==cf]
    if pf: students=[s for s in students if s.get('payment_status','tolanmagan')==pf]
    if tf and tf.isdigit(): students=[s for s in students if s.get('teacher_id')==int(tf)]
    if q: students=[s for s in students if q in s['name'].lower() or q in s['phone']]
    courses_list=sorted(set(e['course'] for e in data['enrollments'] if e['status']=='yozildi'))
    return render_template('admin/students.html',
        students=students,courses_list=courses_list,
        teachers_map={t['id']:t for t in data.get('teachers',[])},
        active_teachers=[t for t in data.get('teachers',[]) if t.get('active')],
        course_filter=cf, teacher_filter=tf, search=q, payment_filter=pf,
        username=session.get('admin_username','Admin'), has_photo=True)

@app.route('/control-4cab5d02b42fc18f/elonlar', methods=['GET','POST'])
@admin_required
def admin_announcements():
    data = load_data()
    if request.method == 'POST':
        nid=data.get('next_announcement_id',1)
        ann={'id':nid,'title':request.form.get('title',''),'body':request.form.get('body',''),
             'target':request.form.get('target','all'),'course':request.form.get('course',''),
             'type':request.form.get('type','info'),'time':datetime.now().strftime('%Y-%m-%d %H:%M'),
             'author':session.get('admin_username','Admin')}
        data.setdefault('announcements',[]).insert(0,ann)
        data['next_announcement_id']=nid+1
        # Notify relevant students
        for e in data['enrollments']:
            if e['status']=='yozildi':
                if ann['target']=='all' or e['course']==ann['course']:
                    add_notification(data,e['phone'],f"📢 {ann['title']}",ann['body'][:80],"announcement")
        add_activity(data,"E'lon joylashtirildi",ann['title'],"announce")
        save_data(data); flash("E'lon joylashtirildi!","success")
        return redirect(url_for('admin_announcements'))
    courses_list=[c['title'] for c in data['courses'] if c.get('active')]
    return render_template('admin/announcements.html',
        announcements=data.get('announcements',[]),courses_list=courses_list,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/elonlar/<int:aid>/delete', methods=['POST'])
@admin_required
def admin_delete_announcement(aid):
    data=load_data()
    data['announcements']=[a for a in data.get('announcements',[]) if a['id']!=aid]
    save_data(data); flash("O'chirildi.","success")
    return redirect(url_for('admin_announcements'))

@app.route('/control-4cab5d02b42fc18f/kurslar')
@admin_required
def admin_courses():
    data=load_data()
    return render_template('admin/courses.html',courses=data['courses'],
        teachers_map={t['id']:t for t in data.get('teachers',[])},
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/kurslar/yangi', methods=['GET','POST'])
@admin_required
def admin_add_course():
    data=load_data()
    if request.method=='POST':
        nid=data.get('next_course_id',len(data['courses'])+1)
        tid_raw=request.form.get('teacher_id','')
        c={'id':nid,'title':request.form.get('title',''),'subtitle':request.form.get('subtitle',''),
           'description':request.form.get('description',''),'duration':request.form.get('duration',''),
           'lessons':int(request.form.get('lessons',0) or 0),'students':int(request.form.get('students',0) or 0),
           'price':request.form.get('price',''),'level':request.form.get('level',"Boshlang'ich"),
           'icon':request.form.get('icon','📚'),'category':request.form.get('category',''),
           'schedule':request.form.get('schedule',''),'active':request.form.get('active')=='1',
           'teacher_id':int(tid_raw) if tid_raw.isdigit() else None}
        data['courses'].append(c); data['next_course_id']=nid+1
        add_activity(data,"Kurs qo'shildi",c['title'],"course")
        save_data(data); flash(f"'{c['title']}' qo'shildi!","success")
        return redirect(url_for('admin_courses'))
    return render_template('admin/course_form.html',course=None,action='yangi',
        active_teachers=[t for t in data.get('teachers',[]) if t.get('active')],
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/kurslar/<int:cid>/tahrir', methods=['GET','POST'])
@admin_required
def admin_edit_course(cid):
    data=load_data()
    course=next((c for c in data['courses'] if c['id']==cid),None)
    if not course: return redirect(url_for('admin_courses'))
    if request.method=='POST':
        tid_raw=request.form.get('teacher_id','')
        for c in data['courses']:
            if c['id']==cid:
                c.update({'title':request.form.get('title',c['title']),'subtitle':request.form.get('subtitle',c['subtitle']),
                    'description':request.form.get('description',c['description']),'duration':request.form.get('duration',c['duration']),
                    'lessons':int(request.form.get('lessons',c['lessons']) or c['lessons']),
                    'students':int(request.form.get('students',c['students']) or c['students']),
                    'price':request.form.get('price',c['price']),'level':request.form.get('level',c['level']),
                    'icon':request.form.get('icon',c['icon']),'category':request.form.get('category',c['category']),
                    'schedule':request.form.get('schedule',c.get('schedule','')),'active':request.form.get('active')=='1',
                    'teacher_id':int(tid_raw) if tid_raw.isdigit() else None}); break
        add_activity(data,"Kurs yangilandi",course['title'],"course")
        save_data(data); flash("Yangilandi!","success")
        return redirect(url_for('admin_courses'))
    return render_template('admin/course_form.html',course=course,action='tahrir',
        active_teachers=[t for t in data.get('teachers',[]) if t.get('active')],
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/kurslar/<int:cid>/delete', methods=['POST'])
@admin_required
def admin_delete_course(cid):
    data=load_data()
    c=next((c for c in data['courses'] if c['id']==cid),None)
    data['courses']=[x for x in data['courses'] if x['id']!=cid]
    if c: add_activity(data,"Kurs o'chirildi",c['title'],"course")
    save_data(data); flash("O'chirildi.","success")
    return redirect(url_for('admin_courses'))

@app.route('/control-4cab5d02b42fc18f/kurslar/<int:cid>/toggle', methods=['POST'])
@admin_required
def admin_toggle_course(cid):
    data=load_data()
    for c in data['courses']:
        if c['id']==cid: c['active']=not c.get('active',True); break
    save_data(data); return redirect(url_for('admin_courses'))

@app.route('/control-4cab5d02b42fc18f/sozlamalar', methods=['GET','POST'])
@admin_required
def admin_settings():
    data=load_data(); success=error=None
    if request.method=='POST':
        ensure_security_state(data)
        cp=request.form.get('current_password',''); np_=request.form.get('new_password',''); cn=request.form.get('confirm_password','')
        if not verify_password(cp, data['admin'].get('password','')):
            error="Joriy parol noto'g'ri!"
        elif np_!=cn:
            error="Yangi parollar mos emas!"
        elif len(np_)<8:
            error="Parol kamida 8 ta belgi bo'lishi kerak!"
        elif np_.strip() != np_:
            error="Parol boshida yoki oxirida bo'sh joy bo'lmasin!"
        elif np_.lower() in {'admin123','password','12345678'}:
            error="Bunday oson parolni ishlatib bo'lmaydi!"
        else:
            new_hash = hash_password(np_)
            data['admin']['password']=new_hash
            for u in data.get('admin_users',[]):
                if u.get('role') == 'superadmin' or u.get('username') == data['admin'].get('username'):
                    u['password'] = new_hash
                    u['active'] = True
            save_data(data)
            session['admin_auth_token'] = password_session_token(new_hash)
            success="Parol o'zgartirildi!"
    return render_template('admin/settings.html',success=success,error=error,
        admin=data['admin'],username=session.get('admin_username','Admin'))

@app.route('/api/admin/stats')
@admin_required
def api_stats():
    data=load_data(); enr=data['enrollments']; today=datetime.now().strftime('%Y-%m-%d')
    return jsonify({'total':len(enr),'new':len([e for e in enr if e['status']=='yangi']),
                    'today':len([e for e in enr if e['time'].startswith(today)])})

# ══════════════════════════════════════
#  NEW ROUTES v7.1
# ══════════════════════════════════════

# --- STUDENT: Rate teacher/course ---
@app.route('/portal/reyting/<int:eid>', methods=['POST'])
@student_required
def portal_rate(eid):
    data = load_data()
    ph = session['student_phone']
    enroll = next((e for e in data['enrollments'] if e['id']==eid and normalize_phone(e['phone'])==ph), None)
    if enroll:
        enroll['rating'] = int(request.form.get('rating', 5))
        enroll['rating_comment'] = request.form.get('comment', '')
        enroll['rating_date'] = datetime.now().strftime('%Y-%m-%d')
        # Update teacher average rating
        tid = enroll.get('teacher_id')
        if tid:
            teacher_ratings = [e.get('rating') for e in data['enrollments']
                               if e.get('teacher_id')==tid and e.get('rating')]
            if teacher_ratings:
                avg = round(sum(teacher_ratings)/len(teacher_ratings), 1)
                for t in data.get('teachers', []):
                    if t['id']==tid: t['rating']=avg; break
        save_data(data)
        flash("Reytingiz qabul qilindi! Rahmat ⭐", "success")
    return redirect(url_for('portal_enrollment', eid=eid))

# --- STUDENT: Send message to teacher ---
@app.route('/portal/xabar/<int:eid>', methods=['POST'])
@student_required
def portal_send_message(eid):
    data = load_data()
    ph = session['student_phone']
    enroll = next((e for e in data['enrollments'] if e['id']==eid and normalize_phone(e['phone'])==ph), None)
    if enroll:
        msg_text = request.form.get('message','').strip()
        if msg_text:
            enroll.setdefault('student_messages', []).append({
                'text': msg_text,
                'from': 'student',
                'name': session.get('student_name','O\'quvchi'),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            # Notify teacher via activity log
            add_activity(data, "O'quvchi xabari", f"{enroll['name']}: {msg_text[:40]}", "message")
            save_data(data)
            flash("Xabar yuborildi! ✉️", "success")
    return redirect(url_for('portal_enrollment', eid=eid))

# --- ADMIN: Global search ---
@app.route('/control-4cab5d02b42fc18f/qidiruv')
@admin_required
def admin_search():
    data = load_data()
    q = request.args.get('q','').lower().strip()
    results = {'enrollments':[], 'teachers':[], 'courses':[], 'payments':[]}
    if q:
        results['enrollments'] = [e for e in data['enrollments']
            if q in e['name'].lower() or q in e['phone'] or q in e['course'].lower()][:10]
        results['teachers'] = [t for t in data.get('teachers',[])
            if q in t['name'].lower() or q in t.get('role','').lower()][:5]
        results['courses'] = [c for c in data['courses']
            if q in c['title'].lower() or q in c.get('category','').lower()][:5]
        results['payments'] = [p for p in data.get('payments',[])
            if q in p.get('name','').lower() or q in p.get('course','').lower()][:5]
    return render_template('admin/search.html', q=q, results=results,
                           username=session.get('admin_username','Admin'))


@app.route('/api/admin/notification-summary')
@admin_required
def api_admin_notification_summary():
    data = load_data()
    counts = get_unread_admin_alert_counts(data)
    recent = [n for n in data.get('admin_alerts', []) if not n.get('read')][:5]
    return jsonify({'counts': counts, 'recent': recent, 'total': sum(counts.values())})


@app.route('/api/portal/notification-summary')
@student_required
def api_portal_notification_summary():
    data = load_data()
    counts = get_portal_notification_counts(data, session.get('student_phone'))
    ph = normalize_phone(session.get('student_phone'))
    recent = [n for n in data.get('notifications', []) if n.get('phone') == ph and not n.get('read')][:5]
    return jsonify({'counts': counts, 'recent': recent, 'total': counts.get('notifications', 0)})


@app.route('/api/ustoz/notification-summary')
@teacher_required
def api_ustoz_notification_summary():
    data = load_data()
    tid = session.get('teacher_id')
    counts = get_teacher_notification_counts(data, tid)
    recent = [n for n in data.get('teacher_notifications', []) if int(n.get('teacher_id', 0) or 0) == int(tid or 0) and not n.get('read')][:5]
    return jsonify({'counts': counts, 'recent': recent, 'total': counts.get('notifications', 0)})


# --- ADMIN: Notifications center ---
@app.route('/control-4cab5d02b42fc18f/bildirishnomalar')
@admin_required
def admin_notifications():
    data = load_data()
    notifs = data.get('notifications', [])
    types = request.args.get('type','')
    if types: notifs = [n for n in notifs if n.get('type')==types]
    return render_template('admin/notifications.html', notifications=notifs[:50],
                           type_filter=types,
                           username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/bildirishnomalar/send', methods=['POST'])
@admin_required
def admin_send_notification():
    data = load_data()
    target = request.form.get('target','all')
    title = request.form.get('title','')
    body = request.form.get('body','')
    if target == 'all':
        for e in data['enrollments']:
            if e['status']=='yozildi':
                add_notification(data, e['phone'], title, body, 'admin')
    else:
        enroll = next((e for e in data['enrollments'] if str(e['id'])==target), None)
        if enroll:
            add_notification(data, enroll['phone'], title, body, 'admin')
    save_data(data)
    flash(f"Bildirishnoma yuborildi!", "success")
    return redirect(url_for('admin_notifications'))

# --- ADMIN: Leaderboard ---
@app.route('/control-4cab5d02b42fc18f/leaderboard')
@admin_required
def admin_leaderboard():
    data = load_data()
    students = [e for e in data['enrollments'] if e['status']=='yozildi']
    # Sort by composite score: progress*0.5 + attendance*0.3 + grades_avg*0.2
    for s in students:
        grades = s.get('grades',[])
        grade_avg = 0
        if grades:
            scores = [int(g['score']) for g in grades if str(g.get('score','')).isdigit()]
            grade_avg = sum(scores)/len(scores) if scores else 0
        s['_score'] = int(s.get('progress',0)*0.5 + s.get('attendance',0)*0.3 + grade_avg*0.2)
        s['_grade_avg'] = round(grade_avg,1)
    top = sorted(students, key=lambda x: x['_score'], reverse=True)
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    return render_template('admin/leaderboard.html', students=top,
                           teachers_map=teachers_map,
                           username=session.get('admin_username','Admin'))

# --- ADMIN: Reports + CSV export ---
@app.route('/control-4cab5d02b42fc18f/hisobotlar')
@admin_required
def admin_reports():
    data = load_data()
    enr = data['enrollments']
    enrolled = [e for e in enr if e['status']=='yozildi']
    # Course stats
    course_stats = {}
    for e in enr:
        cs = course_stats.setdefault(e['course'], {'total':0,'enrolled':0,'paid':0,'avg_progress':0,'progresses':[]})
        cs['total'] += 1
        if e['status']=='yozildi':
            cs['enrolled'] += 1
            cs['progresses'].append(e.get('progress',0))
            if e.get('payment_status')=='tolangan': cs['paid'] += 1
    for cs in course_stats.values():
        cs['avg_progress'] = int(sum(cs['progresses'])/len(cs['progresses'])) if cs['progresses'] else 0
    # Teacher stats
    teacher_stats = {}
    for e in enrolled:
        tid = e.get('teacher_id')
        if tid:
            ts = teacher_stats.setdefault(tid, {'students':0,'avg_progress':0,'progresses':[],'paid':0})
            ts['students'] += 1
            ts['progresses'].append(e.get('progress',0))
            if e.get('payment_status')=='tolangan': ts['paid'] += 1
    for ts in teacher_stats.values():
        ts['avg_progress'] = int(sum(ts['progresses'])/len(ts['progresses'])) if ts['progresses'] else 0
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    # Monthly enrollments
    monthly_enr = {}
    for e in enr:
        m = e['time'][:7]
        monthly_enr[m] = monthly_enr.get(m,0)+1
    months = sorted(monthly_enr.items())[-6:]
    return render_template('admin/reports.html',
        course_stats=sorted(course_stats.items(), key=lambda x:x[1]['enrolled'], reverse=True),
        teacher_stats=teacher_stats, teachers_map=teachers_map,
        monthly=months, total_enr=len(enr), total_enrolled=len(enrolled),
        username=session.get('admin_username','Admin'))

# --- ADMIN: CSV export ---
@app.route('/control-4cab5d02b42fc18f/export/csv')
@admin_required
def admin_export_csv():
    from flask import Response
    data = load_data()
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    lines = ["ID,Ism,Telefon,Kurs,Holat,To'lov,Progress,Davomat,Ustoz,Sana"]
    for e in data['enrollments']:
        t = teachers_map.get(e.get('teacher_id',''))
        tn = t['name'] if t else ''
        lines.append(f"{e['id']},{e['name']},{e['phone']},{e['course']},{e['status']},{e.get('payment_status','')},{e.get('progress',0)},{e.get('attendance',0)},{tn},{e['time'][:10]}")
    csv = '\n'.join(lines)
    return Response(csv, mimetype='text/csv',
                    headers={"Content-Disposition":"attachment;filename=oquvchilar.csv"})

# --- USTOZ: Profile page ---
@app.route('/ustoz/profil', methods=['GET','POST'])
@teacher_required
def ustoz_profile():
    data = load_data()
    tid = session['teacher_id']
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    if not teacher: return redirect(url_for('ustoz_logout'))
    if request.method == 'POST':
        try:
            teacher_photo = uploaded_image_to_data_uri(request.files.get('photo'))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for('ustoz_profile'))
        for t in data['teachers']:
            if t['id'] == tid:
                if request.form.get('bio'): t['bio'] = request.form.get('bio')
                if request.form.get('telegram'): t['telegram'] = request.form.get('telegram')
                if teacher_photo:
                    t['photo'] = teacher_photo
                new_pw = request.form.get('new_password','').strip()
                curr_pw = request.form.get('current_password','')
                if new_pw:
                    if curr_pw != t.get('portal_password','ustoz123'):
                        flash("Joriy parol noto'g'ri!", "error")
                        return redirect(url_for('ustoz_profile'))
                    t['portal_password'] = new_pw
                break
        save_data(data)
        session['teacher_name'] = teacher['name']
        flash("Profil yangilandi!", "success")
        return redirect(url_for('ustoz_profile'))
    # Get ratings from students
    my_enrollments = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e.get('rating')]
    ratings_distribution = {1:0, 2:0, 3:0, 4:0, 5:0}
    for e in my_enrollments:
        r = e.get('rating',5)
        if r in ratings_distribution: ratings_distribution[r] += 1
    return render_template('ustoz/profile.html',
        teacher=teacher, ratings=my_enrollments,
        ratings_distribution=ratings_distribution,
        teacher_name=session.get('teacher_name',''))

# --- ADMIN: Reply to student message ---
@app.route('/control-4cab5d02b42fc18f/arizalar/<int:eid>/xabar', methods=['POST'])
@admin_required
def admin_reply_message(eid):
    data = load_data()
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if enroll:
        msg = request.form.get('message','').strip()
        if msg:
            enroll.setdefault('student_messages',[]).append({
                'text': msg, 'from': 'admin',
                'name': session.get('admin_username','Admin'),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            add_notification(data, enroll['phone'], "Admin xabari", msg[:80], "message")
            save_data(data)
            flash("Xabar yuborildi!", "success")
    return redirect(url_for('admin_enrollment_detail', eid=eid))

# ══════════════════════════════════════
#  CHAT TIZIMI (Student ↔ Teacher/Admin)
# ══════════════════════════════════════
@app.route('/portal/chat')
@student_required
def portal_chat():
    data = load_data()
    ph = session['student_phone']
    changed = False
    for n in data.get('notifications', []):
        if n.get('phone') == ph and n.get('type') == 'message' and not n.get('read'):
            n['read'] = True
            changed = True
    if changed:
        save_data(data)
    enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph]
    teachers_map = {t['id']: t for t in data.get('teachers',[])}
    return render_template('portal/chat.html',
        enrollments=enrollments, teachers_map=teachers_map,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/portal/chat/<int:eid>', methods=['GET','POST'])
@student_required
def portal_chat_detail(eid):
    data = load_data()
    ph = session['student_phone']
    enroll = next((e for e in data['enrollments']
                   if e['id']==eid and normalize_phone(e['phone'])==ph), None)
    if not enroll: return redirect(url_for('portal_chat'))
    if request.method == 'POST':
        msg = request.form.get('message','').strip()
        if msg:
            enroll.setdefault('student_messages',[]).append({
                'text': msg, 'from': 'student',
                'name': session.get('student_name','O\'quvchi'),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            teacher = next((t for t in data.get('teachers',[]) if t['id']==enroll.get('teacher_id')), None)
            add_notification(data, ph, "Yangi xabar yuborildi",
                             f"{enroll['course']} — {msg[:60]}", "message")
            if teacher:
                _sname2 = session.get("student_name", "O'quvchi")
                add_teacher_notification(data, teacher.get('id'), "O'quvchidan yangi xabar", f"{_sname2}: {msg[:60]}", 'message', 'chat')
            save_data(data)
        return redirect(url_for('portal_chat_detail', eid=eid))
    course = next((c for c in data['courses'] if c['title']==enroll['course']), None)
    teacher = next((t for t in data.get('teachers',[]) if t['id']==enroll.get('teacher_id')), None)
    messages = enroll.get('student_messages',[])
    return render_template('portal/chat_detail.html',
        enroll=enroll, course=course, teacher=teacher,
        messages=messages,
        student_name=session.get('student_name',''), year=datetime.now().year)

# Ustoz chat reply
@app.route('/ustoz/chat')
@teacher_required
def ustoz_chat():
    data = load_data()
    tid = session['teacher_id']
    if mark_teacher_notifications_read(data, tid, 'chat'):
        save_data(data)
    # All students with messages
    students_with_msgs = []
    for e in data['enrollments']:
        if e.get('teacher_id')==tid and e.get('student_messages'):
            unread = len([m for m in e['student_messages'] if m['from']=='student' and not m.get('read')])
            students_with_msgs.append({**e, '_unread': unread})
    students_with_msgs.sort(key=lambda x: x.get('student_messages',[''])[-1].get('time','') if x.get('student_messages') else '', reverse=True)
    return render_template('ustoz/chat.html',
        students=students_with_msgs,
        teacher_name=session.get('teacher_name',''))

@app.route('/ustoz/chat/<int:eid>', methods=['GET','POST'])
@teacher_required
def ustoz_chat_detail(eid):
    data = load_data()
    tid = session['teacher_id']
    enroll = next((e for e in data['enrollments']
                   if e['id']==eid and e.get('teacher_id')==tid), None)
    if not enroll: return redirect(url_for('ustoz_chat'))
    if request.method == 'POST':
        msg = request.form.get('message','').strip()
        if msg:
            enroll.setdefault('student_messages',[]).append({
                'text': msg, 'from': 'teacher',
                'name': session.get('teacher_name','Ustoz'),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            add_notification(data, enroll['phone'], "Ustoz xabari",
                             f"{session.get('teacher_name','Ustoz')}: {msg[:60]}", "message")
            save_data(data)
        return redirect(url_for('ustoz_chat_detail', eid=eid))
    # Mark messages as read
    for m in enroll.get('student_messages',[]):
        if m['from']=='student': m['read'] = True
    save_data(data)
    return render_template('ustoz/chat_detail.html',
        enroll=enroll, messages=enroll.get('student_messages',[]),
        teacher_name=session.get('teacher_name',''))

# Admin chat view
@app.route('/control-4cab5d02b42fc18f/chat/<int:eid>', methods=['GET','POST'])
@admin_required
def admin_chat(eid):
    data = load_data()
    enroll = next((e for e in data['enrollments'] if e['id']==eid), None)
    if not enroll: return redirect(url_for('admin_enrollments'))
    if request.method == 'POST':
        msg = request.form.get('message','').strip()
        if msg:
            enroll.setdefault('student_messages',[]).append({
                'text': msg, 'from': 'admin',
                'name': session.get('admin_username','Admin'),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            add_notification(data, enroll['phone'], "Admin xabari", msg[:60], "message")
            save_data(data)
        return redirect(url_for('admin_chat', eid=eid))
    teacher = next((t for t in data.get('teachers',[]) if t['id']==enroll.get('teacher_id')), None)
    return render_template('admin/chat.html',
        enroll=enroll, messages=enroll.get('student_messages',[]),
        teacher=teacher, username=session.get('admin_username','Admin'))

# ══════════════════════════════════════
#  HAFTALIK JADVAL
# ══════════════════════════════════════
@app.route('/portal/jadval')
@student_required
def portal_schedule():
    data = load_data()
    ph = session['student_phone']
    enrollments = [e for e in data['enrollments']
                   if normalize_phone(e['phone'])==ph and e['status']=='yozildi']
    courses_with_schedule = []
    for e in enrollments:
        c = next((c for c in data['courses'] if c['title']==e['course']), None)
        t = next((t for t in data.get('teachers',[]) if t['id']==e.get('teacher_id')), None)
        if c and c.get('schedule'):
            courses_with_schedule.append({'enrollment': e, 'course': c, 'teacher': t})
    return render_template('portal/schedule.html',
        courses=courses_with_schedule,
        student_name=session.get('student_name',''), year=datetime.now().year)

@app.route('/ustoz/jadval')
@teacher_required
def ustoz_schedule():
    data = load_data()
    tid = session['teacher_id']
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    my_courses = [c for c in data['courses'] if c.get('teacher_id')==tid and c.get('active')]
    my_students = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi']
    # Parse schedule into days
    days_map = {'Dushanba':0,'Seshanba':1,'Chorshanba':2,'Payshanba':3,'Juma':4,'Shanba':5,'Yakshanba':6}
    schedule_items = []
    for c in my_courses:
        if c.get('schedule'):
            student_count = len([s for s in my_students if s['course']==c['title']])
            schedule_items.append({'course': c, 'student_count': student_count})
    return render_template('ustoz/schedule.html',
        teacher=teacher, schedule_items=schedule_items,
        my_courses=my_courses, my_students=my_students,
        days=['Du','Se','Ch','Pa','Ju','Sha','Yak'],
        teacher_name=session.get('teacher_name',''))

# ══════════════════════════════════════
#  O'QUVCHI LEADERBOARD (Portal)
# ══════════════════════════════════════
@app.route('/portal/leaderboard')
@student_required
def portal_leaderboard():
    data = load_data()
    ph = session['student_phone']
    my_enrollments = [e for e in data['enrollments'] if normalize_phone(e['phone'])==ph]
    # Get courses the student is in
    my_courses = [e['course'] for e in my_enrollments if e['status']=='yozildi']
    # Build leaderboard per course
    leaderboards = []
    for course_name in my_courses:
        course_students = [e for e in data['enrollments']
                           if e['course']==course_name and e['status']=='yozildi']
        ranked = sorted(course_students,
                        key=lambda x: (x.get('progress',0)*0.4 +
                                       x.get('attendance',0)*0.3 +
                                       (sum(int(g.get('score',0) or 0) for g in x.get('grades',[])) /
                                        max(len(x.get('grades',[])),1))*0.3),
                        reverse=True)
        my_rank = next((i+1 for i,e in enumerate(ranked) if normalize_phone(e['phone'])==ph), None)
        course_obj = next((c for c in data['courses'] if c['title']==course_name), None)
        leaderboards.append({
            'course': course_name,
            'course_obj': course_obj,
            'students': ranked[:20],
            'my_rank': my_rank,
            'my_phone': ph
        })
    return render_template('portal/leaderboard.html',
        leaderboards=leaderboards,
        student_name=session.get('student_name',''), year=datetime.now().year)

# ══════════════════════════════════════
#  USTOZ E'LONLAR
# ══════════════════════════════════════
@app.route('/ustoz/elonlar', methods=['GET','POST'])
@teacher_required
def ustoz_announcements():
    data = load_data()
    tid = session['teacher_id']
    teacher = next((t for t in data.get('teachers',[]) if t['id']==tid), None)
    my_courses = [c for c in data['courses'] if c.get('teacher_id')==tid]
    if request.method == 'POST':
        nid = data.get('next_announcement_id',1)
        ann = {
            'id': nid,
            'title': request.form.get('title',''),
            'body': request.form.get('body',''),
            'target': request.form.get('target','teacher_course'),
            'course': request.form.get('course',''),
            'teacher_id': tid,
            'type': request.form.get('type','info'),
            'time': datetime.now().strftime('%Y-%m-%d %H:%M'),
            'author': session.get('teacher_name','Ustoz')
        }
        data.setdefault('announcements',[]).insert(0, ann)
        data['next_announcement_id'] = nid + 1
        # Notify students
        if ann['course']:
            for e in data['enrollments']:
                if e['course']==ann['course'] and e['status']=='yozildi':
                    add_notification(data, e['phone'], f"Yangi e'lon: {ann['title']}", ann['body'][:80], "announce")
        add_activity(data, "Ustoz e'loni", ann['title'], "announce")
        save_data(data)
        flash("E'lon joylashtirildi!", "success")
        return redirect(url_for('ustoz_announcements'))
    my_announcements = [a for a in data.get('announcements',[]) if a.get('teacher_id')==tid]
    return render_template('ustoz/announcements.html',
        announcements=my_announcements, my_courses=my_courses,
        teacher_name=session.get('teacher_name',''))

@app.route('/ustoz/elonlar/<int:aid>/delete', methods=['POST'])
@teacher_required
def ustoz_delete_announcement(aid):
    data = load_data()
    tid = session['teacher_id']
    data['announcements'] = [a for a in data.get('announcements',[])
                             if not (a['id']==aid and a.get('teacher_id')==tid)]
    save_data(data)
    flash("O'chirildi.", "success")
    return redirect(url_for('ustoz_announcements'))

# ══════════════════════════════════════
#  DAVOMAT JADVALI (Admin + Ustoz)
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/davomat')
@admin_required
def admin_attendance():
    data = load_data()
    cf = request.args.get('course','')
    tf = request.args.get('teacher','')
    students = [e for e in data['enrollments'] if e['status']=='yozildi']
    if cf: students = [s for s in students if s['course']==cf]
    if tf:
        tid = int(tf) if tf.isdigit() else None
        if tid: students = [s for s in students if s.get('teacher_id')==tid]
    courses_list = sorted(set(e['course'] for e in data['enrollments'] if e['status']=='yozildi'))
    teachers = [t for t in data.get('teachers',[]) if t.get('active')]
    teachers_map = {t['id']:t for t in data.get('teachers',[])}
    # Stats
    avg_att = int(sum(s.get('attendance',0) for s in students)/len(students)) if students else 0
    above80 = len([s for s in students if s.get('attendance',0)>=80])
    below60 = len([s for s in students if s.get('attendance',0)<60])
    return render_template('admin/attendance.html',
        students=students, courses_list=courses_list,
        teachers=teachers, teachers_map=teachers_map,
        course_filter=cf, teacher_filter=tf,
        avg_att=avg_att, above80=above80, below60=below60,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/davomat/<int:eid>/update', methods=['POST'])
@admin_required
def admin_update_attendance(eid):
    data = load_data()
    for e in data['enrollments']:
        if e['id']==eid:
            e['attendance'] = int(request.form.get('attendance',0) or 0)
            e['lessons_done'] = int(request.form.get('lessons_done',0) or 0)
            apply_attendance_charge(e, next((c for c in data['courses'] if c['title']==e['course']), None))
            break
    save_data(data)
    return redirect(request.referrer or url_for('admin_attendance'))

@app.route('/ustoz/davomat')
@teacher_required
def ustoz_attendance():
    data = load_data()
    tid = session['teacher_id']
    students = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi']
    cf = request.args.get('course','')
    if cf: students = [s for s in students if s['course']==cf]
    my_courses = [c for c in data['courses'] if c.get('teacher_id')==tid]
    avg_att = int(sum(s.get('attendance',0) for s in students)/len(students)) if students else 0
    return render_template('ustoz/attendance.html',
        students=students, my_courses=my_courses,
        course_filter=cf, avg_att=avg_att,
        teacher_name=session.get('teacher_name',''))

@app.route('/ustoz/davomat/<int:eid>/update', methods=['POST'])
@teacher_required
def ustoz_update_attendance(eid):
    data = load_data()
    tid = session['teacher_id']
    for e in data['enrollments']:
        if e['id']==eid and e.get('teacher_id')==tid:
            e['attendance'] = int(request.form.get('attendance',0) or 0)
            e['lessons_done'] = int(request.form.get('lessons_done',0) or 0)
            apply_attendance_charge(e, next((c for c in data['courses'] if c['title']==e['course']), None))
            break
    save_data(data)
    return redirect(request.referrer or url_for('ustoz_attendance'))

# ══════════════════════════════════════════════════════════
#  USTOZ — VIDEO BOSHQARUVI
# ══════════════════════════════════════════════════════════
@app.route('/ustoz/videolar')
@teacher_required
def ustoz_videos():
    data = load_data()
    tid = session['teacher_id']
    my_videos = [v for v in data.get('videos', DEFAULT_VIDEOS) if v.get('teacher_id')==tid]
    my_courses = list(set(e['course'] for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi'))
    teacher_name = session.get('teacher_name','')
    return render_template('ustoz/videos.html',
        videos=my_videos, courses=my_courses,
        teacher_name=teacher_name, year=datetime.now().year)

@app.route('/ustoz/video/yangi', methods=['GET','POST'])
@teacher_required
def ustoz_video_new():
    data = load_data()
    tid = session['teacher_id']
    my_courses = list(set(e['course'] for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi'))
    if not my_courses:
        my_courses = [c['title'] for c in data['courses'] if c.get('teacher_id')==tid]
    if request.method == 'POST':
        videos = data.get('videos', DEFAULT_VIDEOS.copy())
        nid = max((v['id'] for v in videos), default=0) + 1
        raw_url = request.form.get('url','')
        # Convert YouTube watch URL to embed
        if 'youtube.com/watch?v=' in raw_url:
            vid_id = raw_url.split('v=')[1].split('&')[0]
            raw_url = f"https://www.youtube.com/embed/{vid_id}"
        elif 'youtu.be/' in raw_url:
            vid_id = raw_url.split('youtu.be/')[1].split('?')[0]
            raw_url = f"https://www.youtube.com/embed/{vid_id}"
        video = {
            'id': nid, 'title': request.form.get('title',''),
            'desc': request.form.get('desc',''),
            'course': request.form.get('course',''),
            'url': raw_url, 'video_type': 'youtube',
            'duration': request.form.get('duration','00:00'),
            'order': int(request.form.get('order',1) or 1),
            'teacher_id': tid,
            'time': datetime.now().strftime('%Y-%m-%d'),
            'views': 0,
        }
        if 'videos' not in data:
            data['videos'] = DEFAULT_VIDEOS.copy()
        data['videos'].insert(0, video)
        add_activity(data, "Video qo'shildi", video['title'], "video")
        save_data(data)
        flash("✅ Video muvaffaqiyatli qo'shildi!", "success")
        return redirect(url_for('ustoz_videos'))
    return render_template('ustoz/video_form.html', video=None, courses=my_courses,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

@app.route('/ustoz/video/<int:vid>/tahrir', methods=['GET','POST'])
@teacher_required
def ustoz_video_edit(vid):
    data = load_data()
    tid = session['teacher_id']
    videos = data.get('videos', DEFAULT_VIDEOS)
    video = next((v for v in videos if v['id']==vid and v.get('teacher_id')==tid), None)
    if not video: return redirect(url_for('ustoz_videos'))
    my_courses = list(set(e['course'] for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi'))
    if not my_courses:
        my_courses = [c['title'] for c in data['courses'] if c.get('teacher_id')==tid]
    if request.method == 'POST':
        video['title'] = request.form.get('title', video['title'])
        video['desc']  = request.form.get('desc', video['desc'])
        video['course']= request.form.get('course', video['course'])
        video['duration']=request.form.get('duration', video['duration'])
        video['order'] = int(request.form.get('order',1) or 1)
        raw_url = request.form.get('url', video['url'])
        if 'youtube.com/watch?v=' in raw_url:
            vid_id = raw_url.split('v=')[1].split('&')[0]
            raw_url = f"https://www.youtube.com/embed/{vid_id}"
        video['url'] = raw_url
        save_data(data)
        flash("✅ Video yangilandi!", "success")
        return redirect(url_for('ustoz_videos'))
    return render_template('ustoz/video_form.html', video=video, courses=my_courses,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

@app.route('/ustoz/video/<int:vid>/delete', methods=['POST'])
@teacher_required
def ustoz_video_delete(vid):
    data = load_data()
    tid = session['teacher_id']
    videos = data.get('videos', DEFAULT_VIDEOS)
    data['videos'] = [v for v in videos if not (v['id']==vid and v.get('teacher_id')==tid)]
    save_data(data)
    flash("Video o'chirildi.", "success")
    return redirect(url_for('ustoz_videos'))

# ══════════════════════════════════════════════════════════
#  USTOZ — QUIZ / TEST BOSHQARUVI
# ══════════════════════════════════════════════════════════
@app.route('/ustoz/testlar')
@teacher_required
def ustoz_quizzes():
    data = load_data()
    tid = session['teacher_id']
    my_quizzes = [q for q in data.get('quizzes', DEFAULT_QUIZZES) if q.get('teacher_id')==tid]
    results = data.get('quiz_results', [])
    for q in my_quizzes:
        q['_attempts'] = len([r for r in results if r['quiz_id']==q['id']])
        q['_avg'] = (sum(r['percent'] for r in results if r['quiz_id']==q['id']) // max(1, q['_attempts']))
    return render_template('ustoz/quizzes.html',
        quizzes=my_quizzes, teacher_name=session.get('teacher_name',''), year=datetime.now().year)

@app.route('/ustoz/test/yangi', methods=['GET','POST'])
@teacher_required
def ustoz_quiz_create():
    data = load_data()
    tid = session['teacher_id']
    my_courses = [c['title'] for c in data['courses'] if c.get('teacher_id')==tid and c.get('active')]
    if not my_courses:
        my_courses = list(set(e['course'] for e in data['enrollments'] if e.get('teacher_id')==tid))
    if request.method == 'POST':
        quizzes = data.get('quizzes', DEFAULT_QUIZZES.copy())
        nid = max((q['id'] for q in quizzes), default=0) + 1
        # Parse questions from form
        questions = []
        i = 0
        while f'q_{i}_text' in request.form:
            q_text = request.form.get(f'q_{i}_text','').strip()
            if q_text:
                opts = []
                for j in range(4):
                    opt = request.form.get(f'q_{i}_opt_{j}','').strip()
                    if opt: opts.append(opt)
                correct = int(request.form.get(f'q_{i}_correct', 0) or 0)
                if len(opts) >= 2:
                    questions.append({"q":q_text,"options":opts,"correct":correct,"points":10})
            i += 1
        if not questions:
            flash("⚠️ Kamida 1 ta savol kiriting!", "error")
            return render_template('ustoz/quiz_create.html', courses=my_courses,
                teacher_name=session.get('teacher_name',''), year=datetime.now().year)
        quiz = {
            'id': nid, 'title': request.form.get('title',''),
            'course': request.form.get('course',''),
            'teacher_id': tid,
            'time_limit': int(request.form.get('time_limit',15) or 15),
            'questions': questions,
            'published': request.form.get('published')=='1',
            'time': datetime.now().strftime('%Y-%m-%d %H:%M'),
        }
        if 'quizzes' not in data:
            data['quizzes'] = DEFAULT_QUIZZES.copy()
        data['quizzes'].insert(0, quiz)
        add_activity(data, "Quiz yaratildi", quiz['title'], "quiz")
        save_data(data)
        flash(f"✅ '{quiz['title']}' testi yaratildi!", "success")
        return redirect(url_for('ustoz_quizzes'))
    return render_template('ustoz/quiz_create.html', courses=my_courses,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

@app.route('/ustoz/test/<int:qid>/toggle', methods=['POST'])
@teacher_required
def ustoz_quiz_toggle(qid):
    data = load_data()
    tid = session['teacher_id']
    for q in data.get('quizzes', []):
        if q['id']==qid and q.get('teacher_id')==tid:
            q['published'] = not q.get('published', False)
            break
    save_data(data)
    return redirect(url_for('ustoz_quizzes'))

@app.route('/ustoz/test/<int:qid>/delete', methods=['POST'])
@teacher_required
def ustoz_quiz_delete(qid):
    data = load_data()
    tid = session['teacher_id']
    data['quizzes'] = [q for q in data.get('quizzes',[]) if not (q['id']==qid and q.get('teacher_id')==tid)]
    data['quiz_results'] = [r for r in data.get('quiz_results',[]) if r['quiz_id']!=qid]
    save_data(data)
    flash("Test o'chirildi.", "success")
    return redirect(url_for('ustoz_quizzes'))

@app.route('/ustoz/test/<int:qid>/natijalar')
@teacher_required
def ustoz_quiz_results(qid):
    data = load_data()
    tid = session['teacher_id']
    quizzes = data.get('quizzes', DEFAULT_QUIZZES)
    quiz = next((q for q in quizzes if q['id']==qid and q.get('teacher_id')==tid), None)
    if not quiz: return redirect(url_for('ustoz_quizzes'))
    results = [r for r in data.get('quiz_results',[]) if r['quiz_id']==qid]
    avg = (sum(r['percent'] for r in results) // max(1,len(results))) if results else 0
    return render_template('ustoz/quiz_results.html',
        quiz=quiz, results=results, avg=avg,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

# ══════════════════════════════════════════════════════════
#  USTOZ — MATERIALLAR BOSHQARUVI
# ══════════════════════════════════════════════════════════
@app.route('/ustoz/materiallar')
@teacher_required
def ustoz_materials():
    data = load_data()
    tid = session['teacher_id']
    my_mats = [m for m in data.get('materials', DEFAULT_MATERIALS) if m.get('teacher_id')==tid]
    my_courses = [c['title'] for c in data['courses'] if c.get('teacher_id')==tid and c.get('active')]
    return render_template('ustoz/materials.html',
        materials=my_mats, courses=my_courses,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

@app.route('/ustoz/material/yangi', methods=['POST'])
@teacher_required
def ustoz_material_new():
    data = load_data()
    tid = session['teacher_id']
    mats = data.get('materials', DEFAULT_MATERIALS.copy())
    nid = max((m['id'] for m in mats), default=0) + 1
    mat = {
        'id': nid,
        'title':    request.form.get('title',''),
        'course':   request.form.get('course',''),
        'type':     request.form.get('type','pdf'),
        'url':      request.form.get('url','#'),
        'desc':     request.form.get('desc',''),
        'teacher_id': tid,
        'size':     request.form.get('size','—'),
        'time':     datetime.now().strftime('%Y-%m-%d'),
        'downloads': 0,
    }
    if 'materials' not in data:
        data['materials'] = DEFAULT_MATERIALS.copy()
    data['materials'].insert(0, mat)
    add_activity(data, "Material qo'shildi", mat['title'], "material")
    save_data(data)
    flash("✅ Material qo'shildi!", "success")
    return redirect(url_for('ustoz_materials'))

@app.route('/ustoz/material/<int:mid>/delete', methods=['POST'])
@teacher_required
def ustoz_material_delete(mid):
    data = load_data()
    tid = session['teacher_id']
    data['materials'] = [m for m in data.get('materials',[]) if not (m['id']==mid and m.get('teacher_id')==tid)]
    save_data(data)
    return redirect(url_for('ustoz_materials'))

# ══════════════════════════════════════════════════════════
#  USTOZ — O'QUV DASTURI (CURRICULUM)
# ══════════════════════════════════════════════════════════
@app.route('/ustoz/dastur')
@teacher_required
def ustoz_curriculum():
    data = load_data()
    tid = session['teacher_id']
    teacher = next((t for t in data['teachers'] if t['id']==tid), None)
    my_courses = [c for c in data['courses'] if c.get('teacher_id')==tid and c.get('active')]
    selected_course = request.args.get('course', my_courses[0]['title'] if my_courses else '')
    curriculums = data.get('curriculum', [])
    cur = next((c for c in curriculums if c['course']==selected_course and c['teacher_id']==tid), None)
    weeks = cur['weeks'] if cur else []
    return render_template('ustoz/curriculum.html',
        my_courses=my_courses, selected_course=selected_course,
        weeks=weeks, teacher_name=session.get('teacher_name',''), year=datetime.now().year)

@app.route('/ustoz/dastur/hafta/yangi', methods=['POST'])
@teacher_required
def ustoz_curriculum_add_week():
    data = load_data()
    tid = session['teacher_id']
    course = request.form.get('course','')
    curriculums = data.setdefault('curriculum', [])
    cur = next((c for c in curriculums if c['course']==course and c['teacher_id']==tid), None)
    if not cur:
        cur = {'course': course, 'teacher_id': tid, 'weeks': []}
        curriculums.append(cur)
    week_num = len(cur['weeks']) + 1
    week = {
        'week_num':  week_num,
        'title':     request.form.get('title', f"{week_num}-hafta"),
        'topics':    request.form.get('topics',''),
        'objectives':request.form.get('objectives',''),
        'homework':  request.form.get('homework',''),
    }
    cur['weeks'].append(week)
    save_data(data)
    flash(f"✅ {week_num}-hafta qo'shildi!", "success")
    return redirect(url_for('ustoz_curriculum', course=course))

@app.route('/ustoz/dastur/hafta/<int:idx>/delete', methods=['POST'])
@teacher_required
def ustoz_curriculum_delete_week(idx):
    data = load_data()
    tid = session['teacher_id']
    course = request.form.get('course','')
    cur = next((c for c in data.get('curriculum',[]) if c['course']==course and c['teacher_id']==tid), None)
    if cur and 0 <= idx < len(cur['weeks']):
        cur['weeks'].pop(idx)
        for i, w in enumerate(cur['weeks']): w['week_num'] = i+1
    save_data(data)
    return redirect(url_for('ustoz_curriculum', course=course))

# ══════════════════════════════════════════════════════════
#  USTOZ — MAOSH / SALARY
# ══════════════════════════════════════════════════════════
@app.route('/ustoz/maosh')
@teacher_required
def ustoz_salary():
    data = load_data()
    tid = session['teacher_id']
    teacher = next((t for t in data['teachers'] if t['id']==tid), None)
    slips = [s for s in data.get('salary_slips',[]) if s.get('teacher_id')==tid]
    my_students = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi']
    paid_students = [e for e in my_students if e.get('payment_status')=='tolangan']
    base_salary = int(''.join(filter(str.isdigit, teacher.get('salary','0') or '0'))) if teacher else 0
    bonus = len(paid_students) * 50000
    total = base_salary + bonus
    current_month = datetime.now().strftime('%Y-%m')
    current_slip = next((s for s in slips if s.get('month','').startswith(current_month)), None)
    return render_template('ustoz/salary.html',
        teacher=teacher, slips=slips,
        my_students=len(my_students), paid_students=len(paid_students),
        base_salary=f"{base_salary:,}", bonus=f"{bonus:,}", total=f"{total:,}",
        current_slip=current_slip,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

# ══════════════════════════════════════════════════════════
#  USTOZ — TAHLIL (ANALYTICS)
# ══════════════════════════════════════════════════════════
@app.route('/ustoz/tahlil')
@teacher_required
def ustoz_analytics():
    data = load_data()
    tid = session['teacher_id']
    my_enr = [e for e in data['enrollments'] if e.get('teacher_id')==tid and e['status']=='yozildi']
    # Average progress, attendance, grade
    avg_progress = int(sum(e.get('progress',0) for e in my_enr) / max(1,len(my_enr)))
    avg_attend   = int(sum(e.get('attendance',0) for e in my_enr) / max(1,len(my_enr)))
    # Grades analysis
    all_grades = []
    for e in my_enr:
        for g in e.get('grades',[]):
            try: all_grades.append(int(g.get('score',0)))
            except: pass
    avg_grade = int(sum(all_grades) / max(1,len(all_grades)))
    # Quiz stats
    my_quizzes = [q for q in data.get('quizzes', DEFAULT_QUIZZES) if q.get('teacher_id')==tid]
    quiz_results = data.get('quiz_results',[])
    my_results = [r for r in quiz_results if any(q['id']==r['quiz_id'] for q in my_quizzes)]
    avg_quiz = int(sum(r['percent'] for r in my_results) / max(1,len(my_results)))
    # Video views
    my_videos = [v for v in data.get('videos', DEFAULT_VIDEOS) if v.get('teacher_id')==tid]
    total_views = sum(v.get('views',0) for v in my_videos)
    # Material downloads
    my_mats = [m for m in data.get('materials', DEFAULT_MATERIALS) if m.get('teacher_id')==tid]
    total_downloads = sum(m.get('downloads',0) for m in my_mats)
    # Student progress distribution
    prog_dist = {'0-25':0,'26-50':0,'51-75':0,'76-100':0}
    for e in my_enr:
        p = e.get('progress',0)
        if p <= 25: prog_dist['0-25'] += 1
        elif p <= 50: prog_dist['26-50'] += 1
        elif p <= 75: prog_dist['51-75'] += 1
        else: prog_dist['76-100'] += 1
    # Best students (top 5 by progress)
    top_students = sorted(my_enr, key=lambda x: x.get('progress',0), reverse=True)[:5]
    return render_template('ustoz/analytics.html',
        stats={
            'students': len(my_enr),
            'avg_progress': avg_progress,
            'avg_attend': avg_attend,
            'avg_grade': avg_grade,
            'avg_quiz': avg_quiz,
            'total_views': total_views,
            'total_downloads': total_downloads,
            'quiz_count': len(my_quizzes),
            'video_count': len(my_videos),
            'mat_count': len(my_mats),
        },
        prog_dist=prog_dist,
        top_students=top_students,
        my_quizzes=my_quizzes[:5],
        my_results=my_results,
        teacher_name=session.get('teacher_name',''), year=datetime.now().year)

# ══════════════════════════════════════
#  ADMIN: BULK XABAR
# ══════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/bulk-xabar', methods=['GET','POST'])
@admin_required
def admin_bulk_message():
    data = load_data()
    if request.method == 'POST':
        target = request.form.get('target','all')
        course_filter = request.form.get('course','')
        payment_filter = request.form.get('payment','')
        msg_title = request.form.get('title','')
        msg_body = request.form.get('body','')
        msg_type = request.form.get('type','info')
        recipients = [e for e in data['enrollments'] if e['status']=='yozildi']
        if course_filter: recipients = [r for r in recipients if r['course']==course_filter]
        if payment_filter:
            filtered = []
            for r in recipients:
                snap = enrollment_finance_snapshot(r, next((c for c in data['courses'] if c['title']==r['course']), None))
                r['_finance'] = snap
                if payment_filter == 'qarzdor' and (snap['outstanding_month'] > 0 or snap['debt_amount'] > 0):
                    filtered.append(r)
                elif r.get('payment_status','tolanmagan') == payment_filter:
                    filtered.append(r)
            recipients = filtered
        count = 0
        for r in recipients:
            body = msg_body
            if msg_type == 'payment':
                snap = r.get('_finance') or enrollment_finance_snapshot(r, next((c for c in data['courses'] if c['title']==r['course']), None))
                body = (msg_body or "Hurmatli o'quvchi, to'lov holatingizni yangilang.")
                body += f"\n\nJoriy oy to'lovi: {format_money(snap['monthly_due'])} so'm. To'langan: {format_money(snap['paid_this_month'])} so'm. Qarzdorlik: {format_money(snap['outstanding_month'] + snap['debt_amount'])} so'm."
            add_notification(data, r['phone'], msg_title, body[:180], msg_type)
            count += 1
        add_activity(data, "Bulk xabar yuborildi", f"{count} ta o'quvchiga: {msg_title}", "announce")
        save_data(data)
        flash(f"✅ {count} ta o'quvchiga xabar yuborildi!", "success")
        return redirect(url_for('admin_bulk_message'))
    courses_list = sorted(set(e['course'] for e in data['enrollments'] if e['status']=='yozildi'))
    bulk_logs = [a for a in data.get('activity_log',[]) if 'Bulk' in a.get('action','')][:10]
    enrolled_count = len([e for e in data['enrollments'] if e['status']=='yozildi'])
    return render_template('admin/bulk_message.html',
        courses_list=courses_list, bulk_logs=bulk_logs,
        enrolled_count=enrolled_count,
        username=session.get('admin_username','Admin'))

# ══════════════════════════════════════════════════════════
#  ADMIN — TRIAL BOOKINGS
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/ochiq-dars')
@admin_required
def admin_trials():
    data = load_data()
    if mark_admin_alerts_read(data, 'trials'):
        save_data(data)
    trials = data.get('trial_bookings', [])
    st = request.args.get('status','')
    if st: trials = [t for t in trials if t.get('status')==st]
    return render_template('admin/trials.html',
        trials=trials, status_filter=st,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/ochiq-dars/<int:tid>/update', methods=['POST'])
@admin_required
def admin_trial_update(tid):
    data = load_data()
    for t in data.get('trial_bookings',[]):
        if t['id']==tid:
            t['status'] = request.form.get('status', t['status'])
            t['admin_note'] = request.form.get('admin_note','')
            break
    save_data(data)
    flash("Yangilandi!","success")
    return redirect(url_for('admin_trials'))

@app.route('/control-4cab5d02b42fc18f/ochiq-dars/<int:tid>/delete', methods=['POST'])
@admin_required
def admin_trial_delete(tid):
    data = load_data()
    data['trial_bookings'] = [t for t in data.get('trial_bookings',[]) if t['id']!=tid]
    save_data(data)
    return redirect(url_for('admin_trials'))

# ══════════════════════════════════════════════════════════
#  ADMIN — BLOG BOSHQARUVI
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/blog')
@admin_required
def admin_blog():
    data = load_data()
    posts = data.get('blog_posts',[])
    return render_template('admin/blog.html',
        posts=posts, username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/blog/yangi', methods=['GET','POST'])
@admin_required
def admin_blog_new():
    data = load_data()
    if request.method == 'POST':
        nid = data.get('next_blog_id', 4)
        post = {
            'id': nid,
            'title':   request.form.get('title',''),
            'excerpt': request.form.get('excerpt',''),
            'body':    request.form.get('body',''),
            'category':request.form.get('category',''),
            'author':  session.get('admin_username','Admin'),
            'author_icon': session.get('admin_username','A')[0].upper(),
            'emoji':   request.form.get('emoji','📝'),
            'time':    datetime.now().strftime('%Y-%m-%d %H:%M'),
            'published': request.form.get('published')=='1',
            'views': 0,
        }
        data.setdefault('blog_posts',[]).insert(0, post)
        data['next_blog_id'] = nid + 1
        add_activity(data,"Blog post qo'shildi", post['title'],"blog")
        save_data(data)
        flash("Blog post qo'shildi! ✅","success")
        return redirect(url_for('admin_blog'))
    return render_template('admin/blog_form.html', post=None,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/blog/<int:bid>/tahrir', methods=['GET','POST'])
@admin_required
def admin_blog_edit(bid):
    data = load_data()
    post = next((p for p in data.get('blog_posts',[]) if p['id']==bid), None)
    if not post: return redirect(url_for('admin_blog'))
    if request.method == 'POST':
        post['title']    = request.form.get('title', post['title'])
        post['excerpt']  = request.form.get('excerpt', post['excerpt'])
        post['body']     = request.form.get('body', post['body'])
        post['category'] = request.form.get('category', post['category'])
        post['emoji']    = request.form.get('emoji', post['emoji'])
        post['published']= request.form.get('published')=='1'
        save_data(data)
        flash("Blog yangilandi! ✅","success")
        return redirect(url_for('admin_blog'))
    return render_template('admin/blog_form.html', post=post,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/blog/<int:bid>/delete', methods=['POST'])
@admin_required
def admin_blog_delete(bid):
    data = load_data()
    data['blog_posts'] = [p for p in data.get('blog_posts',[]) if p['id']!=bid]
    save_data(data)
    flash("O'chirildi.","success")
    return redirect(url_for('admin_blog'))

@app.route('/control-4cab5d02b42fc18f/blog/<int:bid>/toggle', methods=['POST'])
@admin_required
def admin_blog_toggle(bid):
    data = load_data()
    for p in data.get('blog_posts',[]):
        if p['id']==bid: p['published'] = not p.get('published',False); break
    save_data(data)
    return redirect(url_for('admin_blog'))

# ══════════════════════════════════════════════════════════
#  ADMIN — ALUMNI BOSHQARUVI
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/alumni')
@admin_required
def admin_alumni():
    data = load_data()
    return render_template('admin/alumni.html',
        alumni=data.get('alumni',[]),
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/alumni/yangi', methods=['POST'])
@admin_required
def admin_alumni_new():
    data = load_data()
    nid = data.get('next_alumni_id', 7)
    name = request.form.get('name','')
    item = {
        'id': nid, 'name': name,
        'course':  request.form.get('course',''),
        'company': request.form.get('company',''),
        'role':    request.form.get('role',''),
        'text':    request.form.get('text',''),
        'icon':    name[0].upper() if name else 'A',
        'year':    request.form.get('year', str(datetime.now().year)),
    }
    data.setdefault('alumni',[]).insert(0, item)
    data['next_alumni_id'] = nid + 1
    add_activity(data,"Alumni qo'shildi", name,"alumni")
    save_data(data)
    flash("Alumni qo'shildi! ✅","success")
    return redirect(url_for('admin_alumni'))

@app.route('/control-4cab5d02b42fc18f/alumni/<int:aid>/delete', methods=['POST'])
@admin_required
def admin_alumni_delete(aid):
    data = load_data()
    data['alumni'] = [a for a in data.get('alumni',[]) if a['id']!=aid]
    save_data(data)
    return redirect(url_for('admin_alumni'))

# ══════════════════════════════════════════════════════════
#  ADMIN — KALENDAR
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/kalendar')
@admin_required
def admin_calendar():
    data = load_data()
    return render_template('admin/calendar.html',
        events=data.get('events',[]),
        courses=data.get('courses',[]),
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/kalendar/yangi', methods=['POST'])
@admin_required
def admin_calendar_add():
    data = load_data()
    nid = data.get('next_event_id', 3)
    ev = {
        'id': nid,
        'title':      request.form.get('title',''),
        'date':       request.form.get('date',''),
        'start_time': request.form.get('start_time','09:00'),
        'end_time':   request.form.get('end_time','11:00'),
        'course':     request.form.get('course',''),
        'type':       request.form.get('type','event'),
        'desc':       request.form.get('desc',''),
        'color': {'exam':'#E11D48','workshop':'#4F46E5','holiday':'#16A34A','event':'#D97706'}.get(request.form.get('type','event'),'#4F46E5'),
    }
    data.setdefault('events',[]).insert(0, ev)
    data['next_event_id'] = nid + 1
    # Notify enrolled students
    if ev['course']:
        for e in data['enrollments']:
            if e['course']==ev['course'] and e['status']=='yozildi':
                add_notification(data, e['phone'], f"📅 {ev['title']}", f"{ev['date']} kuni {ev['start_time']}da", "event")
    add_activity(data,"Event qo'shildi", ev['title'],"event")
    save_data(data)
    flash("Event qo'shildi! ✅","success")
    return redirect(url_for('admin_calendar'))

@app.route('/control-4cab5d02b42fc18f/kalendar/<int:eid>/delete', methods=['POST'])
@admin_required
def admin_calendar_delete(eid):
    data = load_data()
    data['events'] = [e for e in data.get('events',[]) if e['id']!=eid]
    save_data(data)
    return redirect(url_for('admin_calendar'))

@app.route('/control-4cab5d02b42fc18f/api/events')
@admin_required
def admin_api_events():
    data = load_data()
    events = []
    for ev in data.get('events',[]):
        events.append({
            'id': ev['id'],
            'title': ev['title'],
            'start': f"{ev['date']}T{ev.get('start_time','09:00')}",
            'end':   f"{ev['date']}T{ev.get('end_time','10:00')}",
            'color': ev.get('color','#4F46E5'),
            'extendedProps': {'type': ev.get('type',''), 'desc': ev.get('desc',''), 'course': ev.get('course','')},
        })
    return jsonify(events)

# ══════════════════════════════════════════════════════════
#  ADMIN — AUDIT LOG
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/audit-log')
@admin_required
def admin_audit_log():
    data = load_data()
    logs = data.get('activity_log',[])
    ftype = request.args.get('type','')
    q = request.args.get('q','').lower()
    if ftype: logs = [l for l in logs if l.get('type','')==ftype]
    if q: logs = [l for l in logs if q in l.get('action','').lower() or q in l.get('detail','').lower()]
    types = sorted(set(l.get('type','') for l in data.get('activity_log',[])))
    return render_template('admin/audit_log.html',
        logs=logs[:200], types=types, filter_type=ftype, search=q,
        username=session.get('admin_username','Admin'))

# ══════════════════════════════════════════════════════════
#  ADMIN — ADMIN USERS (Rol Boshqaruvi)
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/foydalanuvchilar')
@admin_required
def admin_users():
    if get_admin_role() != 'superadmin':
        flash("Bu sahifaga faqat Superadmin kirishi mumkin.", "error")
        return redirect(url_for('admin_dashboard'))
    data = load_data()
    users = get_admin_users(data)
    return render_template('admin/users.html',
        users=users, role_labels=ROLE_LABELS, role_colors=ROLE_COLORS,
        username=session.get('admin_username','Admin'))

@app.route('/control-4cab5d02b42fc18f/foydalanuvchilar/yangi', methods=['POST'])
@admin_required
def admin_user_new():
    if get_admin_role() != 'superadmin':
        return redirect(url_for('admin_dashboard'))
    data = load_data()
    users = data.setdefault('admin_users', [])
    nid = data.get('next_admin_user_id', 4)
    raw_password = request.form.get('password','')
    username = request.form.get('username','').strip()
    name = request.form.get('name','').strip()
    if not username or not name:
        flash("Ism va login majburiy.", "error")
        return redirect(url_for('admin_users'))
    if any(u.get('username') == username for u in users):
        flash("Bu login allaqachon mavjud.", "error")
        return redirect(url_for('admin_users'))
    if len(raw_password) < 8:
        flash("Parol kamida 8 ta belgi bo'lishi kerak.", "error")
        return redirect(url_for('admin_users'))
    users.append({
        'id': nid,
        'username': username,
        'password': hash_password(raw_password),
        'name':     name,
        'role':     request.form.get('role','manager'),
        'active':   True,
    })
    data['next_admin_user_id'] = nid + 1
    add_activity(data, "Admin foydalanuvchi qo'shildi", request.form.get('name',''), "admin")
    save_data(data)
    flash("Foydalanuvchi qo'shildi! ✅","success")
    return redirect(url_for('admin_users'))

@app.route('/control-4cab5d02b42fc18f/foydalanuvchilar/<int:uid>/toggle', methods=['POST'])
@admin_required
def admin_user_toggle(uid):
    if get_admin_role() != 'superadmin':
        return redirect(url_for('admin_dashboard'))
    data = load_data()
    for u in data.get('admin_users',[]):
        if u['id']==uid and u['role']!='superadmin': u['active'] = not u.get('active',True); break
    save_data(data)
    return redirect(url_for('admin_users'))

@app.route('/control-4cab5d02b42fc18f/foydalanuvchilar/<int:uid>/delete', methods=['POST'])
@admin_required
def admin_user_delete(uid):
    if get_admin_role() != 'superadmin':
        return redirect(url_for('admin_dashboard'))
    data = load_data()
    data['admin_users'] = [u for u in data.get('admin_users',[]) if not (u['id']==uid and u['role']!='superadmin')]
    save_data(data)
    flash("O'chirildi.","success")
    return redirect(url_for('admin_users'))

# ══════════════════════════════════════════════════════════
#  ADMIN — PDF EXPORT
# ══════════════════════════════════════════════════════════
@app.route('/control-4cab5d02b42fc18f/export/pdf-report')
@admin_required
def admin_export_pdf():
    """Generate a simple HTML report that browser can print as PDF"""
    data = load_data()
    enr = data['enrollments']
    enrolled = [e for e in enr if e['status']=='yozildi']
    paid = [e for e in enrolled if e.get('payment_status')=='tolangan']
    payments = data.get('payments',[])
    total_rev = sum(int(''.join(filter(str.isdigit, p.get('amount','0') or '0'))) for p in payments)
    course_stats = {}
    for e in enrolled: course_stats[e['course']] = course_stats.get(e['course'],0)+1
    top_courses = sorted(course_stats.items(), key=lambda x:x[1], reverse=True)
    return render_template('admin/pdf_report.html',
        date=datetime.now().strftime('%d.%m.%Y %H:%M'),
        total_enr=len(enr), enrolled=len(enrolled),
        paid=len(paid), total_rev=f"{total_rev:,}",
        top_courses=top_courses,
        recent_payments=payments[:10],
        recent_enr=enr[:15],
        username=session.get('admin_username','Admin'))

# Health Check Endpoint
@app.route('/health')
def health_check():
    """Health check endpoint for monitoring"""
    try:
        # Test database connection if configured
        db_status = "not_configured"
        if using_remote_db():
            try:
                conn = get_db_connection()
                if conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    release_db_connection(conn)
                    db_status = "connected"
                else:
                    db_status = "connection_failed"
            except Exception as e:
                logger.error(f"Health check DB error: {e}")
                db_status = "error"
        
        return jsonify({
            "status": "healthy",
            "timestamp": datetime.now().isoformat(),
            "database": db_status,
            "version": "1.0.0",
            "debug": os.getenv('DEBUG', 'True').lower() == 'true'
        }), 200
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return jsonify({
            "status": "unhealthy",
            "error": str(e),
            "timestamp": datetime.now().isoformat()
        }), 500

if __name__=='__main__':
    if not using_remote_db() and not os.path.exists(DATA_FILE):
        save_data(get_default_data())
    # Initialize database pool
    init_db_pool()
    # Only enable debug in development
    debug_mode = os.getenv("DEBUG", "False").lower() == "true"
    if debug_mode:
        print("\n" + "="*60)
        print("⚠️  DEVELOPMENT MODE - DEBUG ENABLED")
        print("="*60)
        print("\n🔴 DO NOT use this in production!\n")
    app.run(debug=debug_mode, host="127.0.0.1", port=int(os.getenv("PORT", "8000")))
