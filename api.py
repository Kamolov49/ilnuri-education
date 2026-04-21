# ╔══════════════════════════════════════════════════════════════╗
# ║          EDUSITE FastAPI — To'liq REST API                  ║
# ║  Admin | Ustoz (Teacher) | Portal (Student)                 ║
# ║  Ishga tushirish: uvicorn api:app --reload --port 8001      ║
# ╚══════════════════════════════════════════════════════════════╝

from fastapi import FastAPI, HTTPException, Depends, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Optional, List, Any
from datetime import datetime, timedelta, timezone
from functools import wraps
import json, os, base64, hashlib, hmac, secrets, logging
from dotenv import load_dotenv
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# Validate critical environment variables in production
if not os.getenv("DEBUG", "False").lower() == "true":
    secret_key = os.getenv("SECRET_KEY", "")
    if not secret_key or secret_key == "ilm_nuri_api_secret_2025":
        import warnings
        warnings.warn(
            "SECURITY WARNING: SECRET_KEY is not set or using default value in production! "
            "Set a strong SECRET_KEY environment variable.",
            UserWarning
        )

# ── Mavjud app.py dan kerakli funksiyalarni import qilish ──────
import sys
sys.path.insert(0, os.path.dirname(__file__))

from app import (
    load_data, save_data,
    normalize_phone, hash_password, is_hashed_password,
    ensure_security_state, ensure_student_security_state,
    ensure_student_account, get_student_account,
    add_activity, add_notification,
    format_money, parse_money,
    ensure_payment_cycle,
    get_admin_users,
    SECRET_KEY as APP_SECRET_KEY,  # Unified secret key
)

# ══════════════════════════════════════════════════════════════
#  APP & CORS
# ══════════════════════════════════════════════════════════════
# Secret docs URL for security (CHANGE THIS IN PRODUCTION!)
API_DOCS_SECRET = os.getenv("API_DOCS_SECRET", "docs-9f8e7d6c5b4a")

# Disable docs in production for security
docs_url = f"/api/{API_DOCS_SECRET}" if os.getenv("DEBUG", "False").lower() == "true" else None
redoc_url = f"/api/{API_DOCS_SECRET}-redoc" if os.getenv("DEBUG", "False").lower() == "true" else None

app = FastAPI(
    title="EduSite API",
    description="Admin, Ustoz va O'quvchi portali uchun to'liq REST API",
    version="1.0.0",
    docs_url=docs_url,
    redoc_url=redoc_url,
)

# Get allowed origins from environment variable
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS if not os.getenv("DEBUG", "False").lower() == "true" else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

security = HTTPBearer(auto_error=False)
# Use unified SECRET_KEY from app.py
SECRET_KEY = os.getenv("SECRET_KEY", APP_SECRET_KEY)

# Rate Limiter for API
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter

@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    logger.warning(f"Rate limit exceeded: {request.client.host}")
    return JSONResponse(
        status_code=429,
        content={"detail": "Juda ko'p so'rovlar. Biroz kuting."}
    )

# ══════════════════════════════════════════════════════════════
#  JWT TOKEN (sodda, kutubxonasiz)
# ══════════════════════════════════════════════════════════════
def _b64(data: str) -> str:
    return base64.urlsafe_b64encode(data.encode()).decode().rstrip("=")

def _unb64(data: str) -> str:
    pad = 4 - len(data) % 4
    return base64.urlsafe_b64decode(data + "=" * pad).decode()

def create_token(payload: dict, expires_hours: int = 24) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}))
    payload["exp"] = (datetime.now(timezone.utc) + timedelta(hours=expires_hours)).isoformat()
    body = _b64(json.dumps(payload, ensure_ascii=False))
    sig = hmac.new(SECRET_KEY.encode(), f"{header}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"{header}.{body}.{sig}"

def decode_token(token: str) -> dict:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("invalid")
        header, body, sig = parts
        expected = hmac.new(SECRET_KEY.encode(), f"{header}.{body}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise ValueError("signature")
        payload = json.loads(_unb64(body))
        if datetime.fromisoformat(payload["exp"]).replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
            raise ValueError("expired")
        return payload
    except Exception:
        raise HTTPException(status_code=401, detail="Token yaroqsiz yoki muddati tugagan")

# ── Auth dependency'lar ────────────────────────────────────────
def get_current_user(creds: HTTPAuthorizationCredentials = Depends(security)):
    if not creds:
        raise HTTPException(status_code=401, detail="Token kerak")
    return decode_token(creds.credentials)

def admin_auth(user=Depends(get_current_user)):
    if user.get("role") not in ("admin", "superadmin", "manager", "receptionist"):
        raise HTTPException(status_code=403, detail="Admin huquqi yo'q")
    return user

def student_auth(user=Depends(get_current_user)):
    if user.get("type") != "student":
        raise HTTPException(status_code=403, detail="O'quvchi huquqi yo'q")
    return user

def teacher_auth(user=Depends(get_current_user)):
    if user.get("type") != "teacher":
        raise HTTPException(status_code=403, detail="Ustoz huquqi yo'q")
    return user

# ══════════════════════════════════════════════════════════════
#  PYDANTIC MODELLARI
# ══════════════════════════════════════════════════════════════
class AdminLoginIn(BaseModel):
    username: str
    password: str

class StudentLoginIn(BaseModel):
    phone: str
    password: str

class TeacherLoginIn(BaseModel):
    phone: str
    password: str

class EnrollIn(BaseModel):
    name: str
    phone: str
    course: str
    note: Optional[str] = ""

class TrialBookingIn(BaseModel):
    name: str
    phone: str
    course: str
    time: Optional[str] = ""

class HomeworkIn(BaseModel):
    title: str
    desc: Optional[str] = ""
    course: str
    due_date: Optional[str] = ""

class HomeworkSubmitIn(BaseModel):
    note: Optional[str] = ""

class PaymentIn(BaseModel):
    enrollment_id: int
    amount: Any
    method: Optional[str] = "Naqd"
    note: Optional[str] = ""

class AnnouncementIn(BaseModel):
    title: str
    body: str
    target: Optional[str] = "all"

class CourseIn(BaseModel):
    title: str
    subtitle: Optional[str] = ""
    description: Optional[str] = ""
    duration: Optional[str] = ""
    price: Optional[str] = "0"
    level: Optional[str] = "Boshlang'ich"
    icon: Optional[str] = "📚"
    category: Optional[str] = ""
    schedule: Optional[str] = ""
    teacher_id: Optional[int] = None

class TeacherIn(BaseModel):
    name: str
    phone: str
    email: Optional[str] = ""
    role: Optional[str] = ""
    bio: Optional[str] = ""
    salary: Optional[str] = "0"
    portal_password: Optional[str] = "ustoz123"

class StudentProfileIn(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    password: Optional[str] = None

class GoalIn(BaseModel):
    title: str
    target: Optional[int] = 100

class GoalUpdateIn(BaseModel):
    progress: int

class BlogIn(BaseModel):
    title: str
    excerpt: Optional[str] = ""
    body: str
    category: Optional[str] = ""
    emoji: Optional[str] = "📝"

class AlumniIn(BaseModel):
    name: str
    course: str
    company: str
    role: str
    text: Optional[str] = ""

class CalendarEventIn(BaseModel):
    title: str
    date: str
    type: Optional[str] = "event"
    desc: Optional[str] = ""

class BulkMessageIn(BaseModel):
    title: str
    body: str
    target_course: Optional[str] = ""

class EnrollStatusIn(BaseModel):
    status: str
    note: Optional[str] = ""

class AttendanceIn(BaseModel):
    date: str
    records: List[dict]

class VideoIn(BaseModel):
    title: str
    url: str
    course: str
    desc: Optional[str] = ""
    duration: Optional[int] = 0

class MaterialIn(BaseModel):
    title: str
    url: str
    course: str
    type: Optional[str] = "PDF"

class QuizIn(BaseModel):
    title: str
    course: str
    questions: List[dict]

class QuizAnswerIn(BaseModel):
    answers: dict

class UserIn(BaseModel):
    username: str
    password: str
    name: str
    role: Optional[str] = "manager"

class AdminSettingsIn(BaseModel):
    site_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None

# ══════════════════════════════════════════════════════════════
#  YORDAMCHI FUNKSIYALAR
# ══════════════════════════════════════════════════════════════
def check_password(plain: str, hashed: str) -> bool:
    if not hashed:
        return False
    if not is_hashed_password(hashed):
        return plain == hashed
    try:
        parts = hashed.split("$")
        if len(parts) != 4:
            return False
        _, iterations, salt, _ = parts
        return hmac.compare_digest(hashed, hash_password(plain, salt=salt, iterations=int(iterations)))
    except Exception:
        return False

def ok(data=None, msg="OK"):
    return {"success": True, "message": msg, "data": data}

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M")

# ══════════════════════════════════════════════════════════════
#  ── AUTH ENDPOINTS ──
# ══════════════════════════════════════════════════════════════
@app.post("/api/auth/admin/login", tags=["Auth"])
@limiter.limit("5/minute")
async def admin_login(request: Request, body: AdminLoginIn):
    """Admin login — token qaytaradi"""
    data = load_data()
    ensure_security_state(data)
    users = get_admin_users(data)
    user = next((u for u in users if u.get("username") == body.username and u.get("active", True)), None)
    if not user or not check_password(body.password, user.get("password", "")):
        raise HTTPException(status_code=401, detail="Login yoki parol noto'g'ri")
    token = create_token({
        "type": "admin",
        "role": user.get("role", "manager"),
        "username": user["username"],
        "name": user.get("name", ""),
        "uid": user.get("id"),
    })
    return ok({"token": token, "name": user.get("name"), "role": user.get("role")})

@app.post("/api/auth/student/login", tags=["Auth"])
@limiter.limit("10/minute")
async def student_login(request: Request, body: StudentLoginIn):
    """O'quvchi login"""
    data = load_data()
    phone = normalize_phone(body.phone)
    account = get_student_account(data, phone)
    if not account:
        raise HTTPException(status_code=401, detail="Telefon raqam topilmadi")
    if account.get("admin_unlock_required"):
        raise HTTPException(status_code=403, detail="Hisobingiz bloklangan. Admin bilan bog'laning.")
    if not check_password(body.password, account.get("password") or account.get("temp_code", "")):
        raise HTTPException(status_code=401, detail="Parol noto'g'ri")
    enroll = next((e for e in data.get("enrollments", []) if normalize_phone(e.get("phone")) == phone), None)
    token = create_token({
        "type": "student",
        "phone": phone,
        "name": account.get("name", enroll.get("name", "") if enroll else ""),
    })
    return ok({"token": token, "name": account.get("name", ""), "phone": phone})

@app.post("/api/auth/teacher/login", tags=["Auth"])
@limiter.limit("10/minute")
async def teacher_login(request: Request, body: TeacherLoginIn):
    """Ustoz login"""
    data = load_data()
    phone = normalize_phone(body.phone)
    teacher = next((t for t in data.get("teachers", []) if normalize_phone(t.get("phone", "")) == phone and t.get("active", True)), None)
    if not teacher:
        raise HTTPException(status_code=401, detail="Ustoz topilmadi")
    if not check_password(body.password, teacher.get("portal_password", "ustoz123")):
        raise HTTPException(status_code=401, detail="Parol noto'g'ri")
    token = create_token({
        "type": "teacher",
        "teacher_id": teacher["id"],
        "name": teacher.get("name", ""),
        "phone": phone,
    })
    return ok({"token": token, "name": teacher.get("name"), "teacher_id": teacher["id"]})

# ══════════════════════════════════════════════════════════════
#  ── PUBLIC ENDPOINTS ──
# ══════════════════════════════════════════════════════════════
@app.get("/api/public/courses", tags=["Public"])
def public_courses():
    """Barcha faol kurslar"""
    data = load_data()
    courses = [c for c in data.get("courses", []) if c.get("active", True)]
    return ok(courses)

@app.get("/api/public/courses/{cid}", tags=["Public"])
def public_course_detail(cid: int):
    data = load_data()
    course = next((c for c in data.get("courses", []) if c["id"] == cid), None)
    if not course:
        raise HTTPException(404, "Kurs topilmadi")
    return ok(course)

@app.get("/api/public/blog", tags=["Public"])
def public_blog():
    data = load_data()
    posts = [p for p in data.get("blog_posts", []) if p.get("published", True)]
    return ok(posts)

@app.get("/api/public/blog/{bid}", tags=["Public"])
def public_blog_detail(bid: int):
    data = load_data()
    post = next((p for p in data.get("blog_posts", []) if p["id"] == bid), None)
    if not post:
        raise HTTPException(404, "Blog topilmadi")
    post["views"] = post.get("views", 0) + 1
    save_data(data)
    return ok(post)

@app.get("/api/public/faq", tags=["Public"])
def public_faq():
    data = load_data()
    return ok(data.get("faq", []))

@app.get("/api/public/alumni", tags=["Public"])
def public_alumni():
    data = load_data()
    return ok(data.get("alumni", []))

@app.post("/api/public/enroll", tags=["Public"])
def public_enroll(body: EnrollIn):
    """Kursga yozilish"""
    data = load_data()
    course = next((c for c in data.get("courses", []) if c.get("title") == body.course and c.get("active")), None)
    if not course:
        raise HTTPException(400, "Kurs topilmadi yoki faol emas")
    eid = data.get("next_enrollment_id", 1)
    enroll = {
        "id": eid, "name": body.name.strip(),
        "phone": normalize_phone(body.phone),
        "course": body.course, "note": body.note or "",
        "status": "Yangi", "time": now_str(),
        "teacher_id": course.get("teacher_id"),
        "portal_access": False,
    }
    data.setdefault("enrollments", []).append(enroll)
    data["next_enrollment_id"] = eid + 1
    add_activity(data, "Yangi ariza", f"{body.name} — {body.course}", "new")
    save_data(data)
    return ok({"enrollment_id": eid}, "Ariza muvaffaqiyatli yuborildi!")

@app.post("/api/public/trial", tags=["Public"])
def public_trial(body: TrialBookingIn):
    """Ochiq dars uchun yozilish"""
    data = load_data()
    tid = data.get("next_trial_id", 1)
    booking = {
        "id": tid, "name": body.name.strip(),
        "phone": normalize_phone(body.phone),
        "course": body.course, "time": body.time or "",
        "created": now_str(), "status": "Kutilmoqda"
    }
    data.setdefault("trial_bookings", []).append(booking)
    data["next_trial_id"] = tid + 1
    add_activity(data, "Trial ariza", f"{body.name} — {body.course}", "new")
    save_data(data)
    return ok({"trial_id": tid}, "Ro'yxatdan o'tdingiz!")

# ══════════════════════════════════════════════════════════════
#  ── ADMIN ENDPOINTS ──
# ══════════════════════════════════════════════════════════════

# ─── Dashboard ────────────────────────────────────────────────
@app.get("/api/admin/dashboard", tags=["Admin"])
def admin_dashboard(user=Depends(admin_auth)):
    data = load_data()
    enrollments = data.get("enrollments", [])
    active = [e for e in enrollments if e.get("status") not in ("Arxivlandi", "Bekor qilindi")]
    payments = data.get("payments", [])
    total_income = sum(parse_money(p.get("amount", 0)) for p in payments)
    return ok({
        "total_enrollments": len(enrollments),
        "active_students": len(active),
        "total_courses": len(data.get("courses", [])),
        "total_teachers": len(data.get("teachers", [])),
        "total_income": total_income,
        "formatted_income": format_money(total_income),
        "recent_activity": data.get("activity_log", [])[:10],
        "trial_bookings": len(data.get("trial_bookings", [])),
    })

@app.get("/api/admin/stats", tags=["Admin"])
def admin_stats(user=Depends(admin_auth)):
    data = load_data()
    enrollments = data.get("enrollments", [])
    by_course = {}
    for e in enrollments:
        c = e.get("course", "")
        by_course[c] = by_course.get(c, 0) + 1
    by_status = {}
    for e in enrollments:
        s = e.get("status", "Yangi")
        by_status[s] = by_status.get(s, 0) + 1
    return ok({"by_course": by_course, "by_status": by_status, "total": len(enrollments)})

# ─── Arizalar (Enrollments) ────────────────────────────────────
@app.get("/api/admin/arizalar", tags=["Admin"])
def admin_arizalar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("enrollments", []))

@app.get("/api/admin/arizalar/{eid}", tags=["Admin"])
def admin_ariza_detail(eid: int, user=Depends(admin_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid), None)
    if not enroll:
        raise HTTPException(404, "Ariza topilmadi")
    return ok(enroll)

@app.put("/api/admin/arizalar/{eid}", tags=["Admin"])
def admin_ariza_update(eid: int, body: EnrollStatusIn, user=Depends(admin_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid), None)
    if not enroll:
        raise HTTPException(404, "Ariza topilmadi")
    enroll["status"] = body.status
    if body.note:
        enroll["note"] = body.note
    add_activity(data, "Holat yangilandi", f"{enroll['name']} — {body.status}", "update")
    save_data(data)
    return ok(enroll)

@app.post("/api/admin/arizalar/{eid}/portal-access", tags=["Admin"])
def admin_portal_unlock(eid: int, user=Depends(admin_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid), None)
    if not enroll:
        raise HTTPException(404, "Ariza topilmadi")
    phone = normalize_phone(enroll.get("phone", ""))
    ensure_student_account(data, phone, name=enroll.get("name", ""))
    enroll["portal_access"] = True
    add_activity(data, "Portal ochildi", enroll["name"], "update")
    save_data(data)
    return ok(msg="Portal muaffaqiyatli ochildi")

@app.delete("/api/admin/arizalar/{eid}", tags=["Admin"])
def admin_ariza_delete(eid: int, user=Depends(admin_auth)):
    data = load_data()
    before = len(data.get("enrollments", []))
    data["enrollments"] = [e for e in data.get("enrollments", []) if e["id"] != eid]
    if len(data["enrollments"]) == before:
        raise HTTPException(404, "Ariza topilmadi")
    save_data(data)
    return ok(msg="O'chirildi")

# ─── Kurslar ───────────────────────────────────────────────────
@app.get("/api/admin/kurslar", tags=["Admin"])
def admin_kurslar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("courses", []))

@app.post("/api/admin/kurslar", tags=["Admin"])
def admin_kurs_add(body: CourseIn, user=Depends(admin_auth)):
    data = load_data()
    cid = data.get("next_course_id", 1)
    course = {
        "id": cid, "title": body.title, "subtitle": body.subtitle,
        "description": body.description, "duration": body.duration,
        "price": body.price, "level": body.level, "icon": body.icon,
        "category": body.category, "schedule": body.schedule,
        "teacher_id": body.teacher_id, "active": True,
        "lessons": 0, "students": 0,
    }
    data.setdefault("courses", []).append(course)
    data["next_course_id"] = cid + 1
    add_activity(data, "Kurs qo'shildi", body.title, "update")
    save_data(data)
    return ok(course)

@app.put("/api/admin/kurslar/{cid}", tags=["Admin"])
def admin_kurs_update(cid: int, body: CourseIn, user=Depends(admin_auth)):
    data = load_data()
    course = next((c for c in data.get("courses", []) if c["id"] == cid), None)
    if not course:
        raise HTTPException(404, "Kurs topilmadi")
    course.update({k: v for k, v in body.dict().items() if v is not None})
    save_data(data)
    return ok(course)

@app.delete("/api/admin/kurslar/{cid}", tags=["Admin"])
def admin_kurs_delete(cid: int, user=Depends(admin_auth)):
    data = load_data()
    data["courses"] = [c for c in data.get("courses", []) if c["id"] != cid]
    save_data(data)
    return ok(msg="Kurs o'chirildi")

@app.post("/api/admin/kurslar/{cid}/toggle", tags=["Admin"])
def admin_kurs_toggle(cid: int, user=Depends(admin_auth)):
    data = load_data()
    course = next((c for c in data.get("courses", []) if c["id"] == cid), None)
    if not course:
        raise HTTPException(404, "Kurs topilmadi")
    course["active"] = not course.get("active", True)
    save_data(data)
    return ok({"active": course["active"]})

# ─── Ustozlar ──────────────────────────────────────────────────
@app.get("/api/admin/ustozlar", tags=["Admin"])
def admin_ustozlar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("teachers", []))

@app.post("/api/admin/ustozlar", tags=["Admin"])
def admin_ustoz_add(body: TeacherIn, user=Depends(admin_auth)):
    data = load_data()
    tid = data.get("next_teacher_id", 1)
    teacher = {
        "id": tid, "name": body.name, "phone": body.phone,
        "email": body.email, "role": body.role, "bio": body.bio,
        "salary": body.salary, "portal_password": body.portal_password,
        "active": True, "joined": now_str()[:10], "rating": 5.0,
        "students_count": 0, "courses_count": 0,
        "icon": body.name[:1].upper(),
    }
    data.setdefault("teachers", []).append(teacher)
    data["next_teacher_id"] = tid + 1
    add_activity(data, "Ustoz qo'shildi", body.name, "update")
    save_data(data)
    return ok(teacher)

@app.put("/api/admin/ustozlar/{tid}", tags=["Admin"])
def admin_ustoz_update(tid: int, body: TeacherIn, user=Depends(admin_auth)):
    data = load_data()
    teacher = next((t for t in data.get("teachers", []) if t["id"] == tid), None)
    if not teacher:
        raise HTTPException(404, "Ustoz topilmadi")
    teacher.update({k: v for k, v in body.dict().items() if v is not None})
    save_data(data)
    return ok(teacher)

@app.delete("/api/admin/ustozlar/{tid}", tags=["Admin"])
def admin_ustoz_delete(tid: int, user=Depends(admin_auth)):
    data = load_data()
    data["teachers"] = [t for t in data.get("teachers", []) if t["id"] != tid]
    save_data(data)
    return ok(msg="Ustoz o'chirildi")

@app.post("/api/admin/ustozlar/{tid}/toggle", tags=["Admin"])
def admin_ustoz_toggle(tid: int, user=Depends(admin_auth)):
    data = load_data()
    teacher = next((t for t in data.get("teachers", []) if t["id"] == tid), None)
    if not teacher:
        raise HTTPException(404, "Ustoz topilmadi")
    teacher["active"] = not teacher.get("active", True)
    save_data(data)
    return ok({"active": teacher["active"]})

# ─── Moliya (Finance) ─────────────────────────────────────────
@app.get("/api/admin/moliya", tags=["Admin"])
def admin_moliya(user=Depends(admin_auth)):
    data = load_data()
    payments = data.get("payments", [])
    enrollments = data.get("enrollments", [])
    total = sum(parse_money(p.get("amount", 0)) for p in payments)
    debtors = [e for e in enrollments if parse_money(e.get("finance", {}).get("outstanding_month", 0)) > 0]
    return ok({
        "payments": payments,
        "total_collected": total,
        "formatted_total": format_money(total),
        "debtors_count": len(debtors),
        "debtors": debtors,
    })

@app.post("/api/admin/moliya/tolov", tags=["Admin"])
def admin_tolov_add(body: PaymentIn, user=Depends(admin_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == body.enrollment_id), None)
    if not enroll:
        raise HTTPException(404, "Ariza topilmadi")
    pid = data.get("next_payment_id", 1)
    amount = parse_money(body.amount)
    payment = {
        "id": pid, "enrollment_id": body.enrollment_id,
        "name": enroll.get("name"), "course": enroll.get("course"),
        "amount": amount, "method": body.method,
        "note": body.note, "date": now_str(),
    }
    data.setdefault("payments", []).append(payment)
    data["next_payment_id"] = pid + 1
    finance = enroll.setdefault("finance", {})
    finance["outstanding_month"] = max(0, parse_money(finance.get("outstanding_month", 0)) - amount)
    add_activity(data, "To'lov qabul qilindi", f"{enroll['name']} — {amount:,} so'm", "payment")
    add_notification(data, enroll.get("phone", ""), "To'lov qabul qilindi",
                     f"{amount:,} so'm to'lov qabul qilindi", "payment")
    save_data(data)
    return ok(payment)

# ─── Vazifalar (Homeworks) Admin ───────────────────────────────
@app.get("/api/admin/vazifalar", tags=["Admin"])
def admin_vazifalar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("homeworks", []))

@app.post("/api/admin/vazifalar", tags=["Admin"])
def admin_vazifa_add(body: HomeworkIn, user=Depends(admin_auth)):
    data = load_data()
    hwid = data.get("next_homework_id", 1)
    hw = {
        "id": hwid, "title": body.title, "desc": body.desc,
        "course": body.course, "due_date": body.due_date,
        "created_by": user.get("username"), "time": now_str(),
        "submissions": [],
    }
    data.setdefault("homeworks", []).append(hw)
    data["next_homework_id"] = hwid + 1
    add_activity(data, "Vazifa qo'shildi", f"{body.title} — {body.course}", "homework")
    save_data(data)
    return ok(hw)

@app.delete("/api/admin/vazifalar/{hwid}", tags=["Admin"])
def admin_vazifa_delete(hwid: int, user=Depends(admin_auth)):
    data = load_data()
    data["homeworks"] = [h for h in data.get("homeworks", []) if h["id"] != hwid]
    save_data(data)
    return ok(msg="Vazifa o'chirildi")

# ─── Sertifikatlar ─────────────────────────────────────────────
@app.get("/api/admin/sertifikatlar", tags=["Admin"])
def admin_sertifikatlar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("certificates", []))

@app.post("/api/admin/sertifikat/berish", tags=["Admin"])
def admin_sertifikat_berish(body: dict, user=Depends(admin_auth)):
    data = load_data()
    eid = body.get("enrollment_id")
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid), None)
    if not enroll:
        raise HTTPException(404, "Ariza topilmadi")
    cid = data.get("next_certificate_id", 1)
    cert_num = f"ILM-{datetime.now().year}-{cid:04d}"
    cert = {
        "id": cid, "enrollment_id": eid,
        "name": enroll["name"], "course": enroll["course"],
        "date": now_str()[:10], "number": cert_num,
    }
    data.setdefault("certificates", []).append(cert)
    data["next_certificate_id"] = cid + 1
    enroll["status"] = "Tugatdi"
    add_notification(data, enroll.get("phone", ""), "🎓 Sertifikat!",
                     f"{enroll['course']} kursini tugatdingiz! #{cert_num}", "certificate")
    add_activity(data, "Sertifikat berildi", f"{enroll['name']} — {enroll['course']}", "certificate")
    save_data(data)
    return ok(cert)

# ─── E'lonlar ──────────────────────────────────────────────────
@app.get("/api/admin/elonlar", tags=["Admin"])
def admin_elonlar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("announcements", []))

@app.post("/api/admin/elonlar", tags=["Admin"])
def admin_elon_add(body: AnnouncementIn, user=Depends(admin_auth)):
    data = load_data()
    aid = data.get("next_announcement_id", 1)
    ann = {
        "id": aid, "title": body.title, "body": body.body,
        "target": body.target, "time": now_str(),
        "created_by": user.get("username"),
    }
    data.setdefault("announcements", []).append(ann)
    data["next_announcement_id"] = aid + 1
    # Barcha o'quvchilarga bildirishnoma yuborish
    for e in data.get("enrollments", []):
        if body.target == "all" or e.get("course") == body.target:
            add_notification(data, e.get("phone", ""), f"📢 {body.title}", body.body[:80], "announcement")
    add_activity(data, "E'lon yuborildi", body.title, "announcement")
    save_data(data)
    return ok(ann)

@app.delete("/api/admin/elonlar/{aid}", tags=["Admin"])
def admin_elon_delete(aid: int, user=Depends(admin_auth)):
    data = load_data()
    data["announcements"] = [a for a in data.get("announcements", []) if a["id"] != aid]
    save_data(data)
    return ok(msg="E'lon o'chirildi")

# ─── Blog ──────────────────────────────────────────────────────
@app.get("/api/admin/blog", tags=["Admin"])
def admin_blog(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("blog_posts", []))

@app.post("/api/admin/blog", tags=["Admin"])
def admin_blog_add(body: BlogIn, user=Depends(admin_auth)):
    data = load_data()
    bid = data.get("next_blog_id", 1)
    post = {
        "id": bid, "title": body.title, "excerpt": body.excerpt,
        "body": body.body, "category": body.category, "emoji": body.emoji,
        "author": user.get("name", "Admin"), "time": now_str(),
        "published": True, "views": 0,
    }
    data.setdefault("blog_posts", []).append(post)
    data["next_blog_id"] = bid + 1
    save_data(data)
    return ok(post)

@app.delete("/api/admin/blog/{bid}", tags=["Admin"])
def admin_blog_delete(bid: int, user=Depends(admin_auth)):
    data = load_data()
    data["blog_posts"] = [b for b in data.get("blog_posts", []) if b["id"] != bid]
    save_data(data)
    return ok(msg="Post o'chirildi")

# ─── Alumni ────────────────────────────────────────────────────
@app.get("/api/admin/alumni", tags=["Admin"])
def admin_alumni(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("alumni", []))

@app.post("/api/admin/alumni", tags=["Admin"])
def admin_alumni_add(body: AlumniIn, user=Depends(admin_auth)):
    data = load_data()
    aid = data.get("next_alumni_id", 1)
    alumni = {
        "id": aid, "name": body.name, "course": body.course,
        "company": body.company, "role": body.role, "text": body.text,
        "icon": body.name[:1].upper(), "year": str(datetime.now().year),
    }
    data.setdefault("alumni", []).append(alumni)
    data["next_alumni_id"] = aid + 1
    save_data(data)
    return ok(alumni)

@app.delete("/api/admin/alumni/{aid}", tags=["Admin"])
def admin_alumni_delete(aid: int, user=Depends(admin_auth)):
    data = load_data()
    data["alumni"] = [a for a in data.get("alumni", []) if a["id"] != aid]
    save_data(data)
    return ok(msg="O'chirildi")

# ─── Kalendar ──────────────────────────────────────────────────
@app.get("/api/admin/kalendar", tags=["Admin"])
def admin_kalendar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("calendar_events", []))

@app.post("/api/admin/kalendar", tags=["Admin"])
def admin_kalendar_add(body: CalendarEventIn, user=Depends(admin_auth)):
    data = load_data()
    events = data.setdefault("calendar_events", [])
    eid = data.get("next_calendar_id", 1)
    event = {"id": eid, "title": body.title, "date": body.date, "type": body.type, "desc": body.desc}
    events.append(event)
    data["next_calendar_id"] = eid + 1
    save_data(data)
    return ok(event)

@app.delete("/api/admin/kalendar/{eid}", tags=["Admin"])
def admin_kalendar_delete(eid: int, user=Depends(admin_auth)):
    data = load_data()
    data["calendar_events"] = [e for e in data.get("calendar_events", []) if e["id"] != eid]
    save_data(data)
    return ok(msg="O'chirildi")

# ─── Leaderboard ───────────────────────────────────────────────
@app.get("/api/admin/leaderboard", tags=["Admin"])
def admin_leaderboard(user=Depends(admin_auth)):
    data = load_data()
    enrollments = data.get("enrollments", [])
    board = sorted(enrollments, key=lambda e: e.get("xp", 0), reverse=True)[:20]
    return ok(board)

# ─── Hisobotlar (Reports) ──────────────────────────────────────
@app.get("/api/admin/hisobotlar", tags=["Admin"])
def admin_hisobotlar(user=Depends(admin_auth)):
    data = load_data()
    enrollments = data.get("enrollments", [])
    payments = data.get("payments", [])
    total_income = sum(parse_money(p.get("amount", 0)) for p in payments)
    by_course = {}
    for e in enrollments:
        c = e.get("course", "Boshqa")
        by_course[c] = by_course.get(c, 0) + 1
    return ok({
        "total_enrollments": len(enrollments),
        "total_income": total_income,
        "formatted_income": format_money(total_income),
        "by_course": by_course,
        "payments_count": len(payments),
        "certificates_count": len(data.get("certificates", [])),
        "homeworks_count": len(data.get("homeworks", [])),
    })

# ─── Davomat (Attendance) ──────────────────────────────────────
@app.get("/api/admin/davomat", tags=["Admin"])
def admin_davomat(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("attendance", []))

@app.post("/api/admin/davomat/{eid}/update", tags=["Admin"])
def admin_davomat_update(eid: int, body: dict, user=Depends(admin_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid), None)
    if not enroll:
        raise HTTPException(404, "Ariza topilmadi")
    att = enroll.setdefault("attendance", {})
    att[body.get("date", now_str()[:10])] = body.get("status", "keldi")
    save_data(data)
    return ok(msg="Davomat yangilandi")

# ─── Foydalanuvchilar (Admin Users) ────────────────────────────
@app.get("/api/admin/foydalanuvchilar", tags=["Admin"])
def admin_users_list(user=Depends(admin_auth)):
    if user.get("role") != "superadmin":
        raise HTTPException(403, "Faqat superadmin uchun")
    data = load_data()
    users = [{"id": u["id"], "username": u["username"], "name": u["name"],
               "role": u["role"], "active": u["active"]}
             for u in get_admin_users(data)]
    return ok(users)

@app.post("/api/admin/foydalanuvchilar", tags=["Admin"])
def admin_user_add(body: UserIn, user=Depends(admin_auth)):
    if user.get("role") != "superadmin":
        raise HTTPException(403, "Faqat superadmin uchun")
    data = load_data()
    users = get_admin_users(data)
    if any(u["username"] == body.username for u in users):
        raise HTTPException(400, "Bu username band")
    uid = data.get("next_admin_user_id", 10)
    new_user = {
        "id": uid, "username": body.username,
        "password": hash_password(body.password),
        "name": body.name, "role": body.role, "active": True,
    }
    data["admin_users"].append(new_user)
    data["next_admin_user_id"] = uid + 1
    save_data(data)
    return ok(msg=f"'{body.name}' qo'shildi")

@app.post("/api/admin/foydalanuvchilar/{uid}/toggle", tags=["Admin"])
def admin_user_toggle(uid: int, user=Depends(admin_auth)):
    if user.get("role") != "superadmin":
        raise HTTPException(403, "Faqat superadmin uchun")
    data = load_data()
    u = next((x for x in data.get("admin_users", []) if x["id"] == uid), None)
    if not u:
        raise HTTPException(404, "Foydalanuvchi topilmadi")
    u["active"] = not u.get("active", True)
    save_data(data)
    return ok({"active": u["active"]})

# ─── Sozlamalar ────────────────────────────────────────────────
@app.get("/api/admin/sozlamalar", tags=["Admin"])
def admin_sozlamalar(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("settings", {}))

@app.put("/api/admin/sozlamalar", tags=["Admin"])
def admin_sozlamalar_update(body: AdminSettingsIn, user=Depends(admin_auth)):
    if user.get("role") != "superadmin":
        raise HTTPException(403, "Faqat superadmin uchun")
    data = load_data()
    settings = data.setdefault("settings", {})
    settings.update({k: v for k, v in body.dict().items() if v is not None})
    save_data(data)
    return ok(settings)

# ─── Qidiruv ───────────────────────────────────────────────────
@app.get("/api/admin/qidiruv", tags=["Admin"])
def admin_qidiruv(q: str = "", user=Depends(admin_auth)):
    data = load_data()
    q = q.lower()
    results = {
        "enrollments": [e for e in data.get("enrollments", [])
                        if q in e.get("name", "").lower() or q in e.get("phone", "")],
        "teachers": [t for t in data.get("teachers", [])
                     if q in t.get("name", "").lower()],
        "courses": [c for c in data.get("courses", [])
                    if q in c.get("title", "").lower()],
    }
    return ok(results)

# ─── Audit Log ─────────────────────────────────────────────────
@app.get("/api/admin/audit-log", tags=["Admin"])
def admin_audit(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("activity_log", []))

# ─── Ochiq dars (Trial) ────────────────────────────────────────
@app.get("/api/admin/ochiq-dars", tags=["Admin"])
def admin_ochiq_dars(user=Depends(admin_auth)):
    data = load_data()
    return ok(data.get("trial_bookings", []))

@app.put("/api/admin/ochiq-dars/{tid}", tags=["Admin"])
def admin_trial_update(tid: int, body: dict, user=Depends(admin_auth)):
    data = load_data()
    trial = next((t for t in data.get("trial_bookings", []) if t["id"] == tid), None)
    if not trial:
        raise HTTPException(404, "Topilmadi")
    trial.update({k: v for k, v in body.items() if k in ("status", "note")})
    save_data(data)
    return ok(trial)

# ── Bulk xabar ─────────────────────────────────────────────────
@app.post("/api/admin/bulk-xabar", tags=["Admin"])
def admin_bulk_message(body: BulkMessageIn, user=Depends(admin_auth)):
    data = load_data()
    enrollments = data.get("enrollments", [])
    count = 0
    for e in enrollments:
        if not body.target_course or e.get("course") == body.target_course:
            add_notification(data, e.get("phone", ""), body.title, body.body, "bulk")
            count += 1
    add_activity(data, "Ommaviy xabar", f"{count} o'quvchiga yuborildi", "announcement")
    save_data(data)
    return ok({"sent_to": count})

# ══════════════════════════════════════════════════════════════
#  ── USTOZ (TEACHER) ENDPOINTS ──
# ══════════════════════════════════════════════════════════════
@app.get("/api/ustoz/dashboard", tags=["Ustoz"])
def ustoz_dashboard(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    my_enrollments = [e for e in data.get("enrollments", []) if e.get("teacher_id") == tid]
    my_homeworks = [h for h in data.get("homeworks", []) if h.get("teacher_id") == tid]
    notifs = [n for n in data.get("teacher_notifications", []) if n.get("teacher_id") == tid and not n.get("read")]
    return ok({
        "students_count": len(my_enrollments),
        "homeworks_count": len(my_homeworks),
        "unread_notifications": len(notifs),
        "recent_notifications": notifs[:5],
    })

@app.get("/api/ustoz/oquvchilar", tags=["Ustoz"])
def ustoz_oquvchilar(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    enrollments = [e for e in data.get("enrollments", []) if e.get("teacher_id") == tid]
    return ok(enrollments)

@app.get("/api/ustoz/oquvchi/{eid}", tags=["Ustoz"])
def ustoz_oquvchi_detail(eid: int, user=Depends(teacher_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid), None)
    if not enroll or enroll.get("teacher_id") != user["teacher_id"]:
        raise HTTPException(403, "Ruxsat yo'q")
    hws = [h for h in data.get("homeworks", []) if h.get("course") == enroll.get("course")]
    return ok({"enrollment": enroll, "homeworks": hws})

@app.get("/api/ustoz/vazifalar", tags=["Ustoz"])
def ustoz_vazifalar(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    teacher = next((t for t in data.get("teachers", []) if t["id"] == tid), {})
    my_courses = [c.get("title") for c in data.get("courses", []) if c.get("teacher_id") == tid]
    hws = [h for h in data.get("homeworks", []) if h.get("course") in my_courses]
    return ok(hws)

@app.post("/api/ustoz/vazifalar", tags=["Ustoz"])
def ustoz_vazifa_add(body: HomeworkIn, user=Depends(teacher_auth)):
    data = load_data()
    hwid = data.get("next_homework_id", 1)
    hw = {
        "id": hwid, "title": body.title, "desc": body.desc,
        "course": body.course, "due_date": body.due_date,
        "teacher_id": user["teacher_id"],
        "created_by": user.get("name"), "time": now_str(),
        "submissions": [],
    }
    data.setdefault("homeworks", []).append(hw)
    data["next_homework_id"] = hwid + 1
    add_activity(data, "Vazifa qo'shildi", f"{body.title} — {body.course}", "homework")
    save_data(data)
    return ok(hw)

@app.delete("/api/ustoz/vazifalar/{hwid}", tags=["Ustoz"])
def ustoz_vazifa_delete(hwid: int, user=Depends(teacher_auth)):
    data = load_data()
    hw = next((h for h in data.get("homeworks", []) if h["id"] == hwid), None)
    if not hw or hw.get("teacher_id") != user["teacher_id"]:
        raise HTTPException(403, "Ruxsat yo'q")
    data["homeworks"] = [h for h in data["homeworks"] if h["id"] != hwid]
    save_data(data)
    return ok(msg="O'chirildi")

@app.get("/api/ustoz/videolar", tags=["Ustoz"])
def ustoz_videolar(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    my_courses = [c.get("title") for c in data.get("courses", []) if c.get("teacher_id") == tid]
    videos = [v for v in data.get("videos", []) if v.get("course") in my_courses]
    return ok(videos)

@app.post("/api/ustoz/videolar", tags=["Ustoz"])
def ustoz_video_add(body: VideoIn, user=Depends(teacher_auth)):
    data = load_data()
    vid = data.get("next_video_id", 1)
    video = {
        "id": vid, "title": body.title, "url": body.url,
        "course": body.course, "desc": body.desc,
        "duration": body.duration, "teacher_id": user["teacher_id"],
        "time": now_str(), "views": 0,
    }
    data.setdefault("videos", []).append(video)
    data["next_video_id"] = vid + 1
    save_data(data)
    return ok(video)

@app.delete("/api/ustoz/videolar/{vid}", tags=["Ustoz"])
def ustoz_video_delete(vid: int, user=Depends(teacher_auth)):
    data = load_data()
    data["videos"] = [v for v in data.get("videos", []) if v["id"] != vid]
    save_data(data)
    return ok(msg="Video o'chirildi")

@app.get("/api/ustoz/materiallar", tags=["Ustoz"])
def ustoz_materiallar(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    my_courses = [c.get("title") for c in data.get("courses", []) if c.get("teacher_id") == tid]
    materials = [m for m in data.get("materials", []) if m.get("course") in my_courses]
    return ok(materials)

@app.post("/api/ustoz/materiallar", tags=["Ustoz"])
def ustoz_material_add(body: MaterialIn, user=Depends(teacher_auth)):
    data = load_data()
    mid = data.get("next_material_id", 1)
    material = {
        "id": mid, "title": body.title, "url": body.url,
        "course": body.course, "type": body.type,
        "teacher_id": user["teacher_id"], "time": now_str(),
    }
    data.setdefault("materials", []).append(material)
    data["next_material_id"] = mid + 1
    save_data(data)
    return ok(material)

@app.get("/api/ustoz/testlar", tags=["Ustoz"])
def ustoz_testlar(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    quizzes = [q for q in data.get("quizzes", []) if q.get("teacher_id") == tid]
    return ok(quizzes)

@app.post("/api/ustoz/testlar", tags=["Ustoz"])
def ustoz_test_add(body: QuizIn, user=Depends(teacher_auth)):
    data = load_data()
    qid = data.get("next_quiz_id", 1)
    quiz = {
        "id": qid, "title": body.title, "course": body.course,
        "questions": body.questions, "teacher_id": user["teacher_id"],
        "time": now_str(), "active": True,
    }
    data.setdefault("quizzes", []).append(quiz)
    data["next_quiz_id"] = qid + 1
    save_data(data)
    return ok(quiz)

@app.get("/api/ustoz/test/{qid}/natijalar", tags=["Ustoz"])
def ustoz_test_results(qid: int, user=Depends(teacher_auth)):
    data = load_data()
    results = [r for r in data.get("quiz_results", []) if r.get("quiz_id") == qid]
    return ok(results)

@app.get("/api/ustoz/davomat", tags=["Ustoz"])
def ustoz_davomat(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    enrollments = [e for e in data.get("enrollments", []) if e.get("teacher_id") == tid]
    return ok(enrollments)

@app.post("/api/ustoz/davomat/{eid}/update", tags=["Ustoz"])
def ustoz_davomat_update(eid: int, body: dict, user=Depends(teacher_auth)):
    data = load_data()
    enroll = next((e for e in data.get("enrollments", []) if e["id"] == eid and e.get("teacher_id") == user["teacher_id"]), None)
    if not enroll:
        raise HTTPException(403, "Ruxsat yo'q")
    att = enroll.setdefault("attendance", {})
    att[body.get("date", now_str()[:10])] = body.get("status", "keldi")
    save_data(data)
    return ok(msg="Davomat saqlandi")

@app.get("/api/ustoz/jadval", tags=["Ustoz"])
def ustoz_jadval(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    courses = [c for c in data.get("courses", []) if c.get("teacher_id") == tid]
    return ok(courses)

@app.get("/api/ustoz/maosh", tags=["Ustoz"])
def ustoz_maosh(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    teacher = next((t for t in data.get("teachers", []) if t["id"] == tid), None)
    if not teacher:
        raise HTTPException(404, "Ustoz topilmadi")
    salary = parse_money(teacher.get("salary", 0))
    payments = [p for p in data.get("salary_payments", []) if p.get("teacher_id") == tid]
    return ok({"salary": salary, "formatted": format_money(salary), "history": payments})

@app.get("/api/ustoz/elonlar", tags=["Ustoz"])
def ustoz_elonlar(user=Depends(teacher_auth)):
    data = load_data()
    tid = user["teacher_id"]
    anns = [a for a in data.get("announcements", []) if a.get("teacher_id") == tid]
    return ok(anns)

@app.post("/api/ustoz/elonlar", tags=["Ustoz"])
def ustoz_elon_add(body: AnnouncementIn, user=Depends(teacher_auth)):
    data = load_data()
    aid = data.get("next_announcement_id", 1)
    ann = {
        "id": aid, "title": body.title, "body": body.body,
        "teacher_id": user["teacher_id"], "time": now_str(),
    }
    data.setdefault("announcements", []).append(ann)
    data["next_announcement_id"] = aid + 1
    save_data(data)
    return ok(ann)

@app.get("/api/ustoz/profil", tags=["Ustoz"])
def ustoz_profil(user=Depends(teacher_auth)):
    data = load_data()
    teacher = next((t for t in data.get("teachers", []) if t["id"] == user["teacher_id"]), None)
    if not teacher:
        raise HTTPException(404, "Ustoz topilmadi")
    safe = {k: v for k, v in teacher.items() if k != "portal_password"}
    return ok(safe)

# ══════════════════════════════════════════════════════════════
#  ── PORTAL (STUDENT) ENDPOINTS ──
# ══════════════════════════════════════════════════════════════
@app.get("/api/portal/dashboard", tags=["Portal"])
def portal_dashboard(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    notifs = [n for n in data.get("notifications", []) if normalize_phone(n.get("phone", "")) == phone and not n.get("read")]
    certs = [c for c in data.get("certificates", []) if any(normalize_phone(e.get("phone", "")) == phone and e["id"] == c.get("enrollment_id") for e in enrollments)]
    return ok({
        "name": user.get("name"),
        "enrollments": enrollments,
        "unread_notifications": len(notifs),
        "certificates_count": len(certs),
        "total_xp": sum(e.get("xp", 0) for e in enrollments),
    })

@app.get("/api/portal/arizalar", tags=["Portal"])
def portal_arizalar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    return ok([e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone])

@app.get("/api/portal/ariza/{eid}", tags=["Portal"])
def portal_ariza_detail(eid: int, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enroll = next((e for e in data.get("enrollments", [])
                   if e["id"] == eid and normalize_phone(e.get("phone", "")) == phone), None)
    if not enroll:
        raise HTTPException(403, "Ruxsat yo'q")
    return ok(enroll)

@app.get("/api/portal/vazifalar", tags=["Portal"])
def portal_vazifalar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    courses = [e.get("course") for e in enrollments]
    hws = [h for h in data.get("homeworks", []) if h.get("course") in courses]
    # har bir vazifaga topshirgan/topshirmaganini belgilash
    for hw in hws:
        hw["submitted"] = any(
            normalize_phone(s.get("phone", "")) == phone
            for s in hw.get("submissions", [])
        )
    return ok(hws)

@app.post("/api/portal/vazifa/{hwid}/topshir", tags=["Portal"])
def portal_vazifa_submit(hwid: int, body: HomeworkSubmitIn, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    hw = next((h for h in data.get("homeworks", []) if h["id"] == hwid), None)
    if not hw:
        raise HTTPException(404, "Vazifa topilmadi")
    enroll = next((e for e in data.get("enrollments", [])
                   if normalize_phone(e.get("phone", "")) == phone and e.get("course") == hw.get("course")), None)
    if not enroll:
        raise HTTPException(403, "Bu kursga yozilmagan")
    # XP qo'shish
    enroll["xp"] = enroll.get("xp", 0) + 15
    hw.setdefault("submissions", []).append({
        "phone": phone, "name": user.get("name"),
        "note": body.note, "date": now_str(), "done": True,
    })
    add_notification(data, phone, "✅ Vazifa topshirildi!", f"{hw['title']} — +15 XP", "homework")
    add_activity(data, "Vazifa topshirildi", f"{user.get('name')} — {hw['title']}", "homework")
    save_data(data)
    return ok(msg="Vazifa muvaffaqiyatli topshirildi! +15 XP")

@app.get("/api/portal/bildirishnomalar", tags=["Portal"])
def portal_bildirishnomalar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    notifs = [n for n in data.get("notifications", []) if normalize_phone(n.get("phone", "")) == phone]
    # O'qilgan deb belgilash
    for n in notifs:
        n["read"] = True
    save_data(data)
    return ok(notifs)

@app.get("/api/portal/sertifikatlar", tags=["Portal"])
def portal_sertifikatlar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    eids = [e["id"] for e in enrollments]
    certs = [c for c in data.get("certificates", []) if c.get("enrollment_id") in eids]
    return ok(certs)

@app.get("/api/portal/videolar", tags=["Portal"])
def portal_videolar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    courses = [e.get("course") for e in enrollments]
    videos = [v for v in data.get("videos", []) if v.get("course") in courses]
    return ok(videos)

@app.post("/api/portal/video/{vid}/done", tags=["Portal"])
def portal_video_done(vid: int, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    video = next((v for v in data.get("videos", []) if v["id"] == vid), None)
    if not video:
        raise HTTPException(404, "Video topilmadi")
    enroll = next((e for e in data.get("enrollments", [])
                   if normalize_phone(e.get("phone", "")) == phone and e.get("course") == video.get("course")), None)
    if enroll:
        watched = enroll.setdefault("watched_videos", [])
        if vid not in watched:
            watched.append(vid)
            enroll["xp"] = enroll.get("xp", 0) + 5
            add_notification(data, phone, "📹 Video ko'rildi", f"{video['title']} — +5 XP", "video")
    save_data(data)
    return ok(msg="+5 XP qo'shildi!")

@app.get("/api/portal/materiallar", tags=["Portal"])
def portal_materiallar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    courses = [e.get("course") for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    materials = [m for m in data.get("materials", []) if m.get("course") in courses]
    return ok(materials)

@app.get("/api/portal/testlar", tags=["Portal"])
def portal_testlar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    courses = [e.get("course") for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    quizzes = [q for q in data.get("quizzes", []) if q.get("course") in courses and q.get("active")]
    # savol javoblarini yashirish
    for q in quizzes:
        q["question_count"] = len(q.get("questions", []))
    return ok(quizzes)

@app.post("/api/portal/test/{qid}/topshir", tags=["Portal"])
def portal_test_submit(qid: int, body: QuizAnswerIn, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    quiz = next((q for q in data.get("quizzes", []) if q["id"] == qid), None)
    if not quiz:
        raise HTTPException(404, "Test topilmadi")
    # Natijani hisoblash
    correct = 0
    total = len(quiz.get("questions", []))
    for i, q in enumerate(quiz.get("questions", [])):
        if str(body.answers.get(str(i))) == str(q.get("correct")):
            correct += 1
    score = round(correct / total * 100) if total else 0
    xp_earned = correct * 10
    # Natijani saqlash
    result = {
        "quiz_id": qid, "phone": phone, "name": user.get("name"),
        "correct": correct, "total": total, "score": score,
        "xp": xp_earned, "date": now_str(),
    }
    data.setdefault("quiz_results", []).append(result)
    # XP qo'shish
    enroll = next((e for e in data.get("enrollments", [])
                   if normalize_phone(e.get("phone", "")) == phone and e.get("course") == quiz.get("course")), None)
    if enroll:
        enroll["xp"] = enroll.get("xp", 0) + xp_earned
    add_notification(data, phone, f"📝 Test natijasi: {score}%",
                     f"{quiz['title']}: {correct}/{total} to'g'ri +{xp_earned} XP", "quiz")
    save_data(data)
    return ok(result)

@app.get("/api/portal/gamifikatsiya", tags=["Portal"])
def portal_gamifikatsiya(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    total_xp = sum(e.get("xp", 0) for e in enrollments)
    badges = []
    if total_xp >= 50:   badges.append({"name": "Faol o'quvchi", "icon": "⚡"})
    if total_xp >= 100:  badges.append({"name": "Vazifachi", "icon": "📚"})
    if total_xp >= 200:  badges.append({"name": "Bilim izlovchi", "icon": "🔍"})
    if total_xp >= 500:  badges.append({"name": "Champion", "icon": "🏆"})
    level = 1 + total_xp // 100
    return ok({"xp": total_xp, "level": level, "badges": badges})

@app.get("/api/portal/maqsadlar", tags=["Portal"])
def portal_maqsadlar(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    goals = [g for g in data.get("goals", []) if g.get("phone") == phone]
    return ok(goals)

@app.post("/api/portal/maqsadlar", tags=["Portal"])
def portal_maqsad_add(body: GoalIn, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    gid = data.get("next_goal_id", 1)
    goal = {
        "id": gid, "phone": phone, "title": body.title,
        "target": body.target, "progress": 0, "time": now_str(),
    }
    data.setdefault("goals", []).append(goal)
    data["next_goal_id"] = gid + 1
    save_data(data)
    return ok(goal)

@app.put("/api/portal/maqsadlar/{gid}", tags=["Portal"])
def portal_maqsad_update(gid: int, body: GoalUpdateIn, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    goal = next((g for g in data.get("goals", []) if g["id"] == gid and g.get("phone") == phone), None)
    if not goal:
        raise HTTPException(403, "Ruxsat yo'q")
    goal["progress"] = min(body.progress, goal.get("target", 100))
    save_data(data)
    return ok(goal)

@app.delete("/api/portal/maqsadlar/{gid}", tags=["Portal"])
def portal_maqsad_delete(gid: int, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    data["goals"] = [g for g in data.get("goals", []) if not (g["id"] == gid and g.get("phone") == phone)]
    save_data(data)
    return ok(msg="Maqsad o'chirildi")

@app.get("/api/portal/leaderboard", tags=["Portal"])
def portal_leaderboard(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    my_courses = [e.get("course") for e in enrollments]
    all_in_course = [e for e in data.get("enrollments", []) if e.get("course") in my_courses]
    board = sorted(all_in_course, key=lambda e: e.get("xp", 0), reverse=True)[:20]
    my_rank = next((i+1 for i, e in enumerate(board) if normalize_phone(e.get("phone", "")) == phone), None)
    return ok({"leaderboard": board, "my_rank": my_rank})

@app.get("/api/portal/profil", tags=["Portal"])
def portal_profil(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    account = get_student_account(data, phone)
    if not account:
        raise HTTPException(404, "Profil topilmadi")
    safe = {k: v for k, v in account.items() if k not in ("password", "temp_code")}
    return ok(safe)

@app.put("/api/portal/profil", tags=["Portal"])
def portal_profil_update(body: StudentProfileIn, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    accounts = data.setdefault("student_accounts", {})
    account = accounts.get(phone)
    if not account:
        raise HTTPException(404, "Profil topilmadi")
    if body.name:
        account["name"] = body.name
    if body.email:
        account["email"] = body.email
    if body.password:
        account["password"] = hash_password(body.password)
    save_data(data)
    return ok(msg="Profil yangilandi")

@app.get("/api/portal/jadval", tags=["Portal"])
def portal_jadval(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    courses = [e.get("course") for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    course_details = [c for c in data.get("courses", []) if c.get("title") in courses]
    return ok(course_details)

@app.get("/api/portal/chat", tags=["Portal"])
def portal_chat_list(user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enrollments = [e for e in data.get("enrollments", []) if normalize_phone(e.get("phone", "")) == phone]
    return ok(enrollments)

@app.get("/api/portal/chat/{eid}", tags=["Portal"])
def portal_chat_messages(eid: int, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enroll = next((e for e in data.get("enrollments", [])
                   if e["id"] == eid and normalize_phone(e.get("phone", "")) == phone), None)
    if not enroll:
        raise HTTPException(403, "Ruxsat yo'q")
    messages = enroll.get("messages", [])
    return ok(messages)

@app.post("/api/portal/chat/{eid}", tags=["Portal"])
def portal_chat_send(eid: int, body: dict, user=Depends(student_auth)):
    data = load_data()
    phone = user["phone"]
    enroll = next((e for e in data.get("enrollments", [])
                   if e["id"] == eid and normalize_phone(e.get("phone", "")) == phone), None)
    if not enroll:
        raise HTTPException(403, "Ruxsat yo'q")
    msg_text = body.get("message", "").strip()
    if not msg_text:
        raise HTTPException(400, "Xabar bo'sh")
    msg = {
        "from": "student", "name": user.get("name"),
        "text": msg_text, "time": now_str(),
    }
    enroll.setdefault("messages", []).append(msg)
    add_activity(data, "O'quvchi xabari", f"{user.get('name')}: {msg_text[:40]}", "message")
    save_data(data)
    return ok(msg)

# ══════════════════════════════════════════════════════════════
#  ── HEALTH CHECK ──
# ══════════════════════════════════════════════════════════════
@app.get("/api/health", tags=["System"])
def health():
    return {"status": "ok", "time": now_str(), "version": "1.0.0"}

@app.get("/", tags=["System"])
def root():
    return {
        "message": "EduSite API ishlayapti! 🚀",
        "docs": "/api/docs",
        "health": "/api/health",
    }
