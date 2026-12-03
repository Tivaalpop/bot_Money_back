import os
import re
import time
import sqlite3
import hashlib
import random
import string
import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import telebot
from telebot import types

# ==============================================================================
# 1) الإعدادات الأساسية
# ==============================================================================
BOT_TOKEN = os.getenv("MB_BOT_TOKEN", "9069887960:AAHcLRrtEkqeVSnZV4ZR5-TX7dUx2cv9b4I")
ADMIN_IDS = {
    int(x)
    for x in os.getenv("MB_ADMIN_IDS", "1444139300").split(",")
    if x.strip().isdigit()
}
DB_PATH = os.getenv("MB_DB_PATH", "moneyback_ultra_v2.db")

CAIRO_TZ = ZoneInfo("Africa/Cairo")
COOLDOWN_DAYS = 30
REFUND_WINDOW_DAYS = 7

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("MoneyBackUltraV2")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")


def now_cairo() -> datetime:
    return datetime.now(CAIRO_TZ).replace(tzinfo=None)


def format_12h_ar(dt: datetime) -> str:
    period = "AM" if dt.hour < 12 else "PM"
    return f"{dt.strftime('%Y-%m-%d')} الساعة {dt.strftime('%I:%M')} {period} ({dt.strftime('%H:%M')})"


def format_remaining_ar(delta: timedelta) -> str:
    total_mins = max(0, int(delta.total_seconds() // 60))
    days = total_mins // (24 * 60)
    rem = total_mins % (24 * 60)
    hours = rem // 60
    minutes = rem % 60
    return f"{days} يوم و {hours} ساعة و {minutes} دقيقة"


def parse_vf_dt(raw: str) -> datetime | None:
    if not raw:
        return None
    clean = str(raw).strip().replace("Z", "+00:00")
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            dt = datetime.strptime(clean, fmt)
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(clean)
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    except Exception:
        return None


# ==============================================================================
# 2) أزرار ملوّنة ذكية (Colored Inline Buttons)
# ==============================================================================
class ColoredButton(types.InlineKeyboardButton):
    def __init__(self, text: str, callback_data: str, color_style: str | None = None):
        super().__init__(text=text, callback_data=callback_data)
        self.color_style = color_style

    def to_dict(self):
        d = super().to_dict()
        if self.color_style:
            d["style"] = self.color_style
        return d


def btn(text: str, data: str, style: str | None = None) -> ColoredButton:
    return ColoredButton(text=text, callback_data=data, color_style=style)


# ==============================================================================
# 3) قاعدة البيانات (SQLite)
# ==============================================================================
DB_LOCK = threading.Lock()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with DB_LOCK:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                is_banned INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                user_id INTEGER PRIMARY KEY,
                phone TEXT NOT NULL,
                password TEXT NOT NULL,
                access_token TEXT,
                refresh_token TEXT,
                expires_at REAL DEFAULT 0,
                updated_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS refund_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                phone TEXT NOT NULL,
                package_desc TEXT,
                amount REAL DEFAULT 0,
                refunded_at TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_refunds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                phone TEXT NOT NULL,
                enc_product_id TEXT,
                is_transfer INTEGER DEFAULT 0,
                package_desc TEXT,
                amount REAL DEFAULT 0,
                run_at TEXT NOT NULL,
                status TEXT DEFAULT 'PENDING',
                result_msg TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS refund_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                phone TEXT NOT NULL,
                action_type TEXT NOT NULL,
                description TEXT,
                amount TEXT,
                status TEXT NOT NULL,
                detail TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS force_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL UNIQUE,
                title TEXT,
                invite_link TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        cur.execute("INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('maintenance', '0')")
        for aid in ADMIN_IDS:
            cur.execute(
                "INSERT OR IGNORE INTO users (user_id, username, first_name, is_banned, created_at) VALUES (?, ?, ?, 0, ?)",
                (aid, "admin", "Admin", now_cairo().isoformat()),
            )
        conn.commit()
        conn.close()


def register_user(message: types.Message):
    uid = message.from_user.id
    uname = message.from_user.username or ""
    fname = message.from_user.first_name or "مستخدم"
    with DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO users (user_id, username, first_name, is_banned, created_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
            """,
            (uid, uname, fname, now_cairo().isoformat()),
        )
        conn.commit()
        conn.close()


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def is_banned(uid: int) -> bool:
    if uid in ADMIN_IDS:
        return False
    with DB_LOCK:
        conn = get_conn()
        row = conn.execute("SELECT is_banned FROM users WHERE user_id = ?", (uid,)).fetchone()
        conn.close()
    return bool(row and row["is_banned"] == 1)


def get_setting(key: str, default: str = "") -> str:
    with DB_LOCK:
        conn = get_conn()
        row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        conn.close()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    with DB_LOCK:
        conn = get_conn()
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
        conn.close()


def get_force_channels() -> list[dict]:
    with DB_LOCK:
        conn = get_conn()
        rows = conn.execute("SELECT * FROM force_channels ORDER BY id ASC").fetchall()
        conn.close()
    return [dict(r) for r in rows]


def add_force_channel(chat_id: str, title: str, invite_link: str):
    with DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO force_channels (chat_id, title, invite_link, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = excluded.title,
                invite_link = excluded.invite_link
            """,
            (chat_id, title, invite_link, now_cairo().isoformat()),
        )
        conn.commit()
        conn.close()


def remove_force_channel(chat_id: str) -> bool:
    with DB_LOCK:
        conn = get_conn()
        cur = conn.execute("DELETE FROM force_channels WHERE chat_id = ?", (chat_id,))
        conn.commit()
        deleted = cur.rowcount > 0
        conn.close()
    return deleted


def save_session(user_id: int, phone: str, password: str, token: str, refresh_token: str = "", expires_in: int = 900):
    exp_ts = time.time() + max(60, int(expires_in) - 45)
    with DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO sessions (user_id, phone, password, access_token, refresh_token, expires_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                phone = excluded.phone,
                password = excluded.password,
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (user_id, phone, password, token, refresh_token, exp_ts, now_cairo().isoformat()),
        )
        conn.commit()
        conn.close()


def get_session(user_id: int) -> dict | None:
    with DB_LOCK:
        conn = get_conn()
        row = conn.execute("SELECT * FROM sessions WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
    return dict(row) if row else None


def delete_session(user_id: int):
    with DB_LOCK:
        conn = get_conn()
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()


def record_successful_refund(user_id: int, phone: str, package_desc: str, amount: float):
    ts = now_cairo().strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK:
        conn = get_conn()
        conn.execute(
            "INSERT INTO refund_history (user_id, phone, package_desc, amount, refunded_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, phone, package_desc, float(amount or 0.0), ts),
        )
        conn.commit()
        conn.close()


def get_db_last_refund(phone: str) -> dict | None:
    with DB_LOCK:
        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM refund_history WHERE phone = ? ORDER BY refunded_at DESC, id DESC LIMIT 1",
            (phone,),
        ).fetchone()
        conn.close()
    if not row:
        return None
    dt = parse_vf_dt(row["refunded_at"])
    if not dt:
        return None
    return {
        "dt": dt,
        "desc": row["package_desc"] or "باقة فودافون",
        "amount": float(row["amount"] or 0.0),
        "source": "bot_db",
    }


def add_log(user_id: int, phone: str, action_type: str, description: str, amount, status: str, detail: str):
    with DB_LOCK:
        conn = get_conn()
        conn.execute(
            """
            INSERT INTO refund_logs (user_id, phone, action_type, description, amount, status, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, phone, action_type, description, str(amount), status, detail, now_cairo().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        conn.close()


# ==============================================================================
# 4) محرك فودافون (تسجيل الدخول + الاستعلام + قاعدة 30 يوم + تنفيذ الماني باك)
# ==============================================================================
DEVICE_PROFILES = [
    ("HONOR VKJ-NX9", "17", "2026.8.4", "1208"),
    ("Samsung SM-S918B", "14", "2026.4.1", "1139"),
    ("Samsung SM-A515F", "13", "2026.2.3", "1117"),
    ("OPPO CPH2473", "13", "2026.3.1", "1125"),
    ("Xiaomi M2101K7AG", "12", "2026.1.2", "1105"),
    ("Realme RMX3630", "13", "2026.4.1", "1139"),
]
STICKY_FP_CACHE: dict[str, dict[str, str]] = {}


def get_sticky_fingerprint(msisdn: str | None = None) -> dict[str, str]:
    if not msisdn:
        model, os_v, app_v, build_n = random.choice(DEVICE_PROFILES)
        return {
            "device_model": model,
            "os_version": os_v,
            "app_ver": app_v,
            "build_num": build_n,
            "device_id": "".join(random.choices("0123456789abcdef", k=16)),
            "digital_id": "".join(random.choices(string.ascii_uppercase + string.digits, k=13)),
        }
    if msisdn in STICKY_FP_CACHE:
        return STICKY_FP_CACHE[msisdn]

    seed = hashlib.sha256(f"VF_MB_ULTRA_{msisdn}_2026".encode()).hexdigest()
    model, os_v, app_v, build_n = DEVICE_PROFILES[int(seed[:8], 16) % len(DEVICE_PROFILES)]
    chars = string.ascii_uppercase + string.digits
    digital_id = "".join(chars[int(seed[24 + i * 2 : 26 + i * 2], 16) % len(chars)] for i in range(13))
    fp = {
        "device_model": model,
        "os_version": os_v,
        "app_ver": app_v,
        "build_num": build_n,
        "device_id": seed[8:24],
        "digital_id": digital_id,
    }
    STICKY_FP_CACHE[msisdn] = fp
    return fp


def build_mobile_headers(msisdn: str, token: str | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    fp = get_sticky_fingerprint(msisdn)
    headers = {
        "User-Agent": "okhttp/4.12.0",
        "Connection": "Keep-Alive",
        "Accept": "application/json",
        "Accept-Language": "ar",
        "Content-Type": "application/json; charset=UTF-8",
        "clientId": "AnaVodafoneAndroid",
        "x-agent-device": fp["device_model"],
        "x-agent-operatingsystem": fp["os_version"],
        "x-agent-version": fp["app_ver"],
        "x-agent-build": fp["build_num"],
        "device-id": fp["device_id"],
        "digitalId": fp["digital_id"],
        "msisdn": msisdn,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra:
        headers.update(extra)
    return headers


def create_http_session() -> requests.Session:
    s = requests.Session()
    retries = Retry(total=2, backoff_factor=0.35, status_forcelist=[500, 502, 503, 504], allowed_methods=["GET", "POST"])
    adapter = HTTPAdapter(pool_connections=30, pool_maxsize=30, max_retries=retries)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.trust_env = True
    return s


HTTP = create_http_session()


class VodafoneMoneyBackEngine:
    BASE_MOBILE = "https://mobile.vodafone.com.eg"
    BASE_WEB = "https://web.vodafone.com.eg"

    @staticmethod
    def normalize_phone(raw: str) -> str | None:
        digits = "".join(ch for ch in (raw or "").strip() if ch.isdigit())
        if digits.startswith("20") and len(digits) == 12:
            digits = "0" + digits[2:]
        if len(digits) == 11 and digits.startswith("01"):
            return digits
        return None

    def parse_vertical_numbers(self, text: str) -> list[tuple[str, str | None]]:
        """
        يستخرج الأرقام المرسلة عموديًا (سطر تلو الآخر) مع دعم الباسورد المدمج اختياريًا.
        مثال:
        01012345678
        01087654321
        """
        items: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for raw_line in (text or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = re.split(r"[:|\t]+|\s{2,}", line, maxsplit=1)
            phone = self.normalize_phone(parts[0])
            if not phone:
                # محاولة استخراج أول رقم 11 رقمًا أو +20 من السطر
                m = re.search(r"(?:\+?20|0)1[0125]\d{8}", line)
                phone = self.normalize_phone(m.group(0)) if m else None
            if not phone or phone in seen:
                continue
            seen.add(phone)
            inline_pwd = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
            items.append((phone, inline_pwd))
        return items

    @staticmethod
    def parse_vertical_passwords(text: str) -> list[str]:
        """يستخرج كلمات المرور المرسلة عموديًا سطرًا بسطر."""
        pwds: list[str] = []
        for raw_line in (text or "").splitlines():
            p = raw_line.strip()
            if p:
                pwds.append(p)
        return pwds

    def precheck_account(self, phone: str):
        url = f"{self.BASE_MOBILE}/services/dxl/sam/public/secure/serviceAccount"
        params = {
            "@type": "check",
            "$.resources[?(@resourceType=='MSISDN')].IDs[0].value": phone,
        }
        headers = build_mobile_headers(phone, extra={
            "x-api-key": "dgHFYqQT9eKQuhsJXTK0gfSwoWvBCcx6iubr1-cH_qEpRzVwHX16Q97BS-SB64k908o",
            "x-consumer-username": "keyauthpublicconsumer",
            "api-version": "v2",
        })
        try:
            HTTP.get(url, params=params, headers=headers, timeout=20)
        except Exception:
            pass

    def login_with_password(self, phone: str, password: str) -> tuple[bool, str, dict]:
        self.precheck_account(phone)
        url = f"{self.BASE_MOBILE}/auth/realms/vf-realm/protocol/openid-connect/token"
        headers = build_mobile_headers(phone, extra={
            "Content-Type": "application/x-www-form-urlencoded",
            "silentLogin": "true",
        })
        payload = {
            "grant_type": "password",
            "username": phone,
            "password": password,
            "client_secret": "dca0pbLUWXVhXR266Gw1iT5rqwvvJQoN",
            "client_id": "AnaVF",
        }
        try:
            resp = HTTP.post(url, headers=headers, data=payload, timeout=30)
        except Exception as e:
            return False, f"خطأ في الاتصال: {e}", {}

        if resp.status_code == 200:
            data = resp.json()
            token = data.get("access_token")
            if token:
                return True, "تم تسجيل الدخول بنجاح", {
                    "access_token": token,
                    "refresh_token": data.get("refresh_token", ""),
                    "expires_in": int(data.get("expires_in", 900)),
                }
        try:
            err = resp.json()
            msg = err.get("error_description") or err.get("error") or f"HTTP {resp.status_code}"
        except Exception:
            msg = f"HTTP {resp.status_code}"
        return False, f"فشل تسجيل الدخول: {msg}", {}

    def ensure_valid_token(self, user_id: int) -> tuple[bool, str, str]:
        sess = get_session(user_id)
        if not sess:
            return False, "", "أنت غير مسجل دخول حالياً. سجل الدخول أولاً من القائمة."
        phone = sess["phone"]
        if sess["access_token"] and time.time() < float(sess["expires_at"] or 0):
            return True, sess["access_token"], phone

        ok, msg, auth = self.login_with_password(phone, sess["password"])
        if not ok:
            return False, "", msg
        save_session(
            user_id=user_id,
            phone=phone,
            password=sess["password"],
            token=auth["access_token"],
            refresh_token=auth.get("refresh_token", ""),
            expires_in=auth.get("expires_in", 900),
        )
        return True, auth["access_token"], phone

    def fetch_usage_history(self, phone: str, token: str, days: int = 35) -> list:
        end_dt = now_cairo()
        start_dt = end_dt - timedelta(days=days)
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        mobile_url = f"{self.BASE_MOBILE}/services/dxl/usagemng/usage"
        params = {
            "relatedParty.id": phone,
            "validFor.startDateTime": str(start_ms),
            "@type": "BalanceDetails",
            "validFor.endDateTime": str(end_ms),
        }
        headers = build_mobile_headers(phone, token=token, extra={
            "api-host": "UsageManagementHost",
            "api-version": "v2",
        })
        try:
            r = HTTP.get(mobile_url, params=params, headers=headers, timeout=30)
            if r.status_code == 200 and isinstance(r.json(), list):
                return r.json()
        except Exception as e:
            logger.warning("Mobile usage error: %s", e)

        web_url = f"{self.BASE_WEB}/services/dxl/usagemng/usage"
        web_params = {
            "@type": "BalanceDetails",
            "relatedParty.id": phone,
            "validFor.startDateTime": str(start_ms),
            "validFor.endDateTime": str(end_ms),
            "until": "",
            "limit": "20",
        }
        web_headers = {
            "Host": "web.vodafone.com.eg",
            "Authorization": f"Bearer {token}",
            "msisdn": phone,
            "api_id": "WEB",
            "clientId": "WebsiteConsumer",
            "useCase": "creditCardHistory",
            "Accept": "application/json",
            "Accept-Language": "ar",
            "Referer": "https://web.vodafone.com.eg/spa/balanceDetails",
            "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36",
        }
        try:
            rw = HTTP.get(web_url, params=web_params, headers=web_headers, timeout=30)
            if rw.status_code == 200 and isinstance(rw.json(), list):
                return rw.json()
        except Exception as e:
            logger.warning("Web usage error: %s", e)

        return []

    def fetch_consumption_summary(self, phone: str, token: str) -> dict:
        url = f"{self.BASE_MOBILE}/services/dxl/usage/usageConsumptionReport"
        params = {"@type": "aggregated", "bucket.product.publicIdentifier": phone}
        headers = build_mobile_headers(phone, token=token, extra={
            "api-host": "usageConsumptionHost",
            "useCase": "aggregated",
            "api-version": "v2",
        })
        summary = {
            "moneyback_remaining": None,
            "moneyback_used": None,
            "moneyback_unit": "جنيه",
        }
        try:
            r = HTTP.get(url, params=params, headers=headers, timeout=30)
            if r.status_code != 200:
                return summary
            data = r.json()
            if not isinstance(data, list):
                return summary
            for item in data:
                if isinstance(item, dict) and item.get("@type") == "OTHERS":
                    for b in item.get("bucket", []):
                        if isinstance(b, dict) and b.get("usageType") == "money":
                            for bal in b.get("bucketBalance", []):
                                if bal.get("@type") == "Remaining":
                                    rv = bal.get("remainingValue", {})
                                    summary["moneyback_remaining"] = rv.get("amount")
                            for cnt in b.get("bucketCounter", []):
                                if cnt.get("@type") == "Used":
                                    summary["moneyback_used"] = cnt.get("value", {}).get("amount")
        except Exception as e:
            logger.warning("Consumption error: %s", e)
        return summary

    def find_last_refund(self, usage_list: list, phone: str) -> dict | None:
        api_refunds = []
        if isinstance(usage_list, list):
            for entry in usage_list:
                if not isinstance(entry, dict):
                    continue
                etype = (entry.get("type") or "").upper()
                desc = (entry.get("description") or "").strip()
                chars = {
                    c.get("name"): c.get("value")
                    for c in entry.get("usageCharacteristic", [])
                    if isinstance(c, dict)
                }
                internal_name = (chars.get("name") or "").upper()
                rated = entry.get("ratedProductUsage")
                amount = 0.0
                if isinstance(rated, list) and rated and isinstance(rated[0], dict):
                    amount = float(rated[0].get("taxIncludedRatingAmount", 0.0) or 0.0)

                is_refund = (
                    "REFUND" in internal_name
                    or "MONEYBACK" in internal_name
                    or "استرداد" in desc
                    or "refund" in desc.lower()
                    or (etype == "ADJUSTMENT" and amount > 0 and any(k in desc for k in ["باقة", "فليكس", "Bundle", "Flex", "Combo"]))
                )
                if is_refund:
                    dt = parse_vf_dt(entry.get("date", ""))
                    if dt:
                        api_refunds.append({
                            "dt": dt,
                            "desc": desc or internal_name or "باقة فودافون",
                            "amount": abs(amount),
                            "source": "api",
                        })

        db_ref = get_db_last_refund(phone)
        all_refs = api_refunds + ([db_ref] if db_ref else [])
        if not all_refs:
            return None
        all_refs.sort(key=lambda x: x["dt"], reverse=True)
        return all_refs[0]

    def extract_candidates(self, usage_list: list) -> list[dict]:
        now = now_cairo()
        items = []
        if not isinstance(usage_list, list):
            return items

        for entry in usage_list:
            if not isinstance(entry, dict):
                continue
            etype = entry.get("type", "")
            desc = (entry.get("description") or "").strip()
            chars = {
                c.get("name"): c.get("value")
                for c in entry.get("usageCharacteristic", [])
                if isinstance(c, dict)
            }
            ref_flag = (chars.get("RefundableFlag") or "").upper()
            internal_name = chars.get("name") or ""
            enc_id = chars.get("EncProductID")

            amount = 0.0
            rated = entry.get("ratedProductUsage")
            if isinstance(rated, list) and rated and isinstance(rated[0], dict):
                amount = abs(float(rated[0].get("taxIncludedRatingAmount", 0.0) or 0.0))

            dt = parse_vf_dt(entry.get("date", ""))
            is_transfer = ("تحويل" in desc) or ("transfer" in desc.lower())
            is_pkg = (
                etype == "Adjustment"
                and (
                    ref_flag == "Y"
                    or any(k in internal_name.upper() for k in ["SHARK-MIG", "SHARK-REN", "REFUND", "COMBOBUN", "BUNDLE"])
                    or any(k in desc for k in ["باقة", "فليكس", "تحويل", "Bundle", "Combo"])
                )
            )
            if not is_pkg:
                continue

            deadline = (dt + timedelta(days=REFUND_WINDOW_DAYS)) if dt else None
            within_window = True if not deadline else (now <= deadline)
            eligible = bool(ref_flag == "Y" and (enc_id or is_transfer) and within_window)

            items.append({
                "id": len(items),
                "desc": desc or internal_name or "باقة فودافون",
                "amount": amount,
                "date_str": dt.strftime("%Y-%m-%d %H:%M") if dt else (entry.get("date") or "")[:16],
                "dt": dt,
                "enc_id": enc_id,
                "is_transfer": is_transfer,
                "eligible": eligible,
            })

        items.sort(key=lambda x: x["dt"] or datetime.min, reverse=True)
        for idx, it in enumerate(items):
            it["id"] = idx
        return items

    def evaluate_status(self, phone: str, usage_list: list, summary: dict) -> dict:
        now = now_cairo()
        last_ref = self.find_last_refund(usage_list, phone)
        candidates = self.extract_candidates(usage_list)

        mb_rem = summary.get("moneyback_remaining")
        amount_str = f"{mb_rem} جنيه" if mb_rem is not None else "غير ظاهر حاليًا"

        if not last_ref:
            eligible_now = True
            next_dt = now
            rem_text = None
            status_line = "✅ متاح لك ماني باك الآن"
        else:
            next_dt = last_ref["dt"] + timedelta(days=COOLDOWN_DAYS)
            if now < next_dt:
                eligible_now = False
                rem_text = format_remaining_ar(next_dt - now)
                status_line = "❌ غير مسموح لك ماني باك حاليًا"
            else:
                eligible_now = True
                rem_text = None
                status_line = "✅ متاح لك ماني باك الآن"

        return {
            "eligible_now": eligible_now,
            "amount_str": amount_str,
            "status_line": status_line,
            "next_dt": next_dt,
            "rem_text": rem_text,
            "last_ref": last_ref,
            "candidates": candidates,
        }

    def query_single_account_report(self, phone: str, password: str) -> dict:
        ok, login_msg, auth = self.login_with_password(phone, password)
        if not ok:
            return {"ok": False, "phone": phone, "error": login_msg}
        token = auth["access_token"]
        usage_list = self.fetch_usage_history(phone, token, days=35)
        summary = self.fetch_consumption_summary(phone, token)
        status = self.evaluate_status(phone, usage_list, summary)
        return {"ok": True, "phone": phone, "status": status}

    def execute_refund(self, phone: str, token: str, enc_product_id: str | None, is_transfer: bool = False, action_id: str = "6") -> tuple[bool, str]:
        if not is_transfer and not enc_product_id:
            return False, "لا يوجد EncProductID لهذه العملية"

        chars = [{"name": "WorkflowName", "value": "SelfRefund"}]
        if not is_transfer and enc_product_id:
            chars.append({"name": "EncProductID", "value": enc_product_id})
        chars.append({"name": "ActionID", "value": action_id})

        payload = {
            "channel": {"name": "internet"},
            "orderItem": [
                {
                    "action": "add",
                    "product": {
                        "characteristic": chars,
                        "relatedParty": [{"id": phone, "name": "MSISDN", "role": "Subscriber"}],
                    },
                    "eCode": 0,
                }
            ],
            "@type": "MoneyBack",
        }
        headers = build_mobile_headers(phone, token=token, extra={
            "api-host": "ProductOrderingManagement",
            "useCase": "MONEYBACK",
            "api-version": "v2",
        })
        try:
            resp = HTTP.post(f"{self.BASE_MOBILE}/services/dxl/pom/productOrder", headers=headers, json=payload, timeout=30)
        except Exception as e:
            return False, f"خطأ أثناء إرسال طلب الاسترداد: {e}"

        try:
            body = resp.json()
        except Exception:
            body = {}

        if resp.status_code in (200, 201):
            if isinstance(body, dict):
                if body.get("state") == "Completed":
                    return True, "تم استرداد الرصيد بنجاح (Completed)"
                if str(body.get("code", "")) == "2053":
                    return False, "الباقة مستهلكة ولا يمكن استردادها (كود 2053)"
                if body.get("reason") or body.get("message"):
                    return False, f"رفض الطلب: {body.get('reason') or body.get('message')}"
            return True, "تم تنفيذ طلب الاسترداد بنجاح"

        detail = body.get("reason") or body.get("message") or f"HTTP {resp.status_code}" if isinstance(body, dict) else f"HTTP {resp.status_code}"
        return False, f"فشل الاسترداد: {detail}"


engine = VodafoneMoneyBackEngine()

# ==============================================================================
# 5) التحقق من الاشتراك الإجباري للقنوات
# ==============================================================================
def normalize_channel_input(raw: str) -> tuple[str | None, str]:
    txt = (raw or "").strip()
    if not txt:
        return None, ""
    if txt.startswith("https://t.me/") or txt.startswith("http://t.me/"):
        slug = txt.split("t.me/", 1)[1].split("?", 1)[0].strip("/")
        if slug.startswith("+") or slug.startswith("joinchat/"):
            return None, txt
        return f"@{slug.lstrip('@')}", txt
    if txt.startswith("@"):
        return txt, f"https://t.me/{txt.lstrip('@')}"
    if re.fullmatch(r"-100\d{5,15}", txt):
        return txt, ""
    return f"@{txt}", f"https://t.me/{txt}"


def check_force_subscription(uid: int) -> tuple[bool, list[dict]]:
    if is_admin(uid):
        return True, []
    channels = get_force_channels()
    if not channels:
        return True, []

    missing: list[dict] = []
    for ch in channels:
        target = ch["chat_id"]
        try:
            member = bot.get_chat_member(target, uid)
            if member.status in ("left", "kicked"):
                missing.append(ch)
        except Exception as e:
            logger.warning("Force sub check error on %s for %s: %s", target, uid, e)
            missing.append(ch)
    return (len(missing) == 0), missing


def force_sub_markup(missing: list[dict]) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    for idx, ch in enumerate(missing, start=1):
        label_title = ch.get("title") or ch["chat_id"]
        url = ch.get("invite_link") or (f"https://t.me/{ch['chat_id'].lstrip('@')}" if str(ch["chat_id"]).startswith("@") else None)
        if url:
            kb.add(types.InlineKeyboardButton(f"📣 اشتراك في القناة {idx}: {label_title}", url=url))
    kb.add(btn("✅ تم الاشتراك — تحقق الآن", "verify_fsub", style="success"))
    return kb


# ==============================================================================
# 6) حالة المستخدم والذاكرة المؤقتة
# ==============================================================================
USER_STATES: dict[int, dict] = {}
USER_CACHE: dict[int, dict] = {}


def set_state(uid: int, step: str, data: dict | None = None):
    USER_STATES[uid] = {"step": step, "data": data or {}}


def clear_state(uid: int):
    USER_STATES.pop(uid, None)


def get_state(uid: int) -> dict | None:
    return USER_STATES.get(uid)


# ==============================================================================
# 7) القوائم الملوّنة والرسائل
# ==============================================================================
def main_menu_kb(uid: int, logged_in: bool) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    if not logged_in:
        kb.add(btn("🔵 تسجيل الدخول لحساب فودافون", "mb_login", style="primary"))
    else:
        kb.add(
            btn("🟢 استعلام واسترجاع", "mb_check", style="success"),
            btn("🔵 حجز استرجاع باقة في ميعادها", "mb_schedule", style="primary"),
        )
    kb.add(btn("🟣 استعلام لمجموعة أرقام", "mb_bulk_check", style="primary"))
    if logged_in:
        kb.add(btn("🔴 تغيير الرقم / تسجيل خروج", "mb_logout", style="danger"))
    if is_admin(uid):
        kb.add(btn("🛠️ لوحة تحكم الأدمن", "adm_home", style="primary"))
    return kb


def admin_menu_kb() -> types.InlineKeyboardMarkup:
    maint = get_setting("maintenance", "0") == "1"
    maint_btn = (
        btn("🟢 تشغيل البوت (إلغاء الصيانة)", "adm_toggle_maint", style="success")
        if maint
        else btn("🟠 تفعيل وضع الصيانة", "adm_toggle_maint", style="danger")
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        btn("📊 الإحصائيات", "adm_stats", style="primary"),
        btn("📜 آخر العمليات", "adm_logs", style="primary"),
    )
    kb.add(
        btn("📣 اشتراك إجباري", "adm_fsub", style="success"),
        btn("📅 الحجوزات المجدولة", "adm_jobs", style="primary"),
    )
    kb.add(
        btn("📢 بث رسالة جماعية", "adm_broadcast", style="success"),
        btn("🚫 حظر / فك حظر", "adm_ban", style="danger"),
    )
    kb.add(
        maint_btn,
        btn("⬅️ القائمة الرئيسية", "back_main", style="primary"),
    )
    return kb


def guard_access(target) -> tuple[bool, int]:
    uid = target.from_user.id
    if is_banned(uid):
        msg = "⛔ تم حظر حسابك من استخدام البوت."
        if isinstance(target, types.CallbackQuery):
            bot.answer_callback_query(target.id, msg, show_alert=True)
        else:
            bot.send_message(uid, msg)
        return False, uid

    if not is_admin(uid) and get_setting("maintenance", "0") == "1":
        msg = "🟠 البوت في وضع الصيانة حاليًا، يرجى المحاولة لاحقًا."
        if isinstance(target, types.CallbackQuery):
            bot.answer_callback_query(target.id, msg, show_alert=True)
        else:
            bot.send_message(uid, msg)
        return False, uid

    sub_ok, missing = check_force_subscription(uid)
    if not sub_ok:
        warn = "📣 يجب الاشتراك في القنوات الإجبارية أولًا لاستخدام البوت."
        if isinstance(target, types.CallbackQuery):
            bot.answer_callback_query(target.id, warn, show_alert=True)
        bot.send_message(uid, warn, reply_markup=force_sub_markup(missing))
        return False, uid

    return True, uid


def home_text(uid: int) -> str:
    sess = get_session(uid)
    if not sess:
        return (
            "💎 <b>بوت MoneyBack الاحترافي</b>\n\n"
            "سجل دخولك للاستعلام الفوري وحجز المواعيد، أو استخدم زر <b>استعلام لمجموعة أرقام</b> لفحص عدة أرقام دفعة واحدة."
        )
    return (
        "💎 <b>بوت MoneyBack الاحترافي</b>\n\n"
        f"📱 <b>الرقم النشط:</b> <code>{sess['phone']}</code>\n"
        "اختر من الأزرار بالأسفل:"
    )


def format_bulk_results(results: list[dict]) -> str:
    lines = [f"📋 <b>نتيجة استعلام مجموعة الأرقام ({len(results)} رقم)</b>", ""]
    for idx, item in enumerate(results, start=1):
        ph = item["phone"]
        if not item.get("ok"):
            lines.append(f"{idx}) <code>{ph}</code> — ❌ <b>فشل الدخول</b>: {item.get('error', 'خطأ')}")
            lines.append("")
            continue

        st = item["status"]
        lines.append(f"{idx}) <code>{ph}</code>")
        lines.append(f"   • الرصيد المتاح: <b>{st['amount_str']}</b>")
        lines.append(f"   • الحالة: <b>{st['status_line']}</b>")
        if not st["eligible_now"]:
            lines.append(f"   • متاح بعد: <b>{st['rem_text']}</b>")
            lines.append(f"   • التاريخ والوقت: <b>{format_12h_ar(st['next_dt'])}</b>")
        if st.get("last_ref"):
            lr = st["last_ref"]
            lines.append(f"   • آخر باقة مسترجعة: {lr['desc']} ({lr['amount']} جنيه)")
        lines.append("")
    return "\n".join(lines).strip()


# ==============================================================================
# 8) الأوامر والرسائل التفاعلية
# ==============================================================================
@bot.message_handler(commands=["start", "menu"])
def on_start(message: types.Message):
    register_user(message)
    ok, uid = guard_access(message)
    if not ok:
        return
    clear_state(uid)
    sess = get_session(uid)
    bot.send_message(uid, home_text(uid), reply_markup=main_menu_kb(uid, bool(sess)))


@bot.message_handler(commands=["admin"])
def on_admin(message: types.Message):
    register_user(message)
    uid = message.from_user.id
    if not is_admin(uid):
        bot.send_message(uid, "⛔ هذا القسم مخصص للأدمن فقط.")
        return
    clear_state(uid)
    bot.send_message(uid, "🛠️ <b>لوحة تحكم الأدمن</b>\nاختر القسم المطلوب:", reply_markup=admin_menu_kb())


@bot.message_handler(func=lambda m: get_state(m.from_user.id) is not None)
def on_stateful_message(message: types.Message):
    register_user(message)
    ok, uid = guard_access(message)
    if not ok:
        return

    st = get_state(uid)
    if not st:
        return
    step = st["step"]
    data = st["data"]
    txt = (message.text or "").strip()

    if txt in ("/cancel", "إلغاء"):
        clear_state(uid)
        sess = get_session(uid)
        bot.send_message(uid, "✅ تم إلغاء العملية.", reply_markup=main_menu_kb(uid, bool(sess)))
        return

    # 1) تسجيل دخول فردي - الرقم
    if step == "login_phone":
        phone = engine.normalize_phone(txt)
        if not phone:
            bot.send_message(uid, "❌ رقم غير صحيح. أرسل رقم فودافون 11 رقمًا مثل: <code>01019837836</code> أو /cancel للإلغاء.")
            return
        set_state(uid, "login_password", {"phone": phone})
        bot.send_message(uid, f"🔑 أرسل كلمة المرور الخاصة بالرقم <code>{phone}</code>:")
        return

    # 2) تسجيل دخول فردي - كلمة المرور
    if step == "login_password":
        phone = data["phone"]
        clear_state(uid)
        wait = bot.send_message(uid, "⏳ جاري تسجيل الدخول...")
        success, msg, auth = engine.login_with_password(phone, txt)
        try:
            bot.delete_message(uid, wait.message_id)
        except Exception:
            pass

        if not success:
            add_log(uid, phone, "LOGIN", "تسجيل دخول", "-", "FAILED", msg)
            bot.send_message(uid, f"❌ {msg}", reply_markup=main_menu_kb(uid, False))
            return

        save_session(uid, phone, txt, auth["access_token"], auth.get("refresh_token", ""), auth.get("expires_in", 900))
        add_log(uid, phone, "LOGIN", "تسجيل دخول", "-", "SUCCESS", "تم الدخول بنجاح")
        bot.send_message(
            uid,
            f"✅ <b>تم تسجيل الدخول بنجاح</b>\n📱 الرقم: <code>{phone}</code>\n\nاختر الخدمة:",
            reply_markup=main_menu_kb(uid, True),
        )
        return

    # 3) استعلام مجموعة أرقام - استقبال الأرقام بشكل عمودي
    if step == "bulk_numbers":
        parsed = engine.parse_vertical_numbers(txt)
        if not parsed:
            bot.send_message(
                uid,
                "❌ لم يتم التعرف على أرقام صحيحة.\n"
                "أرسل الأرقام بشكل عمودي (كل رقم في سطر)، مثال:\n"
                "<code>01012345678</code>\n"
                "<code>01087654321</code>",
            )
            return

        # لو كل رقم مبعوت ومعه باسورد مدمج في نفس السطر
        if all(inline_pwd for _, inline_pwd in parsed):
            clear_state(uid)
            wait = bot.send_message(uid, f"⏳ جاري فحص {len(parsed)} رقم...")
            results = [engine.query_single_account_report(ph, pw or "") for ph, pw in parsed]
            try:
                bot.delete_message(uid, wait.message_id)
            except Exception:
                pass
            add_log(uid, f"{len(parsed)} أرقام", "BULK_CHECK", "استعلام مجموعة أرقام", "-", "DONE", f"تم فحص {len(results)} رقم")
            sess = get_session(uid)
            bot.send_message(uid, format_bulk_results(results), reply_markup=main_menu_kb(uid, bool(sess)))
            return

        phones_only = [ph for ph, _ in parsed]
        set_state(uid, "bulk_choose_pwd_mode", {"phones": phones_only})
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            btn("🟢 باسورد موحد", "bulk_mode:same", style="success"),
            btn("🔵 باسورد متغير", "bulk_mode:varied", style="primary"),
        )
        kb.add(btn("❌ إلغاء", "back_main", style="danger"))
        bot.send_message(
            uid,
            f"✅ تم استلام <b>{len(phones_only)}</b> رقم بنجاح.\n"
            "هل كلمة المرور <b>موحدة</b> لكل الأرقام أم <b>متغيرة</b> لكل رقم؟",
            reply_markup=kb,
        )
        return

    # 4) استعلام مجموعة أرقام - باسورد موحد
    if step == "bulk_same_pwd":
        phones: list[str] = data["phones"]
        clear_state(uid)
        wait = bot.send_message(uid, f"⏳ جاري فحص {len(phones)} رقم بالباسورد الموحد...")
        results = [engine.query_single_account_report(ph, txt) for ph in phones]
        try:
            bot.delete_message(uid, wait.message_id)
        except Exception:
            pass
        add_log(uid, f"{len(phones)} أرقام", "BULK_SAME", "استعلام جماعي موحد", "-", "DONE", f"تم فحص {len(results)} رقم")
        sess = get_session(uid)
        bot.send_message(uid, format_bulk_results(results), reply_markup=main_menu_kb(uid, bool(sess)))
        return

    # 5) استعلام مجموعة أرقام - باسورد متغير (عمودي بنفس ترتيب الأرقام)
    if step == "bulk_varied_pwd":
        phones: list[str] = data["phones"]
        pwds = engine.parse_vertical_passwords(txt)
        if len(pwds) < len(phones):
            bot.send_message(
                uid,
                f"⚠️ عدد كلمات المرور المرسلة (<b>{len(pwds)}</b>) أقل من عدد الأرقام (<b>{len(phones)}</b>).\n"
                "أرسل كلمات المرور بشكل عمودي (كل باسورد في سطر) بنفس ترتيب الأرقام أو /cancel للإلغاء:",
            )
            return

        clear_state(uid)
        wait = bot.send_message(uid, f"⏳ جاري فحص {len(phones)} رقم بكلمات المرور الخاصة بكل رقم...")
        results = [engine.query_single_account_report(ph, pwds[i]) for i, ph in enumerate(phones)]
        try:
            bot.delete_message(uid, wait.message_id)
        except Exception:
            pass
        add_log(uid, f"{len(phones)} أرقام", "BULK_VARIED", "استعلام جماعي متغير", "-", "DONE", f"تم فحص {len(results)} رقم")
        sess = get_session(uid)
        bot.send_message(uid, format_bulk_results(results), reply_markup=main_menu_kb(uid, bool(sess)))
        return

    # 6) جدولة استرجاع باقة في ميعادها
    if step == "schedule_time":
        target = data.get("target")
        if not target:
            clear_state(uid)
            return

        run_dt = None
        for fmt in ("%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                run_dt = datetime.strptime(txt, fmt)
                break
            except ValueError:
                continue

        if not run_dt:
            bot.send_message(
                uid,
                "❌ صيغة الوقت غير صحيحة.\n"
                "اكتب التاريخ والوقت بهذا الشكل (توقيت مصر): <code>2026-12-05 22:25</code>\n"
                "أو أرسل /cancel للإلغاء.",
            )
            return

        now = now_cairo()
        if run_dt <= now:
            bot.send_message(uid, f"⚠️ اختر وقتًا قادمًا بعد الوقت الحالي ({now.strftime('%Y-%m-%d %H:%M')}).")
            return

        clear_state(uid)
        with DB_LOCK:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO scheduled_refunds (user_id, phone, enc_product_id, is_transfer, package_desc, amount, run_at, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    uid,
                    data["phone"],
                    target.get("enc_id"),
                    1 if target.get("is_transfer") else 0,
                    target.get("desc", "باقة فودافون"),
                    float(target.get("amount") or 0.0),
                    run_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    now.isoformat(),
                ),
            )
            job_id = cur.lastrowid
            conn.commit()
            conn.close()

        add_log(uid, data["phone"], "SCHEDULE", target.get("desc", "باقة"), target.get("amount", 0), "PENDING", f"حجز #{job_id} في {run_dt.strftime('%Y-%m-%d %H:%M')}")
        bot.send_message(
            uid,
            f"📅 <b>تم حجز الاسترجاع في الميعاد بنجاح</b>\n\n"
            f"🆔 رقم الحجز: <code>#{job_id}</code>\n"
            f"📱 الرقم: <code>{data['phone']}</code>\n"
            f"📦 الباقة: <b>{target.get('desc')}</b>\n"
            f"⏰ الموعد: <b>{format_12h_ar(run_dt)}</b>",
            reply_markup=main_menu_kb(uid, True),
        )
        return

    # 7) أوامر الأدمن التفاعلية
    if step == "adm_fsub_add" and is_admin(uid):
        clear_state(uid)
        chat_id, link = normalize_channel_input(txt)
        if not chat_id:
            bot.send_message(uid, "❌ لم يتم التعرف على القناة. أرسل <code>@username</code> أو <code>-100xxxxxxxxxx</code> أو رابط قناة عام.", reply_markup=admin_menu_kb())
            return
        ch_title = chat_id
        try:
            chat_obj = bot.get_chat(chat_id)
            ch_title = getattr(chat_obj, "title", None) or chat_id
            if getattr(chat_obj, "username", None) and not link:
                link = f"https://t.me/{chat_obj.username}"
        except Exception as e:
            logger.warning("get_chat warning for %s: %s", chat_id, e)

        add_force_channel(chat_id, ch_title, link)
        bot.send_message(
            uid,
            f"✅ <b>تمت إضافة قناة الاشتراك الإجباري</b>\n• القناة: <b>{ch_title}</b>\n• المعرف: <code>{chat_id}</code>\n\n⚠️ تأكد أن البوت أدمن داخل القناة.",
            reply_markup=admin_menu_kb(),
        )
        return

    if step == "adm_fsub_remove" and is_admin(uid):
        clear_state(uid)
        target_id, _ = normalize_channel_input(txt)
        key = target_id or txt.strip()
        removed = remove_force_channel(key)
        msg = f"🗑️ تم حذف القناة <code>{key}</code> من الاشتراك الإجباري." if removed else f"⚠️ لم يتم العثور على القناة <code>{key}</code>."
        bot.send_message(uid, msg, reply_markup=admin_menu_kb())
        return

    if step == "adm_broadcast_msg" and is_admin(uid):
        clear_state(uid)
        with DB_LOCK:
            conn = get_conn()
            rows = conn.execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()
            conn.close()
        ok_cnt, fail_cnt = 0, 0
        for r in rows:
            try:
                bot.send_message(r["user_id"], f"📢 <b>إشعار من الإدارة:</b>\n\n{txt}")
                ok_cnt += 1
                time.sleep(0.05)
            except Exception:
                fail_cnt += 1
        bot.send_message(uid, f"✅ تم البث.\n📤 نجح: <b>{ok_cnt}</b> | ⚠️ فشل: <b>{fail_cnt}</b>", reply_markup=admin_menu_kb())
        return

    if step == "adm_ban_target" and is_admin(uid):
        clear_state(uid)
        if not txt.isdigit():
            bot.send_message(uid, "❌ أرسل User ID رقمي صحيح.", reply_markup=admin_menu_kb())
            return
        t_uid = int(txt)
        if t_uid in ADMIN_IDS:
            bot.send_message(uid, "⚠️ لا يمكن حظر أدمن.", reply_markup=admin_menu_kb())
            return
        with DB_LOCK:
            conn = get_conn()
            row = conn.execute("SELECT is_banned FROM users WHERE user_id = ?", (t_uid,)).fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO users (user_id, username, first_name, is_banned, created_at) VALUES (?, '', 'User', 1, ?)",
                    (t_uid, now_cairo().isoformat()),
                )
                new_b = 1
            else:
                new_b = 0 if row["is_banned"] == 1 else 1
                conn.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (new_b, t_uid))
            conn.commit()
            conn.close()
        lbl = "محظور 🚫" if new_b == 1 else "مفعل ✅"
        bot.send_message(uid, f"تم تحديث حالة <code>{t_uid}</code> إلى: <b>{lbl}</b>", reply_markup=admin_menu_kb())
        return


# ==============================================================================
# 9) معالجة ضغطات الأزرار (Callbacks)
# ==============================================================================
@bot.callback_query_handler(func=lambda call: True)
def on_callback(call: types.CallbackQuery):
    data = call.data or ""
    uid = call.from_user.id

    if data == "verify_fsub":
        bot.answer_callback_query(call.id)
        sub_ok, missing = check_force_subscription(uid)
        if not sub_ok:
            bot.send_message(uid, "❌ ما زال اشتراكك غير مكتمل في القنوات التالية:", reply_markup=force_sub_markup(missing))
            return
        sess = get_session(uid)
        bot.send_message(uid, "✅ تم التحقق من الاشتراك بنجاح!\n\n" + home_text(uid), reply_markup=main_menu_kb(uid, bool(sess)))
        return

    ok, uid = guard_access(call)
    if not ok:
        return

    bot.answer_callback_query(call.id)

    if data == "back_main":
        clear_state(uid)
        sess = get_session(uid)
        bot.edit_message_text(home_text(uid), uid, call.message.message_id, reply_markup=main_menu_kb(uid, bool(sess)))
        return

    if data == "mb_login":
        set_state(uid, "login_phone")
        bot.send_message(uid, "📱 أرسل رقم فودافون (مثال: <code>01019837836</code>) أو /cancel للإلغاء:")
        return

    if data == "mb_logout":
        clear_state(uid)
        delete_session(uid)
        USER_CACHE.pop(uid, None)
        bot.edit_message_text("✅ تم تسجيل الخروج.\n\n" + home_text(uid), uid, call.message.message_id, reply_markup=main_menu_kb(uid, False))
        return

    # استعلام لمجموعة أرقام (عمودي)
    if data == "mb_bulk_check":
        set_state(uid, "bulk_numbers")
        bot.send_message(
            uid,
            "📋 <b>استعلام لمجموعة أرقام</b>\n\n"
            "أرسل الأرقام الآن <b>بشكل عمودي</b> (كل رقم في سطر)، مثال:\n"
            "<code>01012345678</code>\n"
            "<code>01087654321</code>\n"
            "<code>01055566677</code>\n\n"
            "أو أرسل /cancel للإلغاء.",
        )
        return

    if data == "bulk_mode:same":
        st = get_state(uid)
        phones = (st or {}).get("data", {}).get("phones", [])
        if not phones:
            bot.send_message(uid, "⚠️ انتهت الجلسة، اضغط على «استعلام لمجموعة أرقام» مرة أخرى.")
            return
        set_state(uid, "bulk_same_pwd", {"phones": phones})
        bot.send_message(uid, f"🔑 أرسل كلمة المرور الموحدة لعدد <b>{len(phones)}</b> رقم:")
        return

    if data == "bulk_mode:varied":
        st = get_state(uid)
        phones = (st or {}).get("data", {}).get("phones", [])
        if not phones:
            bot.send_message(uid, "⚠️ انتهت الجلسة، اضغط على «استعلام لمجموعة أرقام» مرة أخرى.")
            return
        set_state(uid, "bulk_varied_pwd", {"phones": phones})
        preview = "\n".join(f"{i+1}) <code>{p}</code>" for i, p in enumerate(phones[:8]))
        bot.send_message(
            uid,
            f"🔑 أرسل كلمات المرور <b>بشكل عمودي</b> (كل باسورد في سطر) بنفس ترتيب الأرقام ({len(phones)} باسورد):\n\n{preview}",
        )
        return

    # زر 1: استعلام واسترجاع (مع قاعدة الـ 30 يومًا)
    if data == "mb_check":
        valid, token, phone = engine.ensure_valid_token(uid)
        if not valid:
            bot.send_message(uid, f"❌ {phone}", reply_markup=main_menu_kb(uid, False))
            return

        wait = bot.send_message(uid, f"🔍 جاري فحص رصيد وسجل الماني باك للرقم <code>{phone}</code>...")
        usage_list = engine.fetch_usage_history(phone, token, days=35)
        summary = engine.fetch_consumption_summary(phone, token)
        status = engine.evaluate_status(phone, usage_list, summary)
        USER_CACHE[uid] = {"phone": phone, "status": status}

        try:
            bot.delete_message(uid, wait.message_id)
        except Exception:
            pass

        lines = [
            "💰 <b>استعلام رصيد الماني باك</b>",
            "",
            f"الرصيد المتاح: <b>{status['amount_str']}</b>",
            "",
            f"📊 حالة الماني باك: <b>{status['status_line']}</b>",
        ]

        kb = types.InlineKeyboardMarkup(row_width=1)

        if not status["eligible_now"]:
            lines.append(f"⏳ متاح بعد <b>{status['rem_text']}</b>")
            lines.append(f"📅 سيكون متاح بتاريخ <b>{format_12h_ar(status['next_dt'])}</b>")
            if status["last_ref"]:
                lr = status["last_ref"]
                lines.extend([
                    "",
                    "🔄 <b>آخر باقة تم استرجاعها:</b>",
                    f"• الباقة: {lr['desc']}",
                    f"• القيمة: {lr['amount']} جنيه",
                    f"• التاريخ: <code>{lr['dt'].strftime('%Y-%m-%d %H:%M')}</code>",
                ])
            if status["candidates"]:
                top_pkg = status["candidates"][0]
                kb.add(
                    btn(
                        f"🔵 حجز استرجاع في الموعد المتاح ({top_pkg['desc'][:22]})",
                        f"sched_auto_eta:{top_pkg['id']}",
                        style="primary",
                    )
                )
            add_log(uid, phone, "CHECK_30D", "استعلام ماني باك", status["amount_str"], "COOLDOWN", f"متاح {format_12h_ar(status['next_dt'])}")
        else:
            lines.append("✨ يمكنك استرجاع الباقة المؤهلة الآن.")
            if status["last_ref"]:
                lr = status["last_ref"]
                lines.extend([
                    "",
                    "🔄 <b>آخر باقة تم استرجاعها:</b>",
                    f"• الباقة: {lr['desc']} ({lr['amount']} جنيه)",
                    f"• التاريخ: <code>{lr['dt'].strftime('%Y-%m-%d %H:%M')}</code>",
                ])

            elig_ops = [c for c in status["candidates"] if c["eligible"]]
            if elig_ops:
                for op in elig_ops[:4]:
                    kb.add(
                        btn(
                            f"🟢 استرداد الآن: {op['desc'][:24]} ({op['amount']} ج)",
                            f"do_refund:{op['id']}",
                            style="success",
                        )
                    )
            else:
                lines.append("\n⚠️ لا توجد باقة بمؤشر قابلية فوري (<code>RefundableFlag=Y</code>) في السجل الحالي، يمكنك حجز استرجاع باقة في ميعادها.")
            add_log(uid, phone, "CHECK_30D", "استعلام ماني باك", status["amount_str"], "AVAILABLE", "متاح")

        kb.add(
            btn("🔵 حجز استرجاع باقة في ميعادها", "mb_schedule", style="primary"),
            btn("🟣 استعلام لمجموعة أرقام", "mb_bulk_check", style="primary"),
            btn("⬅️ القائمة الرئيسية", "back_main", style="danger"),
        )
        bot.send_message(uid, "\n".join(lines), reply_markup=kb)
        return

    # تنفيذ استرداد فوري
    if data.startswith("do_refund:"):
        try:
            idx = int(data.split(":", 1)[1])
        except ValueError:
            return
        cached = USER_CACHE.get(uid)
        if not cached:
            bot.send_message(uid, "⚠️ اضغط على «استعلام واسترجاع» لتحديث البيانات أولًا.")
            return
        target = next((c for c in cached["status"]["candidates"] if c["id"] == idx), None)
        if not target:
            bot.send_message(uid, "⚠️ لم يتم العثور على العملية.")
            return

        valid, token, phone = engine.ensure_valid_token(uid)
        if not valid:
            bot.send_message(uid, f"❌ {phone}")
            return

        ok_ref, msg = engine.execute_refund(phone, token, target.get("enc_id"), bool(target.get("is_transfer")), action_id="6")
        if ok_ref:
            record_successful_refund(uid, phone, target["desc"], target["amount"])
            add_log(uid, phone, "REFUND_NOW", target["desc"], target["amount"], "SUCCESS", msg)
            bot.send_message(
                uid,
                f"✅ <b>تم استرجاع الباقة بنجاح</b>\n\n"
                f"📱 الرقم: <code>{phone}</code>\n"
                f"📦 الباقة: <b>{target['desc']}</b>\n"
                f"💰 القيمة: <b>{target['amount']} جنيه</b>\n"
                f"📝 الحالة: {msg}",
                reply_markup=main_menu_kb(uid, True),
            )
        else:
            add_log(uid, phone, "REFUND_NOW", target["desc"], target["amount"], "FAILED", msg)
            bot.send_message(
                uid,
                f"❌ <b>تعذر إتمام الاسترداد</b>\n\n"
                f"📱 الرقم: <code>{phone}</code>\n"
                f"📦 الباقة: <b>{target['desc']}</b>\n"
                f"📝 السبب: {msg}",
                reply_markup=main_menu_kb(uid, True),
            )
        return

    # حجز تلقائي على موعد الإتاحة المحسوب (+30 يومًا)
    if data.startswith("sched_auto_eta:"):
        try:
            idx = int(data.split(":", 1)[1])
        except ValueError:
            return
        cached = USER_CACHE.get(uid)
        if not cached:
            bot.send_message(uid, "⚠️ أعد الاستعلام أولًا.")
            return
        target = next((c for c in cached["status"]["candidates"] if c["id"] == idx), None)
        eta_dt: datetime = cached["status"]["next_dt"]
        if not target or not eta_dt or eta_dt <= now_cairo():
            bot.send_message(uid, "⚠️ الموعد المحسوب غير متاح كحجز مستقبلي.")
            return

        phone = cached["phone"]
        now = now_cairo()
        with DB_LOCK:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO scheduled_refunds (user_id, phone, enc_product_id, is_transfer, package_desc, amount, run_at, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    uid,
                    phone,
                    target.get("enc_id"),
                    1 if target.get("is_transfer") else 0,
                    target.get("desc", "باقة فودافون"),
                    float(target.get("amount") or 0.0),
                    eta_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    now.isoformat(),
                ),
            )
            job_id = cur.lastrowid
            conn.commit()
            conn.close()

        add_log(uid, phone, "SCHEDULE_ETA", target["desc"], target["amount"], "PENDING", f"حجز #{job_id} في {eta_dt.strftime('%Y-%m-%d %H:%M')}")
        bot.send_message(
            uid,
            f"📅 <b>تم حجز الاسترجاع في موعد الإتاحة تلقائيًا</b>\n\n"
            f"🆔 رقم الحجز: <code>#{job_id}</code>\n"
            f"📱 الرقم: <code>{phone}</code>\n"
            f"📦 الباقة: <b>{target['desc']}</b>\n"
            f"⏰ موعد التنفيذ: <b>{format_12h_ar(eta_dt)}</b>",
            reply_markup=main_menu_kb(uid, True),
        )
        return

    # زر 2: حجز استرجاع باقة في ميعادها
    if data == "mb_schedule":
        valid, token, phone = engine.ensure_valid_token(uid)
        if not valid:
            bot.send_message(uid, f"❌ {phone}", reply_markup=main_menu_kb(uid, False))
            return

        wait = bot.send_message(uid, "⏳ جاري جلب الباقات والعمليات للحجز...")
        usage_list = engine.fetch_usage_history(phone, token, days=35)
        summary = engine.fetch_consumption_summary(phone, token)
        status = engine.evaluate_status(phone, usage_list, summary)
        USER_CACHE[uid] = {"phone": phone, "status": status}

        try:
            bot.delete_message(uid, wait.message_id)
        except Exception:
            pass

        opts = status["candidates"][:6]
        if not opts:
            bot.send_message(uid, "⚠️ لا توجد باقات مسجلة في السجل لحجز استرجاعها.", reply_markup=main_menu_kb(uid, True))
            return

        kb = types.InlineKeyboardMarkup(row_width=1)
        lines = [
            "⏱️ <b>حجز استرجاع باقة في ميعادها</b>",
            f"📱 الرقم: <code>{phone}</code>",
            "اختر الباقة التي تريد جدولة استرجاعها:",
        ]
        for op in opts:
            lines.append(f"• <b>{op['desc']}</b> — <code>{op['amount']}</code> ج ({op['date_str']})")
            kb.add(btn(f"🔵 حجز: {op['desc'][:28]}", f"sched_pick:{op['id']}", style="primary"))

        kb.add(btn("⬅️ القائمة الرئيسية", "back_main", style="danger"))
        bot.send_message(uid, "\n".join(lines), reply_markup=kb)
        return

    if data.startswith("sched_pick:"):
        try:
            idx = int(data.split(":", 1)[1])
        except ValueError:
            return
        cached = USER_CACHE.get(uid)
        if not cached:
            bot.send_message(uid, "⚠️ افتح قائمة الحجز مرة أخرى لتحديث البيانات.")
            return
        target = next((c for c in cached["status"]["candidates"] if c["id"] == idx), None)
        if not target:
            bot.send_message(uid, "⚠️ العملية غير متاحة.")
            return

        set_state(uid, "schedule_time", {"phone": cached["phone"], "target": target})
        bot.send_message(
            uid,
            f"🗓️ <b>تحديد موعد الحجز</b>\n"
            f"📦 الباقة: <b>{target['desc']}</b>\n"
            f"⏰ الوقت الحالي (القاهرة): <code>{now_cairo().strftime('%Y-%m-%d %H:%M')}</code>\n\n"
            "أرسل التاريخ والوقت المطلوب للتنفيذ:\n"
            "<code>YYYY-MM-DD HH:MM</code>\n"
            "مثال: <code>2026-12-05 22:25</code>\n"
            "أو أرسل /cancel للإلغاء.",
        )
        return

    # ==========================================================================
    # 10) لوحة تحكم الأدمن (شاملة الاشتراك الإجباري)
    # ==========================================================================
    if data.startswith("adm_"):
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "غير مصرح", show_alert=True)
            return

        if data == "adm_home":
            clear_state(uid)
            bot.edit_message_text("🛠️ <b>لوحة تحكم الأدمن</b>\nاختر القسم:", uid, call.message.message_id, reply_markup=admin_menu_kb())
            return

        if data == "adm_fsub":
            chs = get_force_channels()
            if not chs:
                ch_txt = "لا توجد قنوات اشتراك إجباري مضافة حاليًا."
            else:
                ch_txt = "\n".join(f"• <b>{c.get('title') or c['chat_id']}</b> — <code>{c['chat_id']}</code>" for c in chs)
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                btn("➕ إضافة قناة", "adm_fsub_add_btn", style="success"),
                btn("🗑️ حذف قناة", "adm_fsub_del_btn", style="danger"),
            )
            kb.add(btn("⬅️ رجوع للأدمن", "adm_home", style="primary"))
            bot.edit_message_text(
                f"📣 <b>إدارة قنوات الاشتراك الإجباري</b>\n\n{ch_txt}\n\n⚠️ يجب رفع البوت أدمن في كل قناة مضافة.",
                uid,
                call.message.message_id,
                reply_markup=kb,
            )
            return

        if data == "adm_fsub_add_btn":
            set_state(uid, "adm_fsub_add")
            bot.send_message(
                uid,
                "➕ أرسل معرف القناة أو رابطها لإضافتها للاشتراك الإجباري:\n"
                "• مثال يوزر: <code>@MyChannel</code>\n"
                "• مثال ID: <code>-1001234567890</code>\n"
                "أو أرسل /cancel للإلغاء.",
            )
            return

        if data == "adm_fsub_del_btn":
            set_state(uid, "adm_fsub_remove")
            bot.send_message(uid, "🗑️ أرسل معرف القناة (<code>@username</code> أو <code>-100...</code>) لحذفها (أو /cancel للإلغاء):")
            return

        if data == "adm_toggle_maint":
            curr = get_setting("maintenance", "0") == "1"
            set_setting("maintenance", "0" if curr else "1")
            bot.edit_message_text("🛠️ <b>لوحة تحكم الأدمن</b>\nتم تحديث حالة الصيانة.", uid, call.message.message_id, reply_markup=admin_menu_kb())
            return

        if data == "adm_stats":
            with DB_LOCK:
                conn = get_conn()
                u_cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
                b_cnt = conn.execute("SELECT COUNT(*) AS c FROM users WHERE is_banned = 1").fetchone()["c"]
                s_cnt = conn.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()["c"]
                p_cnt = conn.execute("SELECT COUNT(*) AS c FROM scheduled_refunds WHERE status = 'PENDING'").fetchone()["c"]
                d_cnt = conn.execute("SELECT COUNT(*) AS c FROM scheduled_refunds WHERE status = 'DONE'").fetchone()["c"]
                r_cnt = conn.execute("SELECT COUNT(*) AS c FROM refund_history").fetchone()["c"]
                f_cnt = conn.execute("SELECT COUNT(*) AS c FROM force_channels").fetchone()["c"]
                conn.close()

            txt = (
                "📊 <b>إحصائيات البوت</b>\n\n"
                f"👥 المستخدمون: <code>{u_cnt}</code>\n"
                f"🚫 المحظورون: <code>{b_cnt}</code>\n"
                f"🔐 الجلسات النشطة: <code>{s_cnt}</code>\n"
                f"📣 قنوات الاشتراك الإجباري: <code>{f_cnt}</code>\n"
                f"⏳ حجوزات منتظرة: <code>{p_cnt}</code>\n"
                f"✅ حجوزات منفذة: <code>{d_cnt}</code>\n"
                f"💸 استردادات ناجحة مسجلة: <code>{r_cnt}</code>"
            )
            bot.edit_message_text(txt, uid, call.message.message_id, reply_markup=admin_menu_kb())
            return

        if data == "adm_logs":
            with DB_LOCK:
                conn = get_conn()
                rows = conn.execute("SELECT * FROM refund_logs ORDER BY id DESC LIMIT 10").fetchall()
                conn.close()
            if not rows:
                txt = "📜 لا توجد سجلات حتى الآن."
            else:
                lines = ["📜 <b>آخر 10 عمليات:</b>\n"]
                for r in rows:
                    lines.append(f"• <code>{r['created_at']}</code> | <code>{r['phone']}</code> | {r['action_type']} | <b>{r['status']}</b>\n  {r['detail']}")
                txt = "\n".join(lines)
            bot.edit_message_text(txt, uid, call.message.message_id, reply_markup=admin_menu_kb())
            return

        if data == "adm_jobs":
            with DB_LOCK:
                conn = get_conn()
                rows = conn.execute("SELECT * FROM scheduled_refunds ORDER BY id DESC LIMIT 10").fetchall()
                conn.close()
            if not rows:
                txt = "📅 لا توجد حجوزات حاليًا."
            else:
                lines = ["📅 <b>آخر 10 حجوزات:</b>\n"]
                for r in rows:
                    lines.append(f"• <code>#{r['id']}</code> | <code>{r['phone']}</code> | <code>{r['run_at']}</code> | <b>{r['status']}</b>\n  {r['package_desc']}")
                txt = "\n".join(lines)
            bot.edit_message_text(txt, uid, call.message.message_id, reply_markup=admin_menu_kb())
            return

        if data == "adm_broadcast":
            set_state(uid, "adm_broadcast_msg")
            bot.send_message(uid, "📢 أرسل نص الرسالة الجماعية (أو /cancel للإلغاء):")
            return

        if data == "adm_ban":
            set_state(uid, "adm_ban_target")
            bot.send_message(uid, "🚫 أرسل Telegram User ID لحظر أو فك حظر المستخدم (أو /cancel للإلغاء):")
            return


# ==============================================================================
# 11) مشغل الحجوزات الخلفي (Scheduler)
# ==============================================================================
def scheduler_worker():
    logger.info("Scheduler worker started.")
    while True:
        try:
            now_str = now_cairo().strftime("%Y-%m-%d %H:%M:%S")
            with DB_LOCK:
                conn = get_conn()
                jobs = conn.execute(
                    "SELECT * FROM scheduled_refunds WHERE status = 'PENDING' AND run_at <= ? ORDER BY id ASC",
                    (now_str,),
                ).fetchall()
                conn.close()

            for job in jobs:
                job_id = job["id"]
                uid = job["user_id"]
                phone = job["phone"]
                desc = job["package_desc"] or "باقة فودافون"
                amt = float(job["amount"] or 0.0)

                valid, token, auth_phone = engine.ensure_valid_token(uid)
                if not valid:
                    err_txt = f"فشل تجديد الجلسة: {auth_phone}"
                    with DB_LOCK:
                        conn = get_conn()
                        conn.execute("UPDATE scheduled_refunds SET status = 'FAILED', result_msg = ? WHERE id = ?", (err_txt, job_id))
                        conn.commit()
                        conn.close()
                    add_log(uid, phone, "SCHEDULE_RUN", desc, amt, "FAILED", err_txt)
                    try:
                        bot.send_message(uid, f"❌ <b>فشل تنفيذ الحجز #{job_id}</b>\n📱 الرقم: <code>{phone}</code>\nالسبب: {err_txt}")
                    except Exception:
                        pass
                    continue

                usage_list = engine.fetch_usage_history(auth_phone, token, days=35)
                summary = engine.fetch_consumption_summary(auth_phone, token)
                st = engine.evaluate_status(auth_phone, usage_list, summary)
                if not st["eligible_now"]:
                    wait_msg = f"غير متاح بعد (الموعد المتاح: {format_12h_ar(st['next_dt'])})"
                    with DB_LOCK:
                        conn = get_conn()
                        conn.execute("UPDATE scheduled_refunds SET status = 'FAILED', result_msg = ? WHERE id = ?", (wait_msg, job_id))
                        conn.commit()
                        conn.close()
                    add_log(uid, auth_phone, "SCHEDULE_RUN", desc, amt, "COOLDOWN", wait_msg)
                    try:
                        bot.send_message(uid, f"⏳ <b>تأجيل/إخفاق الحجز #{job_id}</b>\n📱 الرقم: <code>{auth_phone}</code>\nالسبب: {wait_msg}")
                    except Exception:
                        pass
                    continue

                ok_ref, ref_msg = engine.execute_refund(auth_phone, token, job["enc_product_id"], bool(job["is_transfer"]), action_id="6")
                final_status = "DONE" if ok_ref else "FAILED"
                if ok_ref:
                    record_successful_refund(uid, auth_phone, desc, amt)

                with DB_LOCK:
                    conn = get_conn()
                    conn.execute("UPDATE scheduled_refunds SET status = ?, result_msg = ? WHERE id = ?", (final_status, ref_msg, job_id))
                    conn.commit()
                    conn.close()

                add_log(uid, auth_phone, "SCHEDULE_RUN", desc, amt, final_status, ref_msg)
                icon = "✅" if ok_ref else "❌"
                try:
                    bot.send_message(
                        uid,
                        f"{icon} <b>نتيجة الحجز المجدول #{job_id}</b>\n\n"
                        f"📱 الرقم: <code>{auth_phone}</code>\n"
                        f"📦 الباقة: <b>{desc}</b>\n"
                        f"📝 التفاصيل: {ref_msg}",
                    )
                except Exception:
                    pass

        except Exception as e:
            logger.error("Scheduler loop error: %s", e)

        time.sleep(15)


# ==============================================================================
# 12) نقطة التشغيل
# ==============================================================================
if __name__ == "__main__":
    if BOT_TOKEN == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("ضع BOT_TOKEN الصحيح أولاً قبل تشغيل البوت.")

    init_db()
    threading.Thread(target=scheduler_worker, daemon=True).start()

    logger.info("MoneyBack Ultra V2 started successfully.")
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=25)
        except Exception as e:
            logger.error("Polling error: %s", e)
            time.sleep(5)
