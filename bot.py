#!/usr/bin/env python3
import asyncio, html as _html, imaplib, io, logging, os, re, secrets, sqlite3, threading, time, urllib.parse
try:
    import requests
except ImportError:
    requests = None
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email import message_from_bytes
from email.utils import parseaddr, parsedate_to_datetime
from typing import Callable
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters
from telegram.constants import ChatAction

try:
    import qrcode
except ImportError:
    qrcode = None

# ═══════════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════════
BOT_TOKEN = os.getenv("BOT_TOKEN", "9264495999:AAFlhm_zt4Q8nAZsJBpBiTuvJSQfsP5QX98")
ADMIN_IDS = [8195904069, 7068667925]
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "rehaan2026").strip()
ADMIN_SESSION_TTL = int(os.getenv("ADMIN_SESSION_TTL", "1800"))  # 30 minutes
ADMIN_MAX_ATTEMPTS = 5
ADMIN_LOCKOUT_SECONDS = 300  # 5 minutes

DB_PATH = os.getenv("DB_PATH", "rehan_store.db")
GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "asyedaltaf135@gmail.com").strip()
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "dqcd macx igzf bjic").replace(" ", "").strip()
FAMPAY_UPI_ID = os.getenv("FAMPAY_UPI_ID", "7219609598@fam").strip()
FAMPAY_API_KEY = os.getenv("FAMPAY_API_KEY", "fam_399d454fc242f112b8df35fe59c52aca8610720f").strip()
FIREBASE_PANEL_URL = os.getenv("FIREBASE_PANEL_URL", "https://speedproofs-default-rtdb.asia-southeast1.firebasedatabase.app").rstrip("/")
IST_TZ = timezone(timedelta(hours=5, minutes=30))
STORE_NAME = os.getenv("STORE_NAME", "𝑹𝑬𝑯𝑨𝑵 𝑿 𝑺𝑻𝑶𝑹𝑬").strip()
MIN_DEPOSIT = 1
MAX_DEPOSIT = 100000
REFERRAL_BONUS = int(os.getenv("REFERRAL_BONUS", "2"))  # ₹2 per valid referral
CATEGORY = "ROOT P@NEL"
WORKER_INTERVAL = 5
MANUAL_CHECK_COOLDOWN = 5  # seconds between manual status checks per user

SUPPORT_USERNAME = "Rehaan_FF_9900"
SUPPORT_HOURS = "24/7 Available"
APK_CHANNEL_URL = os.getenv("APK_CHANNEL_URL", "https://t.me/updatechannelRM99").strip()

GLOW_DIV = "✨ ▬▬▬▬▬▬▬▬▬▬▬▬▬▬ ✨"
NEON_BOX = "🟢 ⋆｡°✩ "

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
    force=True,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.INFO)
log = logging.getLogger("bot")

STATES = {}
STOP_WORKER = threading.Event()
ADMIN_STATES = {}       # uid -> pending password state
ADMIN_SESSIONS = {}     # uid -> session expiry epoch
ADMIN_FAILS = {}        # uid -> {"count": int, "locked_until": int}
LAST_CHECK_AT = {}      # uid -> epoch of last manual IMAP check
USER_BUY_LOCKS = {}     # uid -> asyncio.Lock

# ═══════════════════════════════════════════════════════════════
# CONFIG DATACLASSES
# ═══════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class Config:
    gmail_address: str = GMAIL_ADDRESS
    gmail_app_password: str = GMAIL_APP_PASSWORD
    upi_id: str = FAMPAY_UPI_ID
    store_name: str = STORE_NAME
    imap_server: str = "imap.gmail.com"
    imap_port: int = 993
    sender_domains: tuple = ("famapp.in", "famapp.com", "fampay.in", "famapp.co")
    fampay_api_key: str = FAMPAY_API_KEY
    require_auth: bool = True
    min_amount: int = MIN_DEPOSIT
    max_amount: int = MAX_DEPOSIT
    @property
    def configured(self) -> bool:
        return bool(self.fampay_api_key or (self.gmail_address and self.gmail_app_password and self.upi_id))

@dataclass
class Hooks:
    get_db: Callable[[], sqlite3.Connection]

# ═══════════════════════════════════════════════════════════════
# UTILS
# ═══════════════════════════════════════════════════════════════
def epoch_now(): return int(time.time())
def esc(s): return _html.escape(str(s or ""))

def is_ascii_int(s: str, min_val: int = 0) -> bool:
    return bool(re.fullmatch(r"\d+", s)) and int(s) >= min_val

def get_user_lock(uid: int) -> asyncio.Lock:
    lock = USER_BUY_LOCKS.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        USER_BUY_LOCKS[uid] = lock
    return lock

def normalize_utr(raw):
    if raw is None: return None
    s = re.sub(r"[\s\-_]", "", str(raw).strip()).upper()
    s = re.sub(r"^UTR(?=\d{8,})", "", s)
    m = re.fullmatch(r"FMPIB(\d{10,14})", s)
    if m: return m.group(1)
    if re.fullmatch(r"\d{10,14}", s): return s
    return None

def parse_all_amounts_paise(text):
    cur = r"(?:₹|\brs\.?|\binr\b)"
    num = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
    return {int(Decimal(m.group(1).replace(",", "")) * 100) for m in re.finditer(cur + r"\s*" + num, text, re.I)}

def parse_amount_paise(text):
    vals = parse_all_amounts_paise(text)
    return next(iter(vals)) if len(vals) == 1 else None

def auth_ok(cfg, msg):
    if not cfg.require_auth: return True
    for h in (msg.get_all("Authentication-Results") or []):
        hs = re.sub(r"\s+", " ", str(h)).lower()
        if hs.startswith("mx.google.com") and ("dkim=pass" in hs or "spf=pass" in hs):
            return True
    return False

def sender_domain(msg):
    addr = parseaddr(str(msg.get("From", "")))[1]
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""

def domain_allowed(cfg, dom):
    return any(dom == d or dom.endswith("." + d) for d in cfg.sender_domains)

def email_text(msg):
    chunks = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart": continue
        if part.get_content_type() not in ("text/plain", "text/html"): continue
        try:
            payload = part.get_payload(decode=True)
            if payload:
                chunks.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
        except Exception:
            pass
    return "\n".join(chunks)[:200_000]

def extract_utr(text):
    m = re.search(r"FMPIB(\d{10,14})", text)
    if m: return m.group(1)
    m = re.search(r"UTR[:\s#\-]*([0-9]{10,14})", text, re.I)
    if m: return m.group(1)
    m = re.search(r"\b(\d{12})\b", text)
    if m: return m.group(1)
    return None

# ═══════════════════════════════════════════════════════════════
# DB
# ═══════════════════════════════════════════════════════════════
def _get_db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c

@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def init_db():
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, name TEXT, price INTEGER, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS keys_stock(id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER, key_text TEXT, sold INTEGER DEFAULT 0, created_at TEXT);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, product_id INTEGER, amount INTEGER, key_text TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS pending_payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            order_id TEXT NOT NULL UNIQUE,
            amount INTEGER NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            utr TEXT,
            utr_submitted_at INTEGER,
            unique_paise INTEGER,
            expected_paise INTEGER
        );
        CREATE TABLE IF NOT EXISTS payment_utrs(
            utr TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            credited_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS referrals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id INTEGER NOT NULL,
            referred_id INTEGER NOT NULL UNIQUE,
            bonus INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS force_channels(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            invite_link TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS product_plans(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            days INTEGER NOT NULL,
            price INTEGER NOT NULL,
            UNIQUE(product_id, days)
        );
        """)
        user_cols = {r[1] for r in con.execute("PRAGMA table_info(users)")}
        for col, ddl in {
            "first_name": "TEXT",
            "username": "TEXT",
            "referred_by": "INTEGER",
            "pending_referrer": "INTEGER",
            "fsub_passed": "INTEGER DEFAULT 0",
        }.items():
            if col not in user_cols:
                con.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        prod_cols = {r[1] for r in con.execute("PRAGMA table_info(products)")}
        for col, ddl in {
            "auto_key": "INTEGER NOT NULL DEFAULT 0",
            "duration_days": "INTEGER NOT NULL DEFAULT 7",
            "access_mode": "TEXT NOT NULL DEFAULT '1'",
        }.items():
            if col not in prod_cols:
                con.execute(f"ALTER TABLE products ADD COLUMN {col} {ddl}")
        for aid in ADMIN_IDS:
            con.execute("INSERT OR IGNORE INTO admins VALUES(?)", (aid,))

def _credit_referral_tx(con, referrer_id: int, referred_id: int) -> int | None:
    """Credit REFERRAL_BONUS inside an open BEGIN IMMEDIATE transaction."""
    if not referrer_id or referrer_id == referred_id:
        return None
    ref_row = con.execute("SELECT user_id FROM users WHERE user_id=?", (referrer_id,)).fetchone()
    if not ref_row:
        return None
    try:
        con.execute(
            "INSERT INTO referrals(referrer_id, referred_id, bonus, created_at) VALUES(?,?,?,?)",
            (referrer_id, referred_id, REFERRAL_BONUS, epoch_now()),
        )
        con.execute(
            "UPDATE users SET referred_by=?, pending_referrer=NULL WHERE user_id=?",
            (referrer_id, referred_id),
        )
        con.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (REFERRAL_BONUS, referrer_id))
        return referrer_id
    except sqlite3.IntegrityError:
        con.execute("UPDATE users SET pending_referrer=NULL WHERE user_id=?", (referred_id,))
        return None

def register_user_and_referral(tg_user, referrer_id: int | None = None, defer_if_fsub: bool = True):
    """Ensure user exists, sync display info, and handle referral (deferred if force-join is active).

    Returns (is_new_user, credited_referrer_id_or_None).
    """
    uid = tg_user.id
    first_name = (tg_user.first_name or "User").strip()[:64]
    username = (tg_user.username or "").strip()[:64] or None
    credited_referrer = None

    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute("SELECT user_id, referred_by FROM users WHERE user_id=?", (uid,)).fetchone()
        is_new = existing is None
        if is_new:
            con.execute(
                "INSERT INTO users(user_id, balance, first_name, username) VALUES(?, 0, ?, ?)",
                (uid, first_name, username),
            )
            if referrer_id and referrer_id != uid:
                has_fsub = con.execute("SELECT 1 FROM force_channels LIMIT 1").fetchone() is not None
                if defer_if_fsub and has_fsub:
                    ref_row = con.execute("SELECT user_id FROM users WHERE user_id=?", (referrer_id,)).fetchone()
                    if ref_row:
                        con.execute("UPDATE users SET pending_referrer=? WHERE user_id=?", (referrer_id, uid))
                else:
                    credited_referrer = _credit_referral_tx(con, referrer_id, uid)
        else:
            con.execute(
                "UPDATE users SET first_name=?, username=? WHERE user_id=?",
                (first_name, username, uid),
            )
    return is_new, credited_referrer

def award_pending_referral(uid: int) -> int | None:
    """Credit any pending referral bonus once the user has passed channel verification."""
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT pending_referrer, referred_by FROM users WHERE user_id=?", (uid,)).fetchone()
        if not row or row["referred_by"] or not row["pending_referrer"]:
            return None
        return _credit_referral_tx(con, int(row["pending_referrer"]), uid)

def is_admin(uid):
    with db() as con:
        return con.execute("SELECT 1 FROM admins WHERE user_id=?", (uid,)).fetchone() is not None

def is_admin_unlocked(uid: int) -> bool:
    exp = ADMIN_SESSIONS.get(uid)
    if not exp:
        return False
    if epoch_now() > exp:
        ADMIN_SESSIONS.pop(uid, None)
        return False
    return True

def grant_admin_session(uid: int) -> None:
    ADMIN_SESSIONS[uid] = epoch_now() + ADMIN_SESSION_TTL

def revoke_admin_session(uid: int) -> None:
    ADMIN_SESSIONS.pop(uid, None)
    ADMIN_STATES.pop(uid, None)

def get_admin_lockout_remaining(uid: int) -> int:
    info = ADMIN_FAILS.get(uid)
    if not info:
        return 0
    rem = info.get("locked_until", 0) - epoch_now()
    if rem <= 0:
        if info.get("locked_until", 0):
            ADMIN_FAILS.pop(uid, None)
        return 0
    return rem

# ═══════════════════════════════════════════════════════════════
# GMAIL
# ═══════════════════════════════════════════════════════════════
class GmailClient:
    def __init__(self, cfg):
        self.cfg = cfg

    def search_utr(self, utr):
        if not self.cfg.configured:
            return "error", [], "not_configured"
        M = None
        try:
            M = imaplib.IMAP4_SSL(self.cfg.imap_server, self.cfg.imap_port, timeout=20)
            M.login(self.cfg.gmail_address, self.cfg.gmail_app_password)
            emails = []
            for mailbox in ("INBOX", '"[Gmail]/All Mail"'):
                try:
                    M.select(mailbox, readonly=True)
                except Exception:
                    continue
                since = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%d-%b-%Y")
                typ, data = M.search(None, "SINCE", since, "TEXT", f'"{utr}"')
                if typ == "OK" and data and data[0]:
                    for num in data[0].split()[-10:]:
                        typ, fetch_data = M.fetch(num, "(BODY.PEEK[])")
                        if typ == "OK" and fetch_data and isinstance(fetch_data[0], tuple):
                            raw = fetch_data[0][1]
                            if raw:
                                emails.append(message_from_bytes(raw))
                if emails:
                    break
            return "ok", emails, ""
        except Exception as e:
            return "error", [], str(e)
        finally:
            if M:
                try: M.logout()
                except Exception: pass

    def search_recent_payments(self, since_epoch=None):
        if not self.cfg.configured:
            return "error", [], "not_configured"
        if since_epoch is None:
            since_epoch = epoch_now() - 86400
        M = None
        try:
            M = imaplib.IMAP4_SSL(self.cfg.imap_server, self.cfg.imap_port, timeout=20)
            M.login(self.cfg.gmail_address, self.cfg.gmail_app_password)
            emails = []
            seen = set()
            since = datetime.fromtimestamp(since_epoch, tz=timezone.utc).strftime("%d-%b-%Y")
            for mailbox in ("INBOX", '"[Gmail]/All Mail"'):
                try:
                    M.select(mailbox, readonly=True)
                except Exception:
                    continue
                for sd in self.cfg.sender_domains:
                    typ, data = M.search(None, "SINCE", since, "FROM", f"@{sd}")
                    if typ == "OK" and data and data[0]:
                        for num in data[0].split()[-50:]:
                            if num in seen: continue
                            typ, fd = M.fetch(num, "(BODY.PEEK[])")
                            if typ == "OK" and fd and isinstance(fd[0], tuple):
                                raw = fd[0][1]
                                if raw:
                                    seen.add(num)
                                    try:
                                        emails.append(message_from_bytes(raw))
                                    except Exception:
                                        pass
                if emails:
                    break
            return "ok", emails, ""
        except Exception as e:
            return "error", [], str(e)
        finally:
            if M:
                try: M.logout()
                except Exception: pass

# ═══════════════════════════════════════════════════════════════
# FAMGATEWAY API CLIENT (https://famgateway.in)
# ═══════════════════════════════════════════════════════════════
FAMPAY_API_BASE = os.getenv("FAMPAY_API_BASE", "https://famgateway.in").rstrip("/")

def _fg_headers(api_key: str) -> dict:
    return {
        "X-Api-Key": api_key,
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

def fg_create_order(api_key: str, amount: float, customer_name: str = "Customer") -> tuple[bool, dict | None, str]:
    """Create a dynamic UPI order via FamGateway REST API."""
    if not requests or not api_key:
        return False, None, "FamGateway API key or requests library missing."
    url = f"{FAMPAY_API_BASE}/api/create-order"
    payload = {
        "api_key": api_key,
        "amount": float(amount),
        "customer_name": (customer_name or "Customer")[:64],
    }
    try:
        r = requests.post(url, json=payload, headers=_fg_headers(api_key), timeout=15)
        try:
            body = r.json()
        except Exception:
            body = {}
        if r.status_code == 200 and body.get("status") == "success" and isinstance(body.get("data"), dict):
            return True, body["data"], ""
        msg = body.get("message") or body.get("error") or f"HTTP {r.status_code}"
        log.warning(f"FamGateway create-order failed ({r.status_code}): {r.text[:250]}")
        return False, None, str(msg)
    except Exception as e:
        log.warning(f"FamGateway create-order request failed: {e}")
        return False, None, f"Gateway connection error: {e}"

def fg_verify_order(api_key: str, order_id: str) -> tuple[str, dict]:
    """Check order status via FamGateway /api/verify-order.php."""
    if not requests or not api_key:
        return "error", {"message": "FamGateway API key missing"}
    url = f"{FAMPAY_API_BASE}/api/verify-order.php"
    try:
        r = requests.get(
            url,
            params={"order_id": order_id},
            headers=_fg_headers(api_key),
            timeout=12,
        )
        try:
            body = r.json()
        except Exception:
            body = {}
        st = str(body.get("status") or "").lower()
        if r.status_code == 200 and st in ("success", "pending", "expired"):
            return st, body
        if r.status_code == 408 or st == "expired":
            return "expired", body
        if r.status_code == 404 or st == "not_found":
            return "not_found", body
        log.warning(f"FamGateway verify-order error ({r.status_code}): {r.text[:250]}")
        return "error", body
    except Exception as e:
        log.warning(f"FamGateway verify-order request failed: {e}")
        return "error", {"message": str(e)}

class FamPayGateway:
    def __init__(self, cfg, hooks):
        self.cfg = cfg
        self.h = hooks
        self.mail = GmailClient(cfg)

    def _conn(self):
        conn = self.h.get_db()
        conn.row_factory = sqlite3.Row
        return conn

    def _one(self, sql, params=()):
        conn = self._conn()
        try:
            cur = conn.cursor(); cur.execute(sql, params); return cur.fetchone()
        finally:
            conn.close()

    def _run(self, sql, params=()):
        conn = self._conn()
        try:
            cur = conn.cursor(); cur.execute(sql, params); conn.commit(); return cur.rowcount
        finally:
            conn.close()

    def init(self):
        conn = self._conn()
        try:
            cur = conn.cursor()
            have = {r[1] for r in cur.execute("PRAGMA table_info(pending_payments)")}
            for col, ddl in {
                "utr": "TEXT",
                "utr_submitted_at": "INTEGER",
                "unique_paise": "INTEGER",
                "expected_paise": "INTEGER",
                "gateway": "TEXT",
                "checkout_url": "TEXT",
                "qr_url": "TEXT",
                "upi_id": "TEXT",
            }.items():
                if col not in have:
                    cur.execute(f"ALTER TABLE pending_payments ADD COLUMN {col} {ddl}")
            conn.commit()
        finally:
            conn.close()

    def _alloc_unique_paise(self, amount):
        now = epoch_now()
        used = set()
        conn = self._conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT expected_paise FROM pending_payments WHERE status='pending' AND amount=? AND created_at>?",
                (amount, now - 7200),
            )
            for r in cur.fetchall():
                if r[0] is not None:
                    used.add(int(r[0]))
        finally:
            conn.close()
        candidates = [p for p in range(1, 100) if (amount * 100 + p) not in used]
        if not candidates:
            return None
        return secrets.choice(candidates)

    def create_order(self, user_id, amount, customer_name: str = "Customer"):
        if not self.cfg.configured:
            return None, "not_configured", ""
        if not (self.cfg.min_amount <= amount <= self.cfg.max_amount):
            return None, "bad_amount", ""
        now = epoch_now()
        row = self._one(
            "SELECT COUNT(*) FROM pending_payments WHERE user_id=? AND status='pending' AND created_at>?",
            (user_id, now - 3600),
        )
        if row and row[0] >= 5:
            return None, "too_many_open", ""

        # Primary: FamGateway REST API (https://famgateway.in)
        if self.cfg.fampay_api_key:
            ok, data, err_msg = fg_create_order(self.cfg.fampay_api_key, amount, customer_name=customer_name)
            if not ok or not data:
                return None, f"api_error:{err_msg}", ""
            oid = str(data.get("order_id") or "").strip()
            if not oid:
                return None, "api_error:Missing order_id from FamGateway", ""
            payable_str = str(data.get("payable_amount") or data.get("amount") or amount).replace(",", "").strip()
            try:
                expected_total_paise = int(Decimal(payable_str) * 100)
            except Exception:
                expected_total_paise = int(amount) * 100
            paise = expected_total_paise % 100
            upi_id = str(data.get("upi_id") or self.cfg.upi_id).strip()
            uri = str(data.get("upi_intent") or "").strip()
            if not uri and upi_id:
                uri = "upi://pay?" + urllib.parse.urlencode({
                    "pa": upi_id,
                    "pn": self.cfg.store_name,
                    "am": f"{Decimal(expected_total_paise) / Decimal(100):.2f}",
                    "cu": "INR",
                    "tr": oid,
                    "tn": oid,
                })
            checkout_url = str(data.get("checkout_url") or "").strip()
            qr_url = str(data.get("qr_url") or "").strip()
            try:
                self._run(
                    "INSERT INTO pending_payments "
                    "(user_id, order_id, amount, status, created_at, unique_paise, expected_paise, gateway, checkout_url, qr_url, upi_id) "
                    "VALUES (?,?,?,'pending',?,?,?,'famgateway',?,?,?)",
                    (user_id, oid, int(amount), now, paise, expected_total_paise, checkout_url, qr_url, upi_id),
                )
            except Exception as e:
                log.warning(f"create_order insert error: {e}")
                return None, "db", ""
            return oid, "", uri

        # Legacy local IMAP fallback (only if no FamGateway API key is set)
        paise = self._alloc_unique_paise(amount)
        if paise is None:
            return None, "too_many_open", ""
        expected_total_paise = amount * 100 + paise
        total_rupees = Decimal(expected_total_paise) / Decimal(100)

        oid = "RX" + time.strftime("%y%m%d%H%M%S", time.gmtime()) + secrets.token_hex(2).upper()
        try:
            self._run(
                "INSERT INTO pending_payments (user_id, order_id, amount, status, created_at, unique_paise, expected_paise, gateway, upi_id) "
                "VALUES (?,?,?,'pending',?,?,?,'imap',?)",
                (user_id, oid, amount, now, paise, expected_total_paise, self.cfg.upi_id),
            )
        except Exception as e:
            log.warning(f"create_order insert error: {e}")
            return None, "db", ""

        uri = "upi://pay?" + urllib.parse.urlencode({
            "pa": self.cfg.upi_id,
            "pn": self.cfg.store_name,
            "am": f"{total_rupees:.2f}",
            "cu": "INR",
            "tn": oid,
        })
        return oid, "", uri

    def get_order(self, order_id):
        return self._one("SELECT * FROM pending_payments WHERE order_id=?", (order_id,))

    def submit_utr(self, user_id, order_id, raw_utr):
        utr = normalize_utr(raw_utr)
        if not utr:
            return False, "Invalid UTR. Please send the real 10-12 digit UTR."
        row = self.get_order(order_id)
        if not row or row["user_id"] != user_id or row["status"] not in ("pending", "expired"):
            return False, "Order inactive."
        self._run(
            "UPDATE pending_payments SET utr=?, utr_submitted_at=? WHERE order_id=?",
            (utr, epoch_now(), order_id),
        )
        return True, utr

    def _credit(self, order_row, utr):
        conn = self._conn()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT status FROM pending_payments WHERE order_id=?", (order_row["order_id"],))
            r = cur.fetchone()
            if not r or r["status"] not in ("pending", "expired"):
                conn.rollback()
                return "skip"
            final_utr = utr or f"AUTO{order_row['order_id']}{int(time.time())}"
            try:
                cur.execute(
                    "INSERT INTO payment_utrs (utr, order_id, user_id, amount, credited_at) VALUES (?,?,?,?,?)",
                    (final_utr, order_row["order_id"], order_row["user_id"], order_row["amount"], epoch_now()),
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                return "duplicate_utr"
            cur.execute(
                "UPDATE pending_payments SET status='success', utr=? WHERE order_id=?",
                (final_utr, order_row["order_id"]),
            )
            cur.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (order_row["user_id"],))
            cur.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (order_row["amount"], order_row["user_id"]),
            )
            conn.commit()
            return "credited"
        except Exception as e:
            log.warning(f"_credit error: {e}")
            conn.rollback()
            return "error"
        finally:
            conn.close()

    def verify_gateway_order(self, order_id: str) -> tuple[str, str | None, dict]:
        """Check a FamGateway order directly via /api/verify-order.php and credit if paid."""
        row = self.get_order(order_id)
        if not row:
            return "not_found", None, {}
        if row["status"] == "success":
            return "already_success", row["utr"], {}
        st, resp = fg_verify_order(self.cfg.fampay_api_key, order_id)
        if st == "success":
            utr = normalize_utr(resp.get("utr")) or str(resp.get("utr") or "").strip() or f"FG_{order_id}"
            res = self._credit(row, utr)
            if res == "credited":
                return "credited", utr, resp
            return res, utr, resp
        if st == "expired":
            self._run("UPDATE pending_payments SET status='expired' WHERE order_id=? AND status='pending'", (order_id,))
            return "expired", None, resp
        return st, None, resp

    def verify_order(self, order_id):
        """Verify payment via FamGateway API (for fg_ orders) or Gmail IMAP fallback."""
        row = self.get_order(order_id)
        if not row:
            return "skip"
        gw = (row["gateway"] if "gateway" in row.keys() else None) or ("famgateway" if str(order_id).startswith("fg_") else "imap")
        if gw == "famgateway" and self.cfg.fampay_api_key:
            st, _, _ = self.verify_gateway_order(order_id)
            if st == "credited":
                return "credited"
            if st in ("duplicate_utr", "expired"):
                return st
            if st == "pending":
                return "not_found"
            return "error"

        if not row["utr"]:
            return "skip"
        utr = row["utr"]
        status, emails, _ = self.mail.search_utr(utr)
        if status == "ok":
            exp = row["expected_paise"] if row["expected_paise"] is not None else int(row["amount"]) * 100
            for msg in emails:
                dom = sender_domain(msg)
                if not domain_allowed(self.cfg, dom) or not auth_ok(self.cfg, msg):
                    continue
                text = email_text(msg)
                if utr not in text and ("FMPIB" + utr) not in text:
                    continue
                if exp not in parse_all_amounts_paise(text):
                    continue
                return self._credit(row, utr)
        return "not_found" if status == "ok" else "error"

    def auto_scan_all_pending(self):
        now = epoch_now()
        conn = self._conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM pending_payments WHERE status='pending' "
                "AND created_at > ? AND created_at < ?",
                (now - 3 * 3600, now - 2),
            )
            orders = cur.fetchall()
        finally:
            conn.close()
        if not orders:
            return []

        credited = []
        imap_orders = []
        for o in orders:
            oid = o["order_id"]
            gw = (o["gateway"] if "gateway" in o.keys() else None) or ("famgateway" if str(oid).startswith("fg_") else "imap")
            if gw == "famgateway" and self.cfg.fampay_api_key:
                st, utr, _ = self.verify_gateway_order(oid)
                if st == "credited":
                    credited.append((o, utr))
            elif o["expected_paise"] is not None:
                imap_orders.append(o)

        if not imap_orders or not (self.cfg.gmail_address and self.cfg.gmail_app_password):
            return credited

        by_paise = {}
        for o in imap_orders:
            by_paise.setdefault(int(o["expected_paise"]), []).append(o)

        earliest = min(int(o["created_at"]) for o in imap_orders)
        status, emails, err = self.mail.search_recent_payments(since_epoch=earliest - 600)
        if status != "ok":
            log.warning(f"auto_scan mail search failed: {err}")
            return credited

        for msg in emails:
            dom = sender_domain(msg)
            if not domain_allowed(self.cfg, dom): continue
            if not auth_ok(self.cfg, msg): continue
            text = email_text(msg)

            amt_paise = parse_amount_paise(text)
            if amt_paise is None:
                m = re.search(r"(?:rs\.?|inr|₹)\s*([0-9]+\.[0-9]{2})", text, re.I)
                if m:
                    try:
                        amt_paise = int(Decimal(m.group(1)) * 100)
                    except Exception:
                        pass
            if amt_paise is None:
                continue

            try:
                msg_dt = parsedate_to_datetime(str(msg.get("Date", "")))
                if msg_dt.tzinfo is None:
                    msg_dt = msg_dt.replace(tzinfo=timezone.utc)
                msg_epoch = int(msg_dt.timestamp())
            except Exception:
                msg_epoch = now

            candidates = by_paise.get(amt_paise, [])
            for o in candidates[:]:
                if int(o["created_at"]) > msg_epoch + 60:
                    continue
                if msg_epoch - int(o["created_at"]) > 3 * 3600:
                    continue
                utr = extract_utr(text)
                res = self._credit(o, utr)
                if res == "credited":
                    credited.append((o, utr))
                    by_paise[amt_paise].remove(o)
                    break
        return credited

FAMPAY = FamPayGateway(Config(), Hooks(get_db=_get_db))

# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════
async def safe_dice(bot, chat_id, emoji="🎯"):
    try:
        await bot.send_dice(chat_id=chat_id, emoji=emoji)
    except Exception as e:
        log.warning(f"send_dice failed (ignored): {e}")

async def animate_loading(msg, text_title, frames=6):
    for i in range(1, frames + 1):
        percent = int((i / frames) * 100)
        filled = "⬢" * int((i / frames) * 10)
        empty = "⬡" * (10 - len(filled))
        bar = f"<code>[{filled}{empty}] {percent}%</code>"
        try:
            await msg.edit_text(f"{text_title}\n\n{bar}", parse_mode="HTML")
        except Exception:
            pass
        await asyncio.sleep(0.12)

def parse_cb_int(data: str, index: int):
    try:
        return int(data.split(":")[index])
    except (IndexError, ValueError):
        return None

def admin_panel_text() -> str:
    mins = max(1, ADMIN_SESSION_TTL // 60)
    return (
        f"⚙️ <b>𝑨𝑫𝑴𝑰𝑵 𝑷𝑨𝑵𝑬𝑳</b> ⚙️\n"
        f"{GLOW_DIV}\n"
        f"👑 <i>Welcome, Administrator.</i>\n"
        f"🔐 <i>Session active (auto-locks after {mins}m inactivity).</i>"
    )

def approve_pending_order(oid: str):
    """Atomically approve a pending payment order and return (status, order_row, new_bal)."""
    row = FAMPAY.get_order(oid)
    if not row:
        return "not_found", None, None
    if row["status"] == "success":
        return "already_success", row, None
    res = FAMPAY._credit(row, row["utr"] or f"MANUAL_{oid}")
    if res != "credited":
        return res, row, None
    with db() as con:
        bal_row = con.execute("SELECT balance FROM users WHERE user_id=?", (row["user_id"],)).fetchone()
        new_bal = bal_row["balance"] if bal_row else row["amount"]
    return "credited", row, new_bal

KEY_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

def generate_panel_key_name() -> str:
    p1 = "".join(secrets.choice(KEY_CHARS) for _ in range(4))
    p2 = "".join(secrets.choice(KEY_CHARS) for _ in range(4))
    return f"RM-{p1}-{p2}"

def create_firebase_panel_key(duration_days: int, access_mode: str = "1") -> tuple[bool, str | None, str, str]:
    """Create a live key directly in the Rehaan Mods Firebase RTDB panel."""
    if not requests or not FIREBASE_PANEL_URL:
        return False, None, "", "HTTP client or Firebase URL not configured."
    days = max(1, int(duration_days or 1))
    access = "∞" if str(access_mode) == "∞" else "1"
    key_name = generate_panel_key_name()
    now_ist = datetime.now(IST_TZ)
    exp_ist = now_ist + timedelta(days=days)
    rgtime = now_ist.strftime("%d-%m-%Y %H:%M")
    validity = exp_ist.strftime("%d-%m-%Y %H:%M")
    payload = {
        "username": key_name,
        "password": key_name,
        "status": "active",
        "rgtime": rgtime,
        "validity": validity,
        "access": access,
        "device": "null",
    }
    url = f"{FIREBASE_PANEL_URL}/userinfo/{urllib.parse.quote(key_name, safe='')}.json"
    try:
        r = requests.put(url, json=payload, timeout=12)
        if r.status_code in (200, 201):
            return True, key_name, validity, ""
        log.warning(f"Firebase panel PUT failed ({r.status_code}): {r.text[:200]}")
        return False, None, "", f"Panel HTTP {r.status_code}"
    except Exception as e:
        log.warning(f"Firebase panel PUT error: {e}")
        return False, None, "", str(e)

def format_days_label(days: int) -> str:
    if days >= 3650:
        return f"Lifetime ({days}d)"
    return f"{days} Day" if days == 1 else f"{days} Days"

def format_access_label(access_mode: str) -> str:
    return "Single Device (1)"

def get_product_plans(pid: int):
    with db() as con:
        return con.execute(
            "SELECT id, days, price FROM product_plans WHERE product_id=? ORDER BY days ASC",
            (pid,),
        ).fetchall()

def resolve_auto_product_price(p_row, days: int) -> int | None:
    """Return price for `days` on an auto-key product, or None if invalid."""
    if days < 1 or days > 3650:
        return None
    plans = get_product_plans(int(p_row["id"]))
    if plans:
        for pl in plans:
            if int(pl["days"]) == days:
                return int(pl["price"])
        return None
    return int(p_row["price"]) * days

def render_admin_product_details(pid: int):
    with db() as con:
        p = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        stock = con.execute("SELECT COUNT(*) FROM keys_stock WHERE product_id=? AND sold=0", (pid,)).fetchone()[0]
        sold_cnt = con.execute("SELECT COUNT(*) FROM keys_stock WHERE product_id=? AND sold=1", (pid,)).fetchone()[0]
    if not p:
        return None, None
    is_auto = bool(p["auto_key"])
    plans = get_product_plans(pid) if is_auto else []
    mode_lbl = "⚡ Auto Panel Key (1 Device)" if is_auto else "🔑 Manual Stock Keys"
    if is_auto:
        if plans:
            plan_lines = ", ".join(f"{format_days_label(pl['days'])}: ₹{pl['price']}" for pl in plans)
            extra = (
                f"💵 <b>Fallback Rate:</b> ₹{p['price']}/day\n"
                f"📅 <b>Day Plans:</b> {esc(plan_lines)}\n"
                f"📱 <b>Device Access:</b> Single Device (1)\n"
            )
        else:
            extra = (
                f"💵 <b>Per-Day Price:</b> ₹{p['price']}/day\n"
                f"📅 <b>Day Plans:</b> <i>Auto (1/3/7/15/30D + Custom)</i>\n"
                f"📱 <b>Device Access:</b> Single Device (1)\n"
            )
    else:
        extra = (
            f"💵 <b>Price:</b> ₹{p['price']}\n"
            f"📊 <b>Available Stock:</b> {stock}\n"
        )
    text = (
        f"⚙️ <b>PRODUCT DETAILS</b>\n"
        f"{GLOW_DIV}\n"
        f"📦 <b>Name:</b> {esc(p['name'])}\n"
        f"🔧 <b>Key Mode:</b> {mode_lbl}\n"
        f"{extra}"
        f"✅ <b>Sold Count:</b> {sold_cnt}\n"
        f"{GLOW_DIV}\n"
        f"<i>Select an action below:</i>"
    )
    rows = []
    if is_auto:
        rows.append([InlineKeyboardButton("📅 𝗠𝗔𝗡𝗔𝗚𝗘 𝗗𝗔𝗬 𝗣𝗟𝗔𝗡𝗦 (𝗣𝗥𝗜𝗖𝗘)", callback_data=f"ad:plans:{pid}")])
    else:
        rows.append([
            InlineKeyboardButton("➕ 𝗔𝗗𝗗 𝗞𝗘𝗬𝗦", callback_data=f"ad:bulkprod:{pid}"),
            InlineKeyboardButton("🔑 𝗩𝗜𝗘𝗪 𝗦𝗧𝗢𝗖𝗞", callback_data=f"ad:viewkeys:{pid}"),
        ])
    price_btn_lbl = "💵 𝗘𝗗𝗜𝗧 𝗣𝗘𝗥-𝗗𝗔𝗬 ₹" if is_auto else "💵 𝗘𝗗𝗜𝗧 𝗣𝗥𝗜𝗖𝗘"
    rows.append([
        InlineKeyboardButton("✏️ 𝗘𝗗𝗜𝗧 𝗡𝗔𝗠𝗘", callback_data=f"ad:editname:{pid}"),
        InlineKeyboardButton(price_btn_lbl, callback_data=f"ad:editprice:{pid}"),
    ])
    switch_lbl = "🔑 Switch to Manual Stock" if is_auto else "⚡ Switch to Auto Panel Key (1 Device)"
    rows.append([InlineKeyboardButton(switch_lbl, callback_data=f"ad:togglemode:{pid}")])
    rows.append([InlineKeyboardButton("🗑️ 𝗗𝗘𝗟𝗘𝗧𝗘 𝗣𝗥𝗢𝗗𝗨𝗖𝗧", callback_data=f"ad:delprod_confirm:{pid}")])
    rows.append([InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞", callback_data="ad:products")])
    return text, InlineKeyboardMarkup(rows)

def render_admin_plans_view(pid: int):
    with db() as con:
        p = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return None, None
    plans = get_product_plans(pid)
    buttons = []
    lines = []
    for pl in plans:
        lbl = f"{format_days_label(int(pl['days']))} — ₹{pl['price']}"
        lines.append(f"• <b>{lbl}</b>")
        buttons.append([InlineKeyboardButton(f"🗑️ Remove {lbl}", callback_data=f"ad:plan_rm:{pid}:{pl['id']}")])
    buttons.append([InlineKeyboardButton("➕ 𝗔𝗗𝗗 / 𝗨𝗣𝗗𝗔𝗧𝗘 𝗗𝗔𝗬 𝗣𝗟𝗔𝗡", callback_data=f"ad:plan_add:{pid}")])
    buttons.append([InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞", callback_data=f"ad:manage:{pid}")])
    body = "\n".join(lines) if lines else (
        f"<i>No custom plans added yet.\n"
        f"Buyers currently pay ₹{p['price']}/day (1, 3, 7, 15, 30 days or custom days).</i>"
    )
    text = (
        f"📅 <b>DAY PLANS: {esc(p['name'])}</b>\n"
        f"{GLOW_DIV}\n"
        f"{body}\n\n"
        f"<i>Add specific day plans & prices (e.g., 1 Day = ₹20, 7 Days = ₹100, 30 Days = ₹300):</i>"
    )
    return text, InlineKeyboardMarkup(buttons)

def build_buyer_days_view(p_row):
    pid = int(p_row["id"])
    plans = get_product_plans(pid)
    buttons = []
    if plans:
        for pl in plans:
            d = int(pl["days"])
            pr = int(pl["price"])
            buttons.append([InlineKeyboardButton(f"⏳ {format_days_label(d)} — ₹{pr}", callback_data=f"buy_days:{pid}:{d}")])
    else:
        rate = int(p_row["price"])
        for d in (1, 3, 7, 15, 30):
            buttons.append([InlineKeyboardButton(f"⏳ {format_days_label(d)} — ₹{rate * d}", callback_data=f"buy_days:{pid}:{d}")])
        buttons.append([InlineKeyboardButton(f"✏️ Custom Days (₹{rate}/day)", callback_data=f"buy_custom:{pid}")])
    buttons.append([InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞 𝗧𝗢 𝗠𝗔𝗥𝗞𝗘𝗧𝗣𝗟𝗔𝗖𝗘", callback_data="shop")])
    text = (
        f"🛒 <b>{esc(p_row['name'])}</b>\n"
        f"{GLOW_DIV}\n"
        f"📱 <b>Device Limit:</b> Single Device (1 Key = 1 Device)\n"
        f"⚡ <b>Delivery:</b> Instant Auto-Key\n\n"
        f"⏳ <i>Select how many days you want to buy:</i>"
    )
    return text, InlineKeyboardMarkup(buttons)

def days_picker_keyboard(prefix: str, back_cb: str):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("1 Day", callback_data=f"{prefix}:1"),
         InlineKeyboardButton("3 Days", callback_data=f"{prefix}:3"),
         InlineKeyboardButton("7 Days", callback_data=f"{prefix}:7")],
        [InlineKeyboardButton("15 Days", callback_data=f"{prefix}:15"),
         InlineKeyboardButton("30 Days", callback_data=f"{prefix}:30"),
         InlineKeyboardButton("90 Days", callback_data=f"{prefix}:90")],
        [InlineKeyboardButton("365 Days (1Y)", callback_data=f"{prefix}:365"),
         InlineKeyboardButton("Lifetime (3650d)", callback_data=f"{prefix}:3650")],
        [InlineKeyboardButton("🔙 BACK", callback_data=back_cb)],
    ])

def _display_name(name: str | None, username: str | None, uid: int) -> str:
    clean = (name or "").strip()
    if clean:
        return clean
    if username:
        return f"@{username}"
    return f"User {uid}"

def _medal(rank: int) -> str:
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}.")

def build_refer_view(uid: int, bot_username: str):
    """Return (text, reply_markup) for the Refer & Earn screen."""
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(bonus), 0) AS earned FROM referrals WHERE referrer_id=?",
            (uid,),
        ).fetchone()
        bal_row = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()
    ref_cnt = row["cnt"] if row else 0
    earned = row["earned"] if row else 0
    bal = bal_row["balance"] if bal_row else 0

    link = f"https://t.me/{bot_username}?start=ref_{uid}" if bot_username else f"ref_{uid}"
    share_msg = f"🔥 Join {STORE_NAME} for instant auto-delivery keys & earn rewards!"
    share_url = (
        f"https://t.me/share/url?url={urllib.parse.quote(link)}"
        f"&text={urllib.parse.quote(share_msg)}"
    )
    text = (
        f"🎁 <b>𝑹𝑬𝑭𝑬𝑹 & 𝑬𝑨𝑹𝑵</b> 🎁\n"
        f"{GLOW_DIV}\n"
        f"💸 <b>Reward Per Refer:</b> <u>₹{REFERRAL_BONUS}</u>\n\n"
        f"<blockquote>👥 <b>Total Referrals:</b> {ref_cnt}\n"
        f"💰 <b>Total Earned:</b> ₹{earned}\n"
        f"💠 <b>Wallet Balance:</b> ₹{bal}</blockquote>\n\n"
        f"🔗 <b>Your Invite Link (Tap to Copy):</b>\n"
        f"<code>{esc(link)}</code>\n\n"
        f"📌 <i>Share your link with friends. When a new user starts the bot using your link, "
        f"you instantly get ₹{REFERRAL_BONUS} in your wallet!</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📤 𝗦𝗛𝗔𝗥𝗘 𝗥𝗘𝗙𝗘𝗥 𝗟𝗜𝗡𝗞", url=share_url)],
        [InlineKeyboardButton("🏆 𝗟𝗘𝗔𝗗𝗘𝗥𝗕𝗢𝗔𝗥𝗗", callback_data="lb:ref")],
        [InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞 𝗧𝗢 𝗠𝗘𝗡𝗨", callback_data="home")],
    ])
    return text, kb

def build_leaderboard_view(uid: int, mode: str = "ref"):
    """Return (text, reply_markup) for Top Referrers ('ref') or Top Buyers ('buyers')."""
    if mode == "buyers":
        with db() as con:
            rows = con.execute(
                "SELECT o.user_id AS uid, u.first_name, u.username, "
                "COUNT(*) AS cnt, COALESCE(SUM(o.amount), 0) AS total "
                "FROM orders o LEFT JOIN users u ON u.user_id=o.user_id "
                "GROUP BY o.user_id ORDER BY total DESC, cnt DESC, o.user_id ASC LIMIT 10"
            ).fetchall()
            all_ranked = con.execute(
                "SELECT o.user_id AS uid, COUNT(*) AS cnt, COALESCE(SUM(o.amount), 0) AS total "
                "FROM orders o GROUP BY o.user_id ORDER BY total DESC, cnt DESC, o.user_id ASC"
            ).fetchall()
        title = "💎 <b>𝑻𝑶𝑷 𝑩𝑼𝒀𝑬𝑹𝑺 𝑳𝑬𝑨𝑫𝑬𝑹𝑩𝑶𝑨𝑹𝑫</b> 💎"
        empty_msg = "<i>No purchases yet. Be the first on the board!</i>"
        lines = []
        for idx, r in enumerate(rows, 1):
            label = esc(_display_name(r["first_name"], r["username"], r["uid"]))
            you_tag = " <b>(You)</b>" if r["uid"] == uid else ""
            lines.append(f"{_medal(idx)} <b>{label}</b>{you_tag} — ₹{r['total']} <i>({r['cnt']} orders)</i>")
        my_rank = next((i for i, r in enumerate(all_ranked, 1) if r["uid"] == uid), None)
        my_row = next((r for r in all_ranked if r["uid"] == uid), None)
        footer = (
            f"📍 <b>Your Rank:</b> #{my_rank} | ₹{my_row['total']} ({my_row['cnt']} orders)"
            if my_rank and my_row
            else "📍 <b>Your Rank:</b> Unranked <i>(Make a purchase to enter!)</i>"
        )
    else:
        with db() as con:
            rows = con.execute(
                "SELECT r.referrer_id AS uid, u.first_name, u.username, "
                "COUNT(*) AS cnt, COALESCE(SUM(r.bonus), 0) AS total "
                "FROM referrals r LEFT JOIN users u ON u.user_id=r.referrer_id "
                "GROUP BY r.referrer_id ORDER BY cnt DESC, total DESC, r.referrer_id ASC LIMIT 10"
            ).fetchall()
            all_ranked = con.execute(
                "SELECT referrer_id AS uid, COUNT(*) AS cnt, COALESCE(SUM(bonus), 0) AS total "
                "FROM referrals GROUP BY referrer_id ORDER BY cnt DESC, total DESC, referrer_id ASC"
            ).fetchall()
        title = "🏆 <b>𝑻𝑶𝑷 𝑹𝑬𝑭𝑬𝑹𝑹𝑬𝑹𝑺 𝑳𝑬𝑨𝑫𝑬𝑹𝑩𝑶𝑨𝑹𝑫</b> 🏆"
        empty_msg = f"<i>No referrals yet. Share your link & earn ₹{REFERRAL_BONUS}/refer!</i>"
        lines = []
        for idx, r in enumerate(rows, 1):
            label = esc(_display_name(r["first_name"], r["username"], r["uid"]))
            you_tag = " <b>(You)</b>" if r["uid"] == uid else ""
            lines.append(f"{_medal(idx)} <b>{label}</b>{you_tag} — {r['cnt']} refers <i>(₹{r['total']})</i>")
        my_rank = next((i for i, r in enumerate(all_ranked, 1) if r["uid"] == uid), None)
        my_row = next((r for r in all_ranked if r["uid"] == uid), None)
        footer = (
            f"📍 <b>Your Rank:</b> #{my_rank} | {my_row['cnt']} refers (₹{my_row['total']})"
            if my_rank and my_row
            else f"📍 <b>Your Rank:</b> Unranked <i>(Invite friends for ₹{REFERRAL_BONUS}/refer!)</i>"
        )

    body = "\n".join(lines) if lines else empty_msg
    text = f"{title}\n{GLOW_DIV}\n{body}\n{GLOW_DIV}\n{footer}"
    ref_btn = "✅ 🎁 Top Referrers" if mode != "buyers" else "🎁 Top Referrers"
    buy_btn = "✅ 💎 Top Buyers" if mode == "buyers" else "💎 Top Buyers"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(ref_btn, callback_data="lb:ref"),
         InlineKeyboardButton(buy_btn, callback_data="lb:buyers")],
        [InlineKeyboardButton("🎁 𝗠𝗬 𝗥𝗘𝗙𝗘𝗥 𝗟𝗜𝗡𝗞", callback_data="refer")],
        [InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞 𝗧𝗢 𝗠𝗘𝗡𝗨", callback_data="home")],
    ])
    return text, kb

def get_force_channels():
    with db() as con:
        return con.execute("SELECT id, chat_id, title, invite_link FROM force_channels ORDER BY id").fetchall()

def _parse_chat_ref(raw_chat_id: str):
    s = str(raw_chat_id).strip()
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s

def has_user_passed_fsub(uid: int) -> bool:
    with db() as con:
        r = con.execute("SELECT fsub_passed FROM users WHERE user_id=?", (uid,)).fetchone()
        return bool(r and r["fsub_passed"])

def mark_user_fsub_passed(uid: int, passed: bool = True) -> None:
    with db() as con:
        con.execute("UPDATE users SET fsub_passed=? WHERE user_id=?", (1 if passed else 0, uid))

async def get_unjoined_channels(bot, uid: int, strict_only: bool = False):
    """Return list of force_channels rows that the user still needs to join/claim."""
    channels = get_force_channels()
    if not channels:
        return []
    passed = has_user_passed_fsub(uid)
    unjoined = []
    for ch in channels:
        chat_ref = _parse_chat_ref(ch["chat_id"])
        try:
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=uid)
            status = getattr(member, "status", None)
            if status in ("left", "kicked"):
                unjoined.append(ch)
        except Exception as e:
            log.warning(f"force_join check failed for {ch['chat_id']}: {e}")
            # If bot is not admin in this channel ("Member list is inaccessible"),
            # still show the channel until the user taps Claim (unless strict_only=True during Claim).
            if not strict_only and not passed:
                unjoined.append(ch)
    return unjoined

def build_force_join_view(unjoined):
    buttons = []
    row = []
    for ch in unjoined:
        row.append(InlineKeyboardButton("Join", url=ch["invite_link"]))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("✅ Approve Joining", callback_data="fsub:verify")])
    text = (
        f"🍃 <b>Welcome To The Bot !!</b>\n\n"
        f"🛡️ <b>Join The Channels Below</b>\n\n"
        f"✅ <b>After Joining Tap Approve Joining</b>"
    )
    return text, InlineKeyboardMarkup(buttons)

async def notify_referrer_bonus(bot, referrer_id: int, new_uid: int, new_name: str):
    try:
        with db() as con:
            ref_bal = con.execute("SELECT balance FROM users WHERE user_id=?", (referrer_id,)).fetchone()["balance"]
            ref_cnt = con.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (referrer_id,)).fetchone()[0]
        await bot.send_message(
            chat_id=referrer_id,
            text=(
                f"🎉 <b>𝑵𝑬𝑾 𝑹𝑬𝑭𝑬𝑹𝑹𝑨𝑳 𝑩𝑶𝑵𝑼𝑺!</b> 🎉\n"
                f"{GLOW_DIV}\n"
                f"👤 <b>New User:</b> {esc(new_name)} (<code>{new_uid}</code>)\n"
                f"💰 <b>Reward Credited:</b> +₹{REFERRAL_BONUS}\n"
                f"👥 <b>Total Referrals:</b> {ref_cnt}\n"
                f"💠 <b>New Wallet Balance:</b> ₹{ref_bal}"
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        log.warning(f"notify referrer {referrer_id} failed: {e}")

def build_welcome_message(uid: int, first_name: str, joined_via_ref: bool = False) -> str:
    name = esc(first_name or "User")
    ref_line = "🎁 <i>Joined via referral link!</i>\n\n" if joined_via_ref else ""
    return (
        f"🌟 <b>𝑾𝑬𝑳𝑪𝑶𝑴𝑬 𝑻𝑶 𝑻𝑯𝑬 𝑯𝑼𝑩</b> 🌟\n"
        f"{GLOW_DIV}\n"
        f"👑 <b>{esc(STORE_NAME)}</b>\n"
        f"{GLOW_DIV}\n\n"
        f"<blockquote>🛡️ <b>100% Secure & Verified</b>\n"
        f"⚡ <b>Instant Auto-Delivery</b>\n"
        f"💎 <b>High Quality Products</b></blockquote>\n\n"
        f"👤 <b>Customer:</b> <u>{name}</u>\n"
        f"🆔 <b>User ID:</b> <code>{uid}</code>\n"
        f"📂 <b>Category:</b> <i>{esc(CATEGORY)}</i>\n"
        f"🎁 <b>Refer & Earn:</b> ₹{REFERRAL_BONUS} per invite\n\n"
        f"{ref_line}"
        f"{NEON_BOX}<i>Select an option below:</i>"
    )

# ═══════════════════════════════════════════════════════════════
# KEYBOARDS
# ═══════════════════════════════════════════════════════════════
def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔥 𝗕𝗥𝗢𝗪𝗦𝗘 𝗠𝗔𝗥𝗞𝗘𝗧𝗣𝗟𝗔𝗖𝗘", callback_data="shop")],
        [InlineKeyboardButton("💠 𝗪𝗔𝗟𝗟𝗘𝗧", callback_data="balance"), InlineKeyboardButton("⚡ 𝗔𝗗𝗗 𝗙𝗨𝗡𝗗𝗦", callback_data="deposit")],
        [InlineKeyboardButton("🧾 𝗠𝗬 𝗢𝗥𝗗𝗘𝗥𝗦", callback_data="orders"), InlineKeyboardButton(f"🎁 𝗥𝗘𝗙𝗘𝗥 (₹{REFERRAL_BONUS})", callback_data="refer")],
        [InlineKeyboardButton("🏆 𝗟𝗘𝗔𝗗𝗘𝗥𝗕𝗢𝗔𝗥𝗗", callback_data="leaderboard")],
        [InlineKeyboardButton("💎 𝗕𝗨𝗬𝗘𝗥 𝗟𝗘𝗔𝗗𝗘𝗥𝗕𝗢𝗔𝗥𝗗", callback_data="buyer_leaderboard")],
        [InlineKeyboardButton("🆘 𝗛𝗘𝗟𝗣 & 𝗦𝗨𝗣𝗣𝗢𝗥𝗧", callback_data="support")]
    ])

def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 𝗟𝗜𝗩𝗘 𝗔𝗡𝗔𝗟𝗬𝗧𝗜𝗖𝗦", callback_data="ad:stats"),
         InlineKeyboardButton("🛠️ 𝗔𝗣𝗣𝗥𝗢𝗩𝗘 𝗣𝗔𝗬", callback_data="ad:manualpay")],
        [InlineKeyboardButton("➕ 𝗔𝗗𝗗 𝗣𝗥𝗢𝗗𝗨𝗖𝗧", callback_data="ad:addproduct"),
         InlineKeyboardButton("📦 𝗠𝗔𝗡𝗔𝗚𝗘 𝗣𝗥𝗢𝗗𝗨𝗖𝗧𝗦", callback_data="ad:products")],
        [InlineKeyboardButton("📥 𝗕𝗨𝗟𝗞 𝗞𝗘𝗬 𝗨𝗣𝗟𝗢𝗔𝗗", callback_data="ad:bulk"),
         InlineKeyboardButton("📜 𝗦𝗔𝗟𝗘𝗦 𝗛𝗜𝗦𝗧𝗢𝗥𝗬", callback_data="ad:sales")],
        [InlineKeyboardButton("📢 𝗕𝗥𝗢𝗔𝗗𝗖𝗔𝗦𝗧", callback_data="ad:broadcast"),
         InlineKeyboardButton("👥 𝗨𝗦𝗘𝗥 𝗠𝗔𝗡𝗔𝗚𝗘𝗥", callback_data="ad:users")],
        [InlineKeyboardButton("🔗 𝗙𝗢𝗥𝗖𝗘 𝗝𝗢𝗜𝗡", callback_data="ad:fsub"),
         InlineKeyboardButton("👑 𝗔𝗗𝗠𝗜𝗡𝗜𝗦𝗧𝗥𝗔𝗧𝗢𝗥𝗦", callback_data="ad:admins")],
        [InlineKeyboardButton("🔒 𝗟𝗢𝗖𝗞 𝗔𝗗𝗠𝗜𝗡", callback_data="ad:lock"),
         InlineKeyboardButton("🔙 𝗠𝗔𝗜𝗡 𝗠𝗘𝗡𝗨", callback_data="home")]
    ])

def support_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 𝗖𝗢𝗡𝗧𝗔𝗖𝗧 𝗦𝗨𝗣𝗣𝗢𝗥𝗧", url=f"https://t.me/{SUPPORT_USERNAME}")],
        [InlineKeyboardButton("📖 𝗛𝗢𝗪 𝗧𝗢 𝗕𝗨𝗬", callback_data="help:buy")],
        [InlineKeyboardButton("💰 𝗛𝗢𝗪 𝗧𝗢 𝗗𝗘𝗣𝗢𝗦𝗜𝗧", callback_data="help:deposit")],
        [InlineKeyboardButton("🔑 𝗠𝗜𝗦𝗦𝗜𝗡𝗚 𝗞𝗘𝗬", callback_data="help:missing_key")],
        [InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞 𝗧𝗢 𝗠𝗘𝗡𝗨", callback_data="home")]
    ])

# ═══════════════════════════════════════════════════════════════
# HANDLERS
# ═══════════════════════════════════════════════════════════════
def parse_referrer_id(args) -> int | None:
    if not args:
        return None
    arg = str(args[0]).strip()
    m = re.fullmatch(r"(?:ref_)?(\d+)", arg, re.I)
    return int(m.group(1)) if m else None

async def get_bot_username(bot) -> str:
    uname = getattr(bot, "username", None)
    if uname:
        return uname
    try:
        me = await bot.get_me()
        return getattr(me, "username", "") or ""
    except Exception:
        return ""

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    STATES.pop(uid, None)
    ADMIN_STATES.pop(uid, None)

    ref_id = parse_referrer_id(getattr(context, "args", None))
    _, credited_referrer = register_user_and_referral(update.effective_user, referrer_id=ref_id)
    raw_name = update.effective_user.first_name or "User"

    unjoined = await get_unjoined_channels(context.bot, uid)
    if unjoined:
        fj_text, fj_kb = build_force_join_view(unjoined)
        return await update.message.reply_text(fj_text, reply_markup=fj_kb, parse_mode="HTML")

    if not credited_referrer:
        credited_referrer = award_pending_referral(uid)
    if credited_referrer:
        await notify_referrer_bonus(context.bot, credited_referrer, uid, raw_name)

    await update.effective_chat.send_action(ChatAction.TYPING)
    await asyncio.sleep(0.3)
    await safe_dice(context.bot, update.effective_chat.id, "🎲")

    text = build_welcome_message(uid, raw_name, joined_via_ref=bool(credited_referrer))
    await update.message.reply_text(text, reply_markup=main_keyboard(), parse_mode="HTML")

async def refer_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    STATES.pop(uid, None)
    register_user_and_referral(update.effective_user)
    unjoined = await get_unjoined_channels(context.bot, uid)
    if unjoined:
        fj_text, fj_kb = build_force_join_view(unjoined)
        return await update.message.reply_text(fj_text, reply_markup=fj_kb, parse_mode="HTML")
    bot_username = await get_bot_username(context.bot)
    text, kb = build_refer_view(uid, bot_username)
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    STATES.pop(uid, None)
    register_user_and_referral(update.effective_user)
    unjoined = await get_unjoined_channels(context.bot, uid)
    if unjoined:
        fj_text, fj_kb = build_force_join_view(unjoined)
        return await update.message.reply_text(fj_text, reply_markup=fj_kb, parse_mode="HTML")
    text, kb = build_leaderboard_view(uid, mode="ref")
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    STATES.pop(update.effective_user.id, None)
    text = (
        f"🆘 <b>𝑯𝑬𝑳𝑷 & 𝑺𝑼𝑷𝑷𝑶𝑹𝑻</b> 🆘\n"
        f"{GLOW_DIV}\n"
        f"<blockquote>🤝 <b>Need assistance?</b>\n"
        f"Choose a topic below to learn how everything works.\n"
        f"Or contact our support team directly.</blockquote>\n\n"
        f"🕐 <b>Support Hours:</b> {SUPPORT_HOURS}\n"
        f"👤 <b>Support:</b> @{SUPPORT_USERNAME}\n\n"
        f"📌 <i>Press 🔙 BACK TO MENU anytime to return.</i>"
    )
    await update.message.reply_text(text, reply_markup=support_keyboard(), parse_mode="HTML")

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    STATES.pop(uid, None)

    if is_admin_unlocked(uid):
        grant_admin_session(uid)
        await update.effective_chat.send_action(ChatAction.TYPING)
        await asyncio.sleep(0.25)
        return await update.message.reply_text(admin_panel_text(), reply_markup=admin_keyboard(), parse_mode="HTML")

    rem = get_admin_lockout_remaining(uid)
    if rem > 0:
        return await update.message.reply_text(
            f"⏳ <b>Too many incorrect password attempts.</b>\nTry again in <code>{rem}s</code>.",
            parse_mode="HTML",
        )

    ADMIN_STATES[uid] = {"step": "admin_password_wait"}
    return await update.message.reply_text(
        f"🔒 <b>ADMIN AUTHENTICATION</b>\n"
        f"{GLOW_DIV}\n"
        f"🔑 <i>Enter the admin password to unlock the panel:</i>\n\n"
        f"<i>(Your message will be auto-deleted for security. Type /cancel to abort.)</i>",
        parse_mode="HTML",
    )

async def lock_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    revoke_admin_session(uid)
    STATES.pop(uid, None)
    await update.message.reply_text("🔒 <b>Admin panel locked.</b> Send /admin to unlock.", parse_mode="HTML")

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    STATES.pop(update.effective_user.id, None)
    ADMIN_STATES.pop(update.effective_user.id, None)
    await update.message.reply_text("❌ Action cancelled.", reply_markup=main_keyboard())

async def show_products(chat_id, context):
    with db() as con:
        rows = con.execute("""
            SELECT p.id, p.name, p.price, p.auto_key, COUNT(k.id) AS stock,
                   (SELECT MIN(pp.price) FROM product_plans pp WHERE pp.product_id=p.id) AS min_plan_price
            FROM products p LEFT JOIN keys_stock k ON k.product_id=p.id AND k.sold=0
            WHERE p.active=1 GROUP BY p.id ORDER BY p.id DESC
        """).fetchall()
    if not rows:
        return await context.bot.send_message(
            chat_id,
            "📭 <b>No products available right now.</b>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞 𝗧𝗢 𝗠𝗘𝗡𝗨", callback_data="home")]]),
            parse_mode="HTML",
        )
    buttons = []
    for p in rows:
        if p["auto_key"]:
            if p["min_plan_price"] is not None:
                price_lbl = f"From ₹{p['min_plan_price']}"
            else:
                price_lbl = f"₹{p['price']}/day"
            buttons.append([InlineKeyboardButton(
                f"🟢 {p['name']} | {price_lbl}",
                callback_data=f"prod:{p['id']}",
            )])
        else:
            icon = "🟢" if p["stock"] > 0 else "🔴"
            stock_label = f"{p['stock']} in stock" if p["stock"] > 0 else "Out of stock"
            buttons.append([InlineKeyboardButton(
                f"{icon} {p['name']} | ₹{p['price']} ({stock_label})",
                callback_data=f"buy:{p['id']}",
            )])
    buttons.append([InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞 𝗧𝗢 𝗠𝗘𝗡𝗨", callback_data="home")])
    text = (
        f"🛍️ <b>𝑴𝑨𝑹𝑲𝑬𝑻𝑷𝑳𝑨𝑪𝑬</b> 🛍️\n"
        f"{GLOW_DIV}\n"
        f"📦 <i>Select a product below to choose days & purchase:</i>"
    )
    await context.bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def execute_purchase(context, reply_target, uid: int, pid: int, chosen_days: int | None = None):
    """Shared purchase executor for both Auto Panel Key (1-device, variable days) and Manual Stock products."""
    async with get_user_lock(uid):
        msg = await reply_target.reply_text("🔄 <i>Processing your order...</i>", parse_mode="HTML")
        await animate_loading(msg, "🛒 <b>Checking availability...</b>", frames=3)

        with db() as con:
            p_row = con.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
            u_row = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()

        if not p_row:
            try: await msg.delete()
            except Exception: pass
            return await reply_target.reply_text("❌ Product not found.")

        p_dict = dict(p_row)
        bal_now = u_row["balance"] if u_row else 0
        is_auto = bool(p_dict.get("auto_key"))

        if is_auto:
            days = int(chosen_days or p_dict.get("duration_days") or 1)
            charge_amount = resolve_auto_product_price(p_row, days)
            if charge_amount is None:
                try: await msg.delete()
                except Exception: pass
                return await reply_target.reply_text("❌ Invalid days plan selected.")
        else:
            days = 0
            charge_amount = int(p_dict["price"])

        if bal_now < charge_amount:
            try: await msg.delete()
            except Exception: pass
            return await reply_target.reply_text(
                f"❌ <b>INSUFFICIENT BALANCE</b>\n\n💰 <b>Price:</b> ₹{charge_amount}\n💵 <b>Your Balance:</b> ₹{bal_now}",
                parse_mode="HTML",
            )

        result = None
        validity_str = ""
        if is_auto:
            # Always 1-device key on Rehaan Mods Firebase Panel
            ok, gen_key, validity_str, gen_err = await asyncio.to_thread(
                create_firebase_panel_key, days, "1"
            )
            if not ok or not gen_key:
                try: await msg.delete()
                except Exception: pass
                log.warning(f"Panel key generation failed for uid={uid} pid={pid}: {gen_err}")
                return await reply_target.reply_text(
                    f"❌ <b>Key Server Error:</b> {esc(gen_err)}\n<i>No balance was deducted. Please try again.</i>",
                    parse_mode="HTML",
                )
            with db() as con:
                con.execute("BEGIN IMMEDIATE")
                p_chk = con.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
                u_chk = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()
                if not p_chk:
                    result = ("err", "❌ Product not found.")
                else:
                    recheck_price = resolve_auto_product_price(p_chk, days)
                    if recheck_price is None:
                        result = ("err", "❌ Invalid days plan selected.")
                    elif not u_chk or u_chk["balance"] < recheck_price:
                        b = u_chk["balance"] if u_chk else 0
                        result = ("err", f"❌ <b>INSUFFICIENT BALANCE</b>\n\n💰 <b>Price:</b> ₹{recheck_price}\n💵 <b>Your Balance:</b> ₹{b}")
                    else:
                        con.execute("UPDATE users SET balance=balance-? WHERE user_id=?", (recheck_price, uid))
                        con.execute(
                            "INSERT INTO orders(user_id,product_id,amount,key_text,created_at) VALUES(?,?,?,?,?)",
                            (uid, pid, recheck_price, gen_key, datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M")),
                        )
                        order_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
                        result = ("ok", dict(p_chk), gen_key, order_id, recheck_price)
        else:
            with db() as con:
                con.execute("BEGIN IMMEDIATE")
                p = con.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
                user = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()
                key_row = con.execute(
                    "SELECT id,key_text FROM keys_stock WHERE product_id=? AND sold=0 ORDER BY id LIMIT 1",
                    (pid,),
                ).fetchone()
                if not p:
                    result = ("err", "❌ Product not found.")
                elif not key_row:
                    result = ("err", "❌ <b>OUT OF STOCK</b>")
                elif not user or user["balance"] < p["price"]:
                    bal = user["balance"] if user else 0
                    result = ("err", f"❌ <b>INSUFFICIENT BALANCE</b>\n\n💰 <b>Price:</b> ₹{p['price']}\n💵 <b>Your Balance:</b> ₹{bal}")
                else:
                    con.execute("UPDATE users SET balance=balance-? WHERE user_id=?", (p["price"], uid))
                    con.execute("UPDATE keys_stock SET sold=1 WHERE id=? AND sold=0", (key_row["id"],))
                    con.execute(
                        "INSERT INTO orders(user_id,product_id,amount,key_text,created_at) VALUES(?,?,?,?,?)",
                        (uid, pid, p["price"], key_row["key_text"], datetime.now(IST_TZ).strftime("%Y-%m-%d %H:%M")),
                    )
                    order_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
                    result = ("ok", dict(p), key_row["key_text"], order_id, p["price"])

        try:
            await msg.delete()
        except Exception:
            pass
        if result[0] == "err":
            return await reply_target.reply_text(result[1], parse_mode="HTML")
        _, p, key_text, order_id, paid_amt = result
        extra_meta = ""
        if p.get("auto_key"):
            days_lbl = format_days_label(days)
            extra_meta = (
                f"⏳ <b>Validity:</b> {esc(days_lbl)} (Exp: <code>{esc(validity_str)}</code>)\n"
                f"📱 <b>Access:</b> Single Device (1)\n"
            )
        success_text = (
            f"🟢 <b>𝑶𝑹𝑫𝑬𝑹 𝑪𝑶𝑴𝑷𝑳𝑬𝑻𝑬𝑫</b> 🟢\n"
            f"{GLOW_DIV}\n"
            f"📦 <b>Product:</b> {esc(p['name'])}\n"
            f"💵 <b>Price:</b> ₹{paid_amt}\n"
            f"🆔 <b>Order ID:</b> #{order_id}\n"
            f"{extra_meta}\n"
            f"<blockquote>🔑 <b>YOUR LICENSE KEY:</b>\n"
            f"<code>{esc(key_text)}</code></blockquote>\n\n"
            f"📲 <b>APK Download Channel:</b> {esc(APK_CHANNEL_URL)}\n"
            f"⚠️ <i>Save this key securely!</i>"
        )
        apk_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📲 𝗗𝗢𝗪𝗡𝗟𝗢𝗔𝗗 𝗔𝗣𝗞", url=APK_CHANNEL_URL)],
            [InlineKeyboardButton("🔙 𝗠𝗔𝗜𝗡 𝗠𝗘𝗡𝗨", callback_data="home")],
        ])
        try:
            await context.bot.send_message(chat_id=uid, text=success_text, reply_markup=apk_kb, parse_mode="HTML")
        except Exception as e:
            log.error(f"HTML key message failed: {e}")
            await context.bot.send_message(
                chat_id=uid,
                text=(
                    f"ORDER COMPLETED\nProduct: {p['name']}\nPrice: Rs {paid_amt}\nOrder ID: #{order_id}\n\n"
                    f"YOUR KEY:\n{key_text}\n\nAPK Download: {APK_CHANNEL_URL}"
                ),
                reply_markup=apk_kb,
            )
        await safe_dice(context.bot, uid, "🎯")

async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not q.from_user or not q.message or not q.data:
        return
    uid, data = q.from_user.id, q.data
    register_user_and_referral(q.from_user)

    if data == "fsub:verify":
        unjoined = await get_unjoined_channels(context.bot, uid, strict_only=True)
        if unjoined:
            mark_user_fsub_passed(uid, False)
            fj_text, fj_kb = build_force_join_view(unjoined)
            try:
                return await q.message.edit_text(
                    f"❌ <b>Please join all channels first!</b>\n\n{fj_text}",
                    reply_markup=fj_kb,
                    parse_mode="HTML",
                )
            except Exception:
                return await q.message.reply_text(
                    f"❌ <b>Please join all channels first!</b>\n\n{fj_text}",
                    reply_markup=fj_kb,
                    parse_mode="HTML",
                )
        mark_user_fsub_passed(uid, True)
        credited_referrer = award_pending_referral(uid)
        raw_name = q.from_user.first_name or "User"
        if credited_referrer:
            await notify_referrer_bonus(context.bot, credited_referrer, uid, raw_name)
        try:
            await q.message.delete()
        except Exception:
            pass
        await safe_dice(context.bot, q.message.chat_id, "🎲")
        welcome_text = build_welcome_message(uid, raw_name, joined_via_ref=bool(credited_referrer))
        return await context.bot.send_message(
            chat_id=q.message.chat_id,
            text=welcome_text,
            reply_markup=main_keyboard(),
            parse_mode="HTML",
        )

    if not data.startswith("ad:") and not data.startswith("help:") and data != "support":
        unjoined = await get_unjoined_channels(context.bot, uid)
        if unjoined:
            STATES.pop(uid, None)
            fj_text, fj_kb = build_force_join_view(unjoined)
            return await q.message.reply_text(fj_text, reply_markup=fj_kb, parse_mode="HTML")

    if data == "home":
        STATES.pop(uid, None)
        return await q.message.reply_text("🏠 <b>Main Menu:</b>", reply_markup=main_keyboard(), parse_mode="HTML")
    if data == "shop":
        STATES.pop(uid, None)
        return await show_products(q.message.chat_id, context)

    if data == "refer":
        STATES.pop(uid, None)
        bot_username = await get_bot_username(context.bot)
        text, kb = build_refer_view(uid, bot_username)
        return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

    if data in ("leaderboard", "buyer_leaderboard", "lb:ref", "lb:buyers"):
        STATES.pop(uid, None)
        mode = "buyers" if data in ("buyer_leaderboard", "lb:buyers") else "ref"
        text, kb = build_leaderboard_view(uid, mode=mode)
        if data in ("lb:ref", "lb:buyers"):
            try:
                return await q.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass
        return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

    if data == "support":
        STATES.pop(uid, None)
        text = (
            f"🆘 <b>𝑯𝑬𝑳𝑷 & 𝑺𝑼𝑷𝑷𝑶𝑹𝑻</b> 🆘\n"
            f"{GLOW_DIV}\n"
            f"<blockquote>🤝 <b>Need assistance?</b>\n"
            f"Choose a topic below to learn how everything works.\n"
            f"Or contact our support team directly.</blockquote>\n\n"
            f"🕐 <b>Support Hours:</b> {SUPPORT_HOURS}\n"
            f"👤 <b>Support:</b> @{SUPPORT_USERNAME}\n\n"
            f"📌 <i>Press 🔙 BACK TO MENU anytime to return.</i>"
        )
        return await q.message.reply_text(text, reply_markup=support_keyboard(), parse_mode="HTML")

    if data == "help:buy":
        text = (
            f"📖 <b>𝑯𝑶𝑾 𝑻𝑶 𝑩𝑼𝒀</b>\n"
            f"{GLOW_DIV}\n"
            f"<blockquote>1️⃣ Tap <b>🔥 Browse Marketplace</b>.\n"
            f"2️⃣ Select a product with 🟢 stock.\n"
            f"3️⃣ Confirm purchase (balance is deducted automatically).\n"
            f"4️⃣ Your license key is delivered instantly in chat.</blockquote>\n\n"
            f"💡 <i>Make sure you have sufficient wallet balance first.</i>"
        )
        return await q.message.reply_text(text, reply_markup=support_keyboard(), parse_mode="HTML")

    if data == "help:deposit":
        text = (
            f"💰 <b>𝑯𝑶𝑾 𝑻𝑶 𝑫𝑬𝑷𝑶𝑺𝑰𝑻</b>\n"
            f"{GLOW_DIV}\n"
            f"<blockquote>1️⃣ Tap <b>⚡ Add Funds</b>.\n"
            f"2️⃣ Enter the amount and press Pay.\n"
            f"3️⃣ Scan QR and pay <b>exactly</b> the shown amount (with paise).\n"
            f"4️⃣ Wait ~15 seconds — payment is detected <b>automatically</b>.</blockquote>\n\n"
            f"⚡ <i>No UTR needed! Just pay the exact amount shown.</i>"
        )
        return await q.message.reply_text(text, reply_markup=support_keyboard(), parse_mode="HTML")

    if data == "help:missing_key":
        text = (
            f"🔑 <b>𝑴𝑰𝑺𝑺𝑰𝑵𝑮 𝑲𝑬𝒀</b>\n"
            f"{GLOW_DIV}\n"
            f"<blockquote>If your purchase was successful but no key arrived:\n\n"
            f"• First check <b>🧾 My Orders</b>.\n"
            f"• Every purchased key is saved there.\n"
            f"• If still missing, message @{SUPPORT_USERNAME} with your Order ID.</blockquote>\n\n"
            f"🛡️ <i>All genuine issues are resolved within 24 hours.</i>"
        )
        return await q.message.reply_text(text, reply_markup=support_keyboard(), parse_mode="HTML")

    if data == "balance":
        STATES.pop(uid, None)
        await q.message.chat.send_action(ChatAction.TYPING)
        with db() as con:
            row = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()
        text = (
            f"💠 <b>𝑴𝒀 𝑾𝑨𝑳𝑳𝑬𝑻</b> 💠\n"
            f"{GLOW_DIV}\n"
            f"<blockquote>💰 <b>Available Balance:</b> <u>₹{row['balance']}</u></blockquote>\n\n"
            f"💡 <i>Add funds to make instant purchases.</i>"
        )
        return await q.message.reply_text(text, parse_mode="HTML")

    if data == "deposit":
        STATES[uid] = {"step": "deposit_amount"}
        text = (
            f"⚡ <b>𝑺𝑬𝑪𝑼𝑹𝑬 𝑫𝑬𝑷𝑶𝑺𝑰𝑻</b> ⚡\n"
            f"{GLOW_DIV}\n"
            f"⚠️ <i>Please enter the amount you want to add:</i>\n\n"
            f"📌 <b>Min:</b> ₹{MIN_DEPOSIT} | <b>Max:</b> ₹{MAX_DEPOSIT}\n"
            f"<i>(Type /cancel to abort)</i>"
        )
        return await q.message.reply_text(text, parse_mode="HTML")

    if data == "orders":
        STATES.pop(uid, None)
        await q.message.chat.send_action(ChatAction.TYPING)
        with db() as con:
            rows = con.execute(
                "SELECT o.id, o.amount, o.key_text, o.created_at, COALESCE(p.name, 'Product') AS product_name "
                "FROM orders o LEFT JOIN products p ON p.id=o.product_id "
                "WHERE o.user_id=? ORDER BY o.id DESC LIMIT 10",
                (uid,),
            ).fetchall()
        if not rows:
            return await q.message.reply_text("📭 <b>You have no purchase history.</b>", parse_mode="HTML")
        text = f"🧾 <b>𝑴𝒀 𝑶𝑹𝑫𝑬𝑹𝑺</b> 🧾\n{GLOW_DIV}\n"
        for r in rows:
            entry = (
                f"🆔 <b>Order:</b> #{r['id']} | 📦 <b>{esc(r['product_name'])}</b>\n"
                f"💵 <b>Amount:</b> ₹{r['amount']}\n"
                f"🔑 <b>Key:</b> <code>{esc(r['key_text'])}</code>\n"
                f"📅 <b>Date:</b> {esc(r['created_at'])}\n{GLOW_DIV}\n"
            )
            if len(text) + len(entry) > 3900:
                break
            text += entry
        return await q.message.reply_text(text, parse_mode="HTML")

    if data.startswith("prod:"):
        pid = parse_cb_int(data, 1)
        if pid is None:
            return await q.message.reply_text("❌ Invalid product.")
        with db() as con:
            p_row = con.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p_row:
            return await q.message.reply_text("❌ Product not found.")
        if not p_row["auto_key"]:
            return await execute_purchase(context, q.message, uid, pid)
        text, kb = build_buyer_days_view(p_row)
        return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

    if data.startswith("buy_days:"):
        pid = parse_cb_int(data, 1)
        days = parse_cb_int(data, 2)
        if pid is None or days is None:
            return await q.message.reply_text("❌ Invalid selection.")
        return await execute_purchase(context, q.message, uid, pid, chosen_days=days)

    if data.startswith("buy_custom:"):
        pid = parse_cb_int(data, 1)
        if pid is None:
            return await q.message.reply_text("❌ Invalid product.")
        with db() as con:
            p_row = con.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p_row or not p_row["auto_key"]:
            return await q.message.reply_text("❌ Product not found.")
        STATES[uid] = {"step": "buy_custom_days", "pid": pid}
        return await q.message.reply_text(
            f"⏳ <b>ENTER NUMBER OF DAYS</b>\n\n"
            f"📦 <b>Product:</b> {esc(p_row['name'])}\n"
            f"💵 <b>Rate:</b> ₹{p_row['price']} / day\n\n"
            f"<i>Send how many days you want to buy (e.g. 1, 5, 14, 30) or /cancel to abort:</i>",
            parse_mode="HTML",
        )

    if data.startswith("buy:"):
        pid = parse_cb_int(data, 1)
        if pid is None:
            return await q.message.reply_text("❌ Invalid product.")
        with db() as con:
            p_row = con.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if p_row and p_row["auto_key"]:
            text, kb = build_buyer_days_view(p_row)
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")
        return await execute_purchase(context, q.message, uid, pid)

    if data.startswith("pay:"):
        oid = data.split(":", 1)[1]
        with db() as con:
            row = con.execute(
                "SELECT * FROM pending_payments WHERE order_id=? AND user_id=?", (oid, uid)
            ).fetchone()
        if not row or row["status"] != "pending" or row["utr"]:
            return await q.message.reply_text("⚠️ This order is no longer accepting a UTR.")
        STATES[uid] = {"step": "payment_utr", "order_id": oid}
        return await q.message.reply_text(
            f"🧾 <b>ORDER: {esc(oid)}</b>\n{GLOW_DIV}\n💬 <i>Please send the real 10-12 digit UTR.</i>",
            parse_mode="HTML",
        )

    if data.startswith("chk:"):
        oid = data.split(":", 1)[1]
        with db() as con:
            row = con.execute(
                "SELECT status, amount, utr, expected_paise, gateway FROM pending_payments WHERE order_id=? AND user_id=?",
                (oid, uid),
            ).fetchone()
        if not row:
            return await q.message.reply_text("❌ Order not found.")
        if row["status"] == "success":
            with db() as con:
                bal = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()["balance"]
            return await q.message.reply_text(
                f"🟢 <b>Payment Detected!</b>\n\n💰 Amount: ₹{row['amount']}\n"
                f"🔢 UTR: <code>{esc(row['utr'] or '—')}</code>\n💵 New Balance: ₹{bal}",
                parse_mode="HTML",
            )
        if row["status"] == "expired":
            return await q.message.reply_text(
                "⏰ <b>This payment session expired.</b>\nTap <b>⚡ ADD FUNDS</b> to generate a new QR.",
                parse_mode="HTML",
            )
        now = epoch_now()
        last_chk = LAST_CHECK_AT.get(uid, 0)
        if now - last_chk < MANUAL_CHECK_COOLDOWN:
            wait_s = MANUAL_CHECK_COOLDOWN - (now - last_chk)
            return await q.message.reply_text(
                f"⏳ <i>Please wait {wait_s}s before checking again. Auto-scan runs every {WORKER_INTERVAL}s.</i>",
                parse_mode="HTML",
            )
        LAST_CHECK_AT[uid] = now
        try:
            gw = row["gateway"] or ("famgateway" if oid.startswith("fg_") else "imap")
            if gw == "famgateway" and FAMPAY.cfg.fampay_api_key:
                st, utr, _ = await asyncio.to_thread(FAMPAY.verify_gateway_order, oid)
                if st in ("credited", "already_success"):
                    STATES.pop(uid, None)
                    with db() as con:
                        bal = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()["balance"]
                    return await q.message.reply_text(
                        f"🟢 <b>Payment Detected & Credited!</b>\n\n💰 Amount: ₹{row['amount']}\n"
                        f"🔢 UTR: <code>{esc(utr or '—')}</code>\n💵 New Balance: ₹{bal}",
                        parse_mode="HTML",
                    )
                if st == "expired":
                    STATES.pop(uid, None)
                    return await q.message.reply_text(
                        "⏰ <b>Payment session expired (5 min timeout).</b>\nTap <b>⚡ ADD FUNDS</b> to generate a fresh QR.",
                        parse_mode="HTML",
                    )
            else:
                credited = await asyncio.to_thread(FAMPAY.auto_scan_all_pending)
                for order_row, utr in credited:
                    if order_row["user_id"] == uid and order_row["order_id"] == oid:
                        STATES.pop(uid, None)
                        with db() as con:
                            bal = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()["balance"]
                        return await q.message.reply_text(
                            f"🟢 <b>Payment Detected & Credited!</b>\n\n💰 Amount: ₹{order_row['amount']}\n"
                            f"🔢 UTR: <code>{esc(utr or '—')}</code>\n💵 New Balance: ₹{bal}",
                            parse_mode="HTML",
                        )
        except Exception as e:
            log.warning(f"manual check error: {e}")
        return await q.message.reply_text(
            "⏳ <b>Still waiting for payment...</b>\n\n"
            "If you already paid, wait 5–15 seconds and tap <b>CHECK STATUS</b> again.",
            parse_mode="HTML",
        )

    # ═══════════════════════════════════════════════════════════════
    # ADMIN CALLBACKS
    # ═══════════════════════════════════════════════════════════════
    if data.startswith("ad:"):
        if not is_admin_unlocked(uid):
            STATES.pop(uid, None)
            return await q.message.reply_text(
                "🔒 <b>Admin session locked or expired.</b>\nSend /admin and enter the password to unlock.",
                parse_mode="HTML",
            )

        if data == "ad:lock":
            revoke_admin_session(uid)
            STATES.pop(uid, None)
            return await q.message.reply_text(
                "🔒 <b>Admin panel locked.</b> Send /admin to unlock again.",
                reply_markup=main_keyboard(),
                parse_mode="HTML",
            )

        grant_admin_session(uid)

        if data == "ad:back":
            STATES.pop(uid, None)
            return await q.message.reply_text(admin_panel_text(), reply_markup=admin_keyboard(), parse_mode="HTML")

        if data == "ad:stats":
            with db() as con:
                users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                products = con.execute("SELECT COUNT(*) FROM products WHERE active=1").fetchone()[0]
                stock = con.execute("SELECT COUNT(*) FROM keys_stock WHERE sold=0").fetchone()[0]
                total_orders = con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
                revenue = con.execute("SELECT COALESCE(SUM(amount),0) FROM orders").fetchone()[0]
                deposits = con.execute("SELECT COALESCE(SUM(amount),0) FROM pending_payments WHERE status='success'").fetchone()[0]
                pending = con.execute("SELECT COUNT(*) FROM pending_payments WHERE status='pending'").fetchone()[0]
                total_refs = con.execute("SELECT COUNT(*) FROM referrals").fetchone()[0]
                ref_paid = con.execute("SELECT COALESCE(SUM(bonus),0) FROM referrals").fetchone()[0]
            text = (
                f"📊 <b>𝑺𝑻𝑶𝑹𝑬 𝑨𝑵𝑨𝑳𝒀𝑻𝑰𝑪𝑺</b> 📊\n"
                f"{GLOW_DIV}\n"
                f"👥 <b>Total Users:</b> {users}\n"
                f"📦 <b>Active Products:</b> {products}\n"
                f"🔑 <b>Available Stock:</b> {stock}\n"
                f"🧾 <b>Total Orders:</b> {total_orders}\n"
                f"⏳ <b>Pending Payments:</b> {pending}\n"
                f"🎁 <b>Total Referrals:</b> {total_refs} (₹{ref_paid})\n\n"
                f"<blockquote>💰 <b>Sales Revenue:</b> ₹{revenue}\n"
                f"💳 <b>Total Deposits:</b> ₹{deposits}</blockquote>"
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🛠️ MANUAL PAYMENT APPROVE", callback_data="ad:manualpay")],
                [InlineKeyboardButton("🔙 BACK", callback_data="ad:back")]
            ])
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

        if data == "ad:addproduct":
            STATES[uid] = {"step": "product_name"}
            return await q.message.reply_text(
                "📝 <b>ADD NEW PRODUCT</b>\n\n<i>Send the new product name (or /cancel to abort):</i>",
                parse_mode="HTML",
            )

        if data.startswith("ad:newprod_mode:"):
            mode = data.split(":")[2]
            st = STATES.get(uid)
            if not st or "name" not in st or "price" not in st:
                return await q.message.reply_text("⚠️ Session expired. Tap ➕ ADD PRODUCT again.", reply_markup=admin_keyboard())
            is_auto = 1 if mode == "auto" else 0
            with db() as con:
                con.execute(
                    "INSERT INTO products(category, name, price, auto_key, duration_days, access_mode) VALUES(?,?,?,?,7,'1')",
                    (CATEGORY, st["name"], st["price"], is_auto),
                )
                new_pid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            STATES.pop(uid, None)
            if not is_auto:
                return await q.message.reply_text(
                    f"✅ <b>Manual Product Added!</b>\n📦 {esc(st['name'])} | ₹{st['price']}",
                    reply_markup=admin_keyboard(),
                    parse_mode="HTML",
                )
            plans_text, plans_kb = render_admin_plans_view(new_pid)
            return await q.message.reply_text(
                f"✅ <b>Auto-Key Product Added!</b> (1 Device, ₹{st['price']}/day default)\n\n{plans_text}",
                reply_markup=plans_kb,
                parse_mode="HTML",
            )

        if data == "ad:products":
            with db() as con:
                rows = con.execute(
                    "SELECT p.id, p.name, p.price, p.auto_key, COUNT(k.id) stock, "
                    "(SELECT COUNT(*) FROM product_plans pp WHERE pp.product_id=p.id) plan_cnt "
                    "FROM products p LEFT JOIN keys_stock k ON k.product_id=p.id AND k.sold=0 "
                    "WHERE p.active=1 GROUP BY p.id ORDER BY p.id DESC"
                ).fetchall()
            if not rows:
                return await q.message.reply_text("📭 No active products.", reply_markup=admin_keyboard())
            buttons = []
            for p in rows:
                if p["auto_key"]:
                    tag = f"⚡ {p['plan_cnt']} plans" if p["plan_cnt"] else f"⚡ ₹{p['price']}/day"
                else:
                    tag = f"₹{p['price']} • Stock: {p['stock']}"
                buttons.append([InlineKeyboardButton(
                    f"📦 {p['name']} ({tag})",
                    callback_data=f"ad:manage:{p['id']}",
                )])
            buttons.append([InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞", callback_data="ad:back")])
            return await q.message.reply_text("📦 <b>MANAGE PRODUCTS</b>\n\n<i>Select a product to view, edit, or delete:</i>",
                                              reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

        if data.startswith("ad:manage:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            text, kb = render_admin_product_details(pid)
            if not text:
                return await q.message.reply_text("❌ Product not found.")
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

        if data.startswith("ad:plans:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            STATES.pop(uid, None)
            text, kb = render_admin_plans_view(pid)
            if not text:
                return await q.message.reply_text("❌ Product not found.")
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

        if data.startswith("ad:plan_add:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            STATES[uid] = {"step": "plan_days", "pid": pid}
            return await q.message.reply_text(
                "📅 <b>ADD / UPDATE DAY PLAN</b>\n\n"
                "Select days below <b>OR type custom number of days</b> (e.g. <code>5</code>, <code>14</code>):\n"
                "<i>(Type /cancel to abort)</i>",
                reply_markup=days_picker_keyboard(f"ad:plan_pickdays:{pid}", f"ad:plans:{pid}"),
                parse_mode="HTML",
            )

        if data.startswith("ad:plan_pickdays:"):
            parts = data.split(":")
            pid = parse_cb_int(data, 2)
            days = parse_cb_int(data, 3) if len(parts) > 3 else None
            if pid is None or days is None or days < 1:
                return await q.message.reply_text("❌ Invalid duration.")
            STATES[uid] = {"step": "plan_price", "pid": pid, "days": days}
            return await q.message.reply_text(
                f"💵 <b>Enter the price in INR (₹) for {format_days_label(days)}:</b>\n"
                f"<i>(Type /cancel to abort)</i>",
                parse_mode="HTML",
            )

        if data.startswith("ad:plan_rm:"):
            parts = data.split(":")
            pid = parse_cb_int(data, 2)
            plan_id = parse_cb_int(data, 3) if len(parts) > 3 else None
            if pid is None or plan_id is None:
                return await q.message.reply_text("❌ Invalid plan.")
            with db() as con:
                con.execute("DELETE FROM product_plans WHERE id=? AND product_id=?", (plan_id, pid))
            text, kb = render_admin_plans_view(pid)
            return await q.message.reply_text(f"✅ <b>Plan removed!</b>\n\n{text}", reply_markup=kb, parse_mode="HTML")

        if data.startswith("ad:togglemode:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            with db() as con:
                p = con.execute("SELECT auto_key FROM products WHERE id=?", (pid,)).fetchone()
                if not p:
                    return await q.message.reply_text("❌ Product not found.")
                new_mode = 0 if p["auto_key"] else 1
                con.execute("UPDATE products SET auto_key=?, access_mode='1' WHERE id=?", (new_mode, pid))
            text, kb = render_admin_product_details(pid)
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

        if data.startswith("ad:viewkeys:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            with db() as con:
                p = con.execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()
                keys = con.execute(
                    "SELECT id, key_text FROM keys_stock WHERE product_id=? AND sold=0 ORDER BY id LIMIT 30",
                    (pid,),
                ).fetchall()
                total_stock = con.execute("SELECT COUNT(*) FROM keys_stock WHERE product_id=? AND sold=0", (pid,)).fetchone()[0]
            if not p:
                return await q.message.reply_text("❌ Product not found.")
            if not keys:
                body = "<i>No unsold keys in stock.</i>"
            else:
                lines = [f"{i}. <code>{esc(k['key_text'])}</code>" for i, k in enumerate(keys, 1)]
                body = "\n".join(lines)
                if total_stock > 30:
                    body += f"\n\n<i>...and {total_stock - 30} more keys.</i>"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞", callback_data=f"ad:manage:{pid}")]])
            return await q.message.reply_text(
                f"🔑 <b>UNSOLD STOCK: {esc(p['name'])}</b> ({total_stock})\n{GLOW_DIV}\n{body}"[:4000],
                reply_markup=kb, parse_mode="HTML",
            )

        if data.startswith("ad:editname:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            STATES[uid] = {"step": "edit_product_name", "pid": pid}
            return await q.message.reply_text("📝 <b>Send the new product name:</b>\n<i>(Type /cancel to abort)</i>", parse_mode="HTML")

        if data.startswith("ad:editprice:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            STATES[uid] = {"step": "edit_product_price", "pid": pid}
            return await q.message.reply_text("💵 <b>Send the new price in INR:</b>\n<i>(Type /cancel to abort)</i>", parse_mode="HTML")

        if data.startswith("ad:delprod_confirm:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("⚠️ YES, DELETE PERMANENTLY", callback_data=f"ad:delprod_exec:{pid}")],
                [InlineKeyboardButton("❌ CANCEL", callback_data=f"ad:manage:{pid}")]
            ])
            return await q.message.reply_text(
                "⚠️ <b>ARE YOU SURE?</b>\nThis will permanently delete the product and all its unsold keys.",
                reply_markup=kb, parse_mode="HTML",
            )

        if data.startswith("ad:delprod_exec:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            with db() as con:
                con.execute("DELETE FROM keys_stock WHERE product_id=? AND sold=0", (pid,))
                con.execute("DELETE FROM product_plans WHERE product_id=?", (pid,))
                con.execute("DELETE FROM products WHERE id=?", (pid,))
            return await q.message.reply_text("✅ <b>Product permanently deleted.</b>",
                                              reply_markup=admin_keyboard(), parse_mode="HTML")

        if data == "ad:bulk":
            with db() as con:
                rows = con.execute("SELECT id,name FROM products WHERE active=1 ORDER BY id DESC").fetchall()
            if not rows:
                return await q.message.reply_text("⚠️ Add a product first.", reply_markup=admin_keyboard())
            buttons = [[InlineKeyboardButton(r["name"], callback_data=f"ad:bulkprod:{r['id']}")] for r in rows]
            buttons.append([InlineKeyboardButton("🔙 𝗕𝗔𝗖𝗞", callback_data="ad:back")])
            return await q.message.reply_text(
                "📥 <b>BULK KEY UPLOAD</b>\n<i>Choose a product:</i>",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
            )

        if data.startswith("ad:bulkprod:"):
            pid = parse_cb_int(data, 2)
            if pid is None:
                return await q.message.reply_text("❌ Invalid product.")
            STATES[uid] = {"step": "bulk_keys", "product_id": pid}
            return await q.message.reply_text("🔑 <b>Send keys now</b> (One per line)\n<i>(Type /cancel to abort)</i>", parse_mode="HTML")

        if data == "ad:admins":
            with db() as con:
                rows = con.execute("SELECT user_id FROM admins ORDER BY user_id").fetchall()
            buttons = [[InlineKeyboardButton(f"🗑️ Remove {r['user_id']}", callback_data=f"ad:rmadmin:{r['user_id']}")]
                       for r in rows if r["user_id"] != uid and r["user_id"] not in ADMIN_IDS]
            buttons.append([InlineKeyboardButton("➕ Add Admin", callback_data="ad:addadmin")])
            buttons.append([InlineKeyboardButton("🔙 BACK", callback_data="ad:back")])
            lines = []
            for r in rows:
                tag = " (Primary)" if r["user_id"] in ADMIN_IDS else ""
                lines.append(f"• <code>{r['user_id']}</code>{tag}")
            return await q.message.reply_text(
                "👑 <b>ADMINISTRATORS</b>\n" + "\n".join(lines),
                reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML",
            )

        if data == "ad:addadmin":
            STATES[uid] = {"step": "add_admin"}
            return await q.message.reply_text("👤 <b>Send the new admin's Telegram ID:</b>\n<i>(Type /cancel to abort)</i>", parse_mode="HTML")

        if data.startswith("ad:rmadmin:"):
            target = parse_cb_int(data, 2)
            if target is None:
                return await q.message.reply_text("❌ Invalid user ID.")
            if target in ADMIN_IDS:
                return await q.message.reply_text("⚠️ Primary admins cannot be removed.")
            with db() as con:
                con.execute("DELETE FROM admins WHERE user_id=?", (target,))
            revoke_admin_session(target)
            return await q.message.reply_text(f"✅ Admin <code>{target}</code> removed.", reply_markup=admin_keyboard(), parse_mode="HTML")

        if data == "ad:broadcast":
            STATES[uid] = {"step": "broadcast_msg"}
            return await q.message.reply_text(
                "📢 <b>BROADCAST SYSTEM</b>\n\nSend the message (text/photo) you want to send to <b>ALL USERS</b>.\n\n<i>(Type /cancel to abort)</i>",
                parse_mode="HTML",
            )

        if data == "ad:sales":
            with db() as con:
                rows = con.execute(
                    "SELECT o.id, o.user_id, o.amount, o.created_at, COALESCE(p.name, 'Product') AS product_name "
                    "FROM orders o LEFT JOIN products p ON p.id=o.product_id ORDER BY o.id DESC LIMIT 10"
                ).fetchall()
            if not rows:
                return await q.message.reply_text("📭 No sales yet.", reply_markup=admin_keyboard())
            text = f"📜 <b>RECENT SALES (Last 10)</b>\n{GLOW_DIV}\n"
            for r in rows:
                text += (
                    f"🆔 Order: #{r['id']} | 📦 {esc(r['product_name'])}\n"
                    f"👤 User: <code>{r['user_id']}</code> | 💵 ₹{r['amount']}\n"
                    f"📅 {esc(r['created_at'])}\n{GLOW_DIV}\n"
                )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 BACK", callback_data="ad:back")]])
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

        if data == "ad:users":
            STATES[uid] = {"step": "find_user"}
            return await q.message.reply_text(
                "👥 <b>USER MANAGER</b>\n\nSend the <b>Telegram ID</b> of the user you want to manage:\n<i>(Type /cancel to abort)</i>",
                parse_mode="HTML",
            )

        if data.startswith("ad:user_manage:"):
            target_uid = parse_cb_int(data, 2)
            if target_uid is None:
                return await q.message.reply_text("❌ Invalid user ID.")
            with db() as con:
                u = con.execute("SELECT * FROM users WHERE user_id=?", (target_uid,)).fetchone()
                spent = con.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE user_id=?", (target_uid,)).fetchone()[0]
                orders_cnt = con.execute("SELECT COUNT(*) FROM orders WHERE user_id=?", (target_uid,)).fetchone()[0]
                ref_row = con.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(bonus),0) AS earned FROM referrals WHERE referrer_id=?",
                    (target_uid,),
                ).fetchone()
            if not u:
                return await q.message.reply_text("❌ User not found.")
            text = (
                f"👤 <b>USER DETAILS</b>\n"
                f"{GLOW_DIV}\n"
                f"🆔 <b>ID:</b> <code>{u['user_id']}</code>\n"
                f"💰 <b>Balance:</b> ₹{u['balance']}\n"
                f"🧾 <b>Orders:</b> {orders_cnt}\n"
                f"🛍️ <b>Total Spent:</b> ₹{spent}\n"
                f"🎁 <b>Referrals:</b> {ref_row['cnt']} (₹{ref_row['earned']})\n"
                f"{GLOW_DIV}\n"
                f"<i>Select an action:</i>"
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ ADD BALANCE", callback_data=f"ad:addbal:{target_uid}"),
                 InlineKeyboardButton("➖ DEDUCT BALANCE", callback_data=f"ad:dedbal:{target_uid}")],
                [InlineKeyboardButton("🔙 BACK", callback_data="ad:users")]
            ])
            return await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")

        if data.startswith("ad:addbal:") or data.startswith("ad:dedbal:"):
            action = "add" if "addbal" in data else "deduct"
            target_uid = parse_cb_int(data, 2)
            if target_uid is None:
                return await q.message.reply_text("❌ Invalid user ID.")
            STATES[uid] = {"step": f"{action}_balance", "target": target_uid}
            return await q.message.reply_text(
                f"💵 <b>Enter the amount to {action.upper()}:</b>\n<i>(Type /cancel to abort)</i>",
                parse_mode="HTML",
            )

        if data == "ad:fsub":
            channels = get_force_channels()
            buttons = []
            lines = []
            for ch in channels:
                lines.append(f"• <b>{esc(ch['title'])}</b> (<code>{esc(ch['chat_id'])}</code>)\n  {esc(ch['invite_link'])}")
                buttons.append([InlineKeyboardButton(f"🗑️ Remove {ch['title']}", callback_data=f"ad:fsub_rm:{ch['id']}")])
            buttons.append([InlineKeyboardButton("➕ 𝗔𝗗𝗗 𝗖𝗛𝗔𝗡𝗡𝗘𝗟", callback_data="ad:fsub_add")])
            buttons.append([InlineKeyboardButton("🔙 BACK", callback_data="ad:back")])
            body = "\n".join(lines) if lines else "<i>No force-join channels added yet.</i>"
            return await q.message.reply_text(
                f"🔗 <b>FORCE JOIN CHANNELS</b>\n{GLOW_DIV}\n{body}\n\n"
                f"<i>Users must join all channels above before using the bot.</i>",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
            )

        if data == "ad:fsub_add":
            STATES[uid] = {"step": "fsub_add_channel"}
            return await q.message.reply_text(
                "🔗 <b>ADD FORCE JOIN CHANNEL</b>\n"
                f"{GLOW_DIV}\n"
                "Send your channel in one of these formats:\n\n"
                "1️⃣ <b>Public Channel:</b>\n"
                "<code>@yourchannel</code> or <code>https://t.me/yourchannel</code>\n\n"
                "2️⃣ <b>Private Channel (with invite link):</b>\n"
                "<code>-1001234567890 | https://t.me/+InviteCode</code>\n\n"
                "⚠️ <i>Make sure this bot is added as an Admin in that channel so it can check memberships.</i>\n"
                "<i>(Type /cancel to abort)</i>",
                parse_mode="HTML",
            )

        if data.startswith("ad:fsub_rm:"):
            cid = parse_cb_int(data, 2)
            if cid is None:
                return await q.message.reply_text("❌ Invalid channel.")
            with db() as con:
                con.execute("DELETE FROM force_channels WHERE id=?", (cid,))
            return await q.message.reply_text(
                "✅ <b>Channel removed from Force Join.</b>",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔗 MANAGE CHANNELS", callback_data="ad:fsub")],
                    [InlineKeyboardButton("🔙 ADMIN PANEL", callback_data="ad:back")],
                ]),
                parse_mode="HTML",
            )

        if data == "ad:manualpay":
            STATES[uid] = {"step": "manual_approve_order"}
            with db() as con:
                pend = con.execute(
                    "SELECT order_id, user_id, amount, expected_paise FROM pending_payments "
                    "WHERE status='pending' ORDER BY id DESC LIMIT 8"
                ).fetchall()
            buttons = []
            for p in pend:
                paise_str = f"{p['expected_paise']/100:.2f}" if p["expected_paise"] else str(p["amount"])
                buttons.append([InlineKeyboardButton(
                    f"✅ {p['order_id']} | ₹{paise_str} (UID: {p['user_id']})",
                    callback_data=f"ad:approve:{p['order_id']}",
                )])
            buttons.append([InlineKeyboardButton("🔙 BACK", callback_data="ad:back")])
            return await q.message.reply_text(
                "🛠️ <b>MANUAL PAYMENT APPROVAL</b>\n\n"
                "Tap a pending order below OR send the <b>Order ID</b> (e.g., RX230101123456ABCD):\n"
                "<i>(Type /cancel to abort)</i>",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
            )

        if data.startswith("ad:approve:"):
            oid = data.split(":", 2)[2].upper()
            STATES.pop(uid, None)
            status, row, new_bal = approve_pending_order(oid)
            if status == "not_found":
                return await q.message.reply_text("❌ Order ID not found.", reply_markup=admin_keyboard())
            if status == "already_success" or status == "skip":
                return await q.message.reply_text("⚠️ Already processed or inactive.", reply_markup=admin_keyboard())
            if status != "credited":
                return await q.message.reply_text(f"❌ Could not approve ({esc(status)}).", reply_markup=admin_keyboard(), parse_mode="HTML")
            await q.message.reply_text(
                f"✅ <b>Order {esc(oid)} approved!</b>\n👤 User: <code>{row['user_id']}</code>\n"
                f"💰 Amount: ₹{row['amount']}\n💵 New Balance: ₹{new_bal}",
                reply_markup=admin_keyboard(), parse_mode="HTML",
            )
            try:
                await context.bot.send_message(
                    chat_id=row["user_id"],
                    text=f"🟢 <b>Payment Manually Verified!</b>\n\n💰 Amount: ₹{row['amount']}\n🆔 Order: <code>{esc(oid)}</code>\n💵 New Balance: ₹{new_bal}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return

ADMIN_INPUT_STEPS = {
    "product_name", "product_price", "plan_days", "plan_price",
    "bulk_keys", "add_admin", "edit_product_name", "edit_product_price",
    "broadcast_msg", "find_user", "add_balance", "deduct_balance",
    "manual_approve_order", "fsub_add_channel",
}

DEPOSIT_ERROR_MESSAGES = {
    "not_configured": "Payment gateway is not configured right now.",
    "bad_amount": f"Amount must be between ₹{MIN_DEPOSIT} and ₹{MAX_DEPOSIT}.",
    "too_many_open": "You have too many pending deposits. Please finish or wait for an existing one.",
    "db": "Temporary database error. Please try again.",
}

async def message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    text_input = (update.message.text or "").strip()

    # Admin password authentication flow
    admin_state = ADMIN_STATES.get(uid)
    if admin_state and admin_state.get("step") == "admin_password_wait":
        # Auto-delete the user's password message so it is not left in chat history
        try:
            await update.message.delete()
        except Exception:
            pass

        rem = get_admin_lockout_remaining(uid)
        if rem > 0:
            ADMIN_STATES.pop(uid, None)
            return await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"⏳ <b>Too many incorrect attempts.</b>\nTry again in <code>{rem}s</code>.",
                parse_mode="HTML",
            )

        if text_input and secrets.compare_digest(text_input, ADMIN_PASSWORD):
            ADMIN_STATES.pop(uid, None)
            ADMIN_FAILS.pop(uid, None)
            grant_admin_session(uid)
            await update.effective_chat.send_action(ChatAction.TYPING)
            await asyncio.sleep(0.25)
            return await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=admin_panel_text(),
                reply_markup=admin_keyboard(),
                parse_mode="HTML",
            )

        fail_info = ADMIN_FAILS.get(uid, {"count": 0, "locked_until": 0})
        fail_info["count"] += 1
        if fail_info["count"] >= ADMIN_MAX_ATTEMPTS:
            fail_info["locked_until"] = epoch_now() + ADMIN_LOCKOUT_SECONDS
            fail_info["count"] = 0
            ADMIN_FAILS[uid] = fail_info
            ADMIN_STATES.pop(uid, None)
            return await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"⛔ <b>Incorrect password.</b> Locked for {ADMIN_LOCKOUT_SECONDS // 60} minutes.",
                parse_mode="HTML",
            )
        ADMIN_FAILS[uid] = fail_info
        left = ADMIN_MAX_ATTEMPTS - fail_info["count"]
        return await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"⛔ <b>Incorrect password.</b> {left} attempt(s) remaining.\n<i>Try again or send /cancel to abort.</i>",
            parse_mode="HTML",
        )

    state = STATES.get(uid)
    if not state:
        return
    step = state.get("step")

    if step in ADMIN_INPUT_STEPS and not is_admin_unlocked(uid):
        STATES.pop(uid, None)
        return await update.message.reply_text(
            "🔒 <b>Admin session expired or locked.</b>\nSend /admin and enter the password to continue.",
            parse_mode="HTML",
        )

    if step == "deposit_amount":
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Enter a valid whole number amount (e.g., 100).")
        amount = int(text_input)
        cust_name = update.effective_user.first_name or "Customer"
        oid, err, uri = await asyncio.to_thread(FAMPAY.create_order, uid, amount, cust_name)
        if not oid:
            STATES.pop(uid, None)
            if err.startswith("api_error:"):
                friendly_err = err.split(":", 1)[1]
            else:
                friendly_err = DEPOSIT_ERROR_MESSAGES.get(err, err)
            return await update.message.reply_text(f"❌ <b>Error:</b> {esc(friendly_err)}", parse_mode="HTML")

        with db() as con:
            row = con.execute(
                "SELECT expected_paise, upi_id, checkout_url, gateway FROM pending_payments WHERE order_id=?",
                (oid,),
            ).fetchone()
        pay_paise = int(row["expected_paise"])
        pay_str = f"{pay_paise // 100}.{pay_paise % 100:02d}"
        upi_shown = row["upi_id"] or FAMPAY_UPI_ID
        checkout_url = row["checkout_url"] or ""
        is_fg = (row["gateway"] == "famgateway")

        msg = await update.message.reply_text("🔄 <i>Generating secure QR...</i>", parse_mode="HTML")
        await animate_loading(msg, "⚙️ <b>Connecting to Payment Gateway...</b>", frames=3)

        qr_buf = io.BytesIO()
        if qrcode and uri:
            img = qrcode.make(uri); img.save(qr_buf, format="PNG")
            qr_buf.seek(0); qr_buf.name = "qr.png"

        STATES[uid] = {"step": "waiting_auto_pay", "order_id": oid}
        try:
            await msg.delete()
        except Exception:
            pass

        extra_note = (
            f"⏰ <i>Valid for 5 minutes. Auto-detects in ~5 sec!</i>"
            if is_fg
            else f"⚠️ <b>IMPORTANT:</b> Pay <b>₹{pay_str}</b> (not ₹{amount}).\nThe extra paise are your unique ID."
        )
        caption = (
            f"🧾 <b>𝑷𝑨𝒀𝑴𝑬𝑵𝑻 𝑰𝑵𝑽𝑶𝑰𝑪𝑬</b> 🧾\n"
            f"{GLOW_DIV}\n"
            f"💰 <b>Amount (ENTER EXACTLY):</b> <u>₹{pay_str}</u>\n"
            f"🆔 <b>Order ID:</b> <code>{esc(oid)}</code>\n\n"
            f"<blockquote>🏦 <b>UPI ID:</b> <code>{esc(upi_shown)}</code></blockquote>\n\n"
            f"🟡 <b>Status:</b> Waiting for payment...\n"
            f"{GLOW_DIV}\n"
            f"{extra_note}\n\n"
            f"1️⃣ Scan QR or tap Pay via UPI\n"
            f"2️⃣ Pay exact amount ₹{pay_str}\n"
            f"3️⃣ Wallet auto-credits or tap <b>CHECK STATUS</b>\n\n"
            f"🔒 <i>No UTR needed! Auto-Verified.</i>"
        )
        kb_rows = []
        if checkout_url:
            kb_rows.append([InlineKeyboardButton("💳 𝗣𝗔𝗬 𝗩𝗜𝗔 𝗨𝗣𝗜 / 𝗪𝗘𝗕", url=checkout_url)])
        kb_rows.append([InlineKeyboardButton("🔄 𝗖𝗛𝗘𝗖𝗞 𝗦𝗧𝗔𝗧𝗨𝗦", callback_data=f"chk:{oid}")])
        if not is_fg:
            kb_rows.append([InlineKeyboardButton("✍️ 𝗜 𝗣𝗔𝗜𝗗 — 𝗠𝗔𝗡𝗨𝗔𝗟 𝗨𝗧𝗥", callback_data=f"pay:{oid}")])
        kb = InlineKeyboardMarkup(kb_rows)

        if qr_buf.getvalue():
            await update.message.reply_photo(qr_buf, caption=caption, parse_mode="HTML", reply_markup=kb)
        else:
            await update.message.reply_text(caption, parse_mode="HTML", reply_markup=kb)
        return

    if step == "waiting_auto_pay":
        return await update.message.reply_text(
            "⏳ Please wait — auto-detection is running. You'll be notified automatically.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 𝗖𝗛𝗘𝗖𝗞 𝗦𝗧𝗔𝗧𝗨𝗦", callback_data=f"chk:{state['order_id']}")],
            ]),
        )

    if step == "payment_utr":
        oid = state["order_id"]
        utr_used = text_input
        ok, detail = FAMPAY.submit_utr(uid, oid, text_input)
        if not ok:
            return await update.message.reply_text(f"❌ <b>Error:</b> {esc(detail)}", parse_mode="HTML")
        STATES.pop(uid, None)
        msg = await update.message.reply_text("⏳ <i>Verifying UTR...</i>", parse_mode="HTML")
        await animate_loading(msg, "🔍 <b>Scanning Bank Servers...</b>", frames=5)
        result = await asyncio.to_thread(FAMPAY.verify_order, oid)

        if result == "credited":
            with db() as con:
                amt = con.execute("SELECT amount FROM pending_payments WHERE order_id=?", (oid,)).fetchone()["amount"]
                bal = con.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()["balance"]
            try:
                await msg.delete()
            except Exception:
                pass
            await context.bot.send_message(
                chat_id=uid,
                text=(
                    f"🟢 <b>𝑷𝑨𝒀𝑴𝑬𝑵𝑻 𝑽𝑬𝑹𝑰𝑭𝑰𝑬𝑫</b> 🟢\n"
                    f"{GLOW_DIV}\n"
                    f"💰 <b>Amount:</b> ₹{amt}\n"
                    f"🆔 <b>Order ID:</b> <code>{esc(oid)}</code>\n"
                    f"🔢 <b>UTR:</b> <code>{esc(detail)}</code>\n\n"
                    f"<blockquote>💵 <b>New Balance:</b> <u>₹{bal}</u></blockquote>"
                ),
                parse_mode="HTML",
            )
            await safe_dice(context.bot, uid, "🎯")
        elif result == "duplicate_utr":
            await msg.edit_text(
                f"⚠️ <b>UTR ALREADY USED</b>\n\n🔢 UTR: <code>{esc(detail)}</code>\n"
                f"This UTR has already been credited to an order.",
                parse_mode="HTML",
            )
        elif result == "error":
            await msg.edit_text("⚠️ <b>Gmail connection issue. Please tap Check Status in a moment.</b>", parse_mode="HTML")
        else:
            await msg.edit_text(
                f"⏳ <b>UTR NOT MATCHED YET</b>\n\n🧾 Order: <code>{esc(oid)}</code>\n"
                f"🔢 UTR: <code>{esc(utr_used)}</code>\n\n"
                f"If you just paid, bank emails can take 30–60s. Auto-verification is still active, "
                f"or contact @{SUPPORT_USERNAME} with your payment screenshot.",
                parse_mode="HTML",
            )
        return

    if step == "buy_custom_days":
        if not is_ascii_int(text_input, 1) or int(text_input) > 3650:
            return await update.message.reply_text("❌ Enter valid days between 1 and 3650 (or /cancel).")
        days = int(text_input)
        pid = state["pid"]
        STATES.pop(uid, None)
        return await execute_purchase(context, update.message, uid, pid, chosen_days=days)

    if step == "product_name":
        name = text_input
        if not name or len(name) > 80:
            return await update.message.reply_text("❌ Name must be 1–80 chars.")
        state["name"] = name
        state["step"] = "product_price"
        return await update.message.reply_text(
            "💵 <b>Send base / per-day price in INR (₹):</b>\n<i>(e.g. 20)</i>",
            parse_mode="HTML",
        )

    if step == "product_price":
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Enter a valid price (minimum ₹1).")
        state["price"] = int(text_input)
        state["step"] = "product_key_mode"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚡ Auto Panel Key (1 Device)", callback_data="ad:newprod_mode:auto")],
            [InlineKeyboardButton("🔑 Manual Stock Keys", callback_data="ad:newprod_mode:manual")],
            [InlineKeyboardButton("🔙 CANCEL", callback_data="ad:back")],
        ])
        return await update.message.reply_text(
            f"🔧 <b>SELECT KEY DELIVERY MODE</b>\n\n"
            f"📦 <b>Product:</b> {esc(state['name'])}\n"
            f"💵 <b>Base Price:</b> ₹{state['price']}",
            reply_markup=kb,
            parse_mode="HTML",
        )

    if step == "plan_days":
        if not is_ascii_int(text_input, 1) or int(text_input) > 3650:
            return await update.message.reply_text("❌ Enter valid days (1–3650) or tap a preset button above.")
        days = int(text_input)
        pid = state["pid"]
        STATES[uid] = {"step": "plan_price", "pid": pid, "days": days}
        return await update.message.reply_text(
            f"💵 <b>Enter the price in INR (₹) for {format_days_label(days)}:</b>\n"
            f"<i>(Type /cancel to abort)</i>",
            parse_mode="HTML",
        )

    if step == "plan_price":
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Enter a valid price (minimum ₹1).")
        plan_price = int(text_input)
        pid = state["pid"]
        days = int(state["days"])
        STATES.pop(uid, None)
        with db() as con:
            con.execute("UPDATE products SET auto_key=1, access_mode='1' WHERE id=?", (pid,))
            con.execute(
                "INSERT INTO product_plans(product_id, days, price) VALUES(?,?,?) "
                "ON CONFLICT(product_id, days) DO UPDATE SET price=excluded.price",
                (pid, days, plan_price),
            )
        text, kb = render_admin_plans_view(pid)
        return await update.message.reply_text(
            f"✅ <b>Plan Saved:</b> {format_days_label(days)} = ₹{plan_price}\n\n{text}",
            reply_markup=kb,
            parse_mode="HTML",
        )

    if step == "bulk_keys":
        lines = [x.strip() for x in text_input.splitlines() if x.strip()]
        if not lines:
            return await update.message.reply_text("❌ No keys found. Send one key per line.")
        try:
            with db() as con:
                exists = con.execute("SELECT 1 FROM products WHERE id=? AND active=1", (state["product_id"],)).fetchone()
                if not exists:
                    STATES.pop(uid, None)
                    return await update.message.reply_text("❌ Product not found or inactive.", reply_markup=admin_keyboard())
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                con.executemany(
                    "INSERT INTO keys_stock(product_id,key_text,created_at) VALUES(?,?,?)",
                    [(state["product_id"], x, now_str) for x in lines],
                )
                stock = con.execute("SELECT COUNT(*) FROM keys_stock WHERE product_id=? AND sold=0", (state["product_id"],)).fetchone()[0]
            STATES.pop(uid, None)
            return await update.message.reply_text(
                f"✅ <b>Added {len(lines)} keys.</b>\n📊 <b>Current Stock:</b> {stock}",
                reply_markup=admin_keyboard(), parse_mode="HTML",
            )
        except Exception as e:
            STATES.pop(uid, None)
            log.error(f"Error adding keys: {e}")
            return await update.message.reply_text(f"❌ <b>DB Error:</b>\n<code>{esc(e)}</code>", parse_mode="HTML")

    if step == "add_admin":
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Send a valid numeric Telegram ID.")
        target = int(text_input)
        with db() as con:
            con.execute("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (target,))
        STATES.pop(uid, None)
        return await update.message.reply_text(
            f"✅ <b>Admin <code>{target}</code> added.</b>",
            reply_markup=admin_keyboard(), parse_mode="HTML",
        )

    if step == "edit_product_name":
        name = text_input
        if not name or len(name) > 80:
            return await update.message.reply_text("❌ Name must be 1–80 chars.")
        with db() as con:
            con.execute("UPDATE products SET name=? WHERE id=?", (name, state["pid"]))
        STATES.pop(uid, None)
        return await update.message.reply_text("✅ <b>Name updated!</b>", reply_markup=admin_keyboard(), parse_mode="HTML")

    if step == "edit_product_price":
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Enter a valid price (minimum ₹1).")
        with db() as con:
            con.execute("UPDATE products SET price=? WHERE id=?", (int(text_input), state["pid"]))
        STATES.pop(uid, None)
        return await update.message.reply_text("✅ <b>Price updated!</b>", reply_markup=admin_keyboard(), parse_mode="HTML")

    if step == "broadcast_msg":
        if not update.message.text and not update.message.photo:
            return await update.message.reply_text("❌ Send a text message or a photo.")
        STATES.pop(uid, None)
        msg = await update.message.reply_text("⏳ <i>Broadcasting...</i>", parse_mode="HTML")
        with db() as con:
            users = con.execute("SELECT user_id FROM users").fetchall()
        success = 0
        failed = 0
        for u in users:
            chat_id = u["user_id"]
            try:
                if update.message.text:
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=update.message.text, parse_mode="HTML")
                    except Exception:
                        await context.bot.send_message(chat_id=chat_id, text=update.message.text)
                elif update.message.photo:
                    fid = update.message.photo[-1].file_id
                    cap = update.message.caption or ""
                    try:
                        await context.bot.send_photo(chat_id=chat_id, photo=fid, caption=cap or None, parse_mode="HTML")
                    except Exception:
                        await context.bot.send_photo(chat_id=chat_id, photo=fid, caption=cap or None)
                success += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
        await msg.edit_text(
            f"✅ <b>Broadcast Complete!</b>\n\n📩 Sent: {success}\n⚠️ Failed/Blocked: {failed}",
            parse_mode="HTML",
        )
        return

    if step == "find_user":
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Send a valid numeric Telegram ID.")
        target_uid = int(text_input)
        with db() as con:
            u = con.execute("SELECT * FROM users WHERE user_id=?", (target_uid,)).fetchone()
        if not u:
            return await update.message.reply_text("❌ User not found.")
        STATES.pop(uid, None)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚙️ MANAGE THIS USER", callback_data=f"ad:user_manage:{target_uid}")],
            [InlineKeyboardButton("🔙 BACK", callback_data="ad:back")],
        ])
        return await update.message.reply_text(f"👤 User found: <code>{target_uid}</code>", reply_markup=kb, parse_mode="HTML")

    if step in ("add_balance", "deduct_balance"):
        if not is_ascii_int(text_input, 1):
            return await update.message.reply_text("❌ Enter a valid positive amount.")
        amt = int(text_input)
        target_uid = state["target"]
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            u = con.execute("SELECT balance FROM users WHERE user_id=?", (target_uid,)).fetchone()
            if not u:
                STATES.pop(uid, None)
                return await update.message.reply_text("❌ User not found.", reply_markup=admin_keyboard())
            if step == "add_balance":
                con.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amt, target_uid))
                action_text = "added to"
            else:
                if u["balance"] < amt:
                    return await update.message.reply_text(
                        f"❌ Insufficient user balance. Current balance: ₹{u['balance']}.",
                        parse_mode="HTML",
                    )
                con.execute("UPDATE users SET balance=balance-? WHERE user_id=?", (amt, target_uid))
                action_text = "deducted from"
            new_bal = con.execute("SELECT balance FROM users WHERE user_id=?", (target_uid,)).fetchone()[0]
        STATES.pop(uid, None)
        return await update.message.reply_text(
            f"✅ <b>Success!</b>\n₹{amt} {action_text} user <code>{target_uid}</code>.\n💰 New Balance: ₹{new_bal}",
            reply_markup=admin_keyboard(), parse_mode="HTML",
        )

    if step == "manual_approve_order":
        oid = text_input.upper()
        STATES.pop(uid, None)
        status, row, new_bal = approve_pending_order(oid)
        if status == "not_found":
            return await update.message.reply_text("❌ Order ID not found.", reply_markup=admin_keyboard())
        if status == "already_success" or status == "skip":
            return await update.message.reply_text("⚠️ Already successful or inactive.", reply_markup=admin_keyboard())
        if status != "credited":
            return await update.message.reply_text(f"❌ Could not approve ({esc(status)}).", reply_markup=admin_keyboard(), parse_mode="HTML")
        await update.message.reply_text(
            f"✅ <b>Order {esc(oid)} approved!</b>\n👤 User: <code>{row['user_id']}</code>\n"
            f"💰 Amount: ₹{row['amount']}\n💵 New Balance: ₹{new_bal}",
            reply_markup=admin_keyboard(), parse_mode="HTML",
        )
        try:
            await context.bot.send_message(
                chat_id=row["user_id"],
                text=f"🟢 <b>Payment Manually Verified!</b>\n\n💰 Amount: ₹{row['amount']}\n🆔 Order: <code>{esc(oid)}</code>\n💵 New Balance: ₹{new_bal}",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    if step == "fsub_add_channel":
        raw = text_input.strip()
        chat_id_str = ""
        invite_link = ""
        title = ""

        # Format: -1001234567890 | https://t.me/+... (or space separated)
        parts = [p.strip() for p in re.split(r"[|\s]+", raw, maxsplit=1) if p.strip()]
        if len(parts) == 2 and re.fullmatch(r"(?:-100\d+|@\w{3,})", parts[0]) and parts[1].startswith("http"):
            chat_id_str = parts[0]
            invite_link = parts[1]
        elif re.fullmatch(r"@([A-Za-z0-9_]{3,})", raw):
            chat_id_str = raw
            invite_link = f"https://t.me/{raw[1:]}"
        elif re.fullmatch(r"https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})/?", raw, re.I):
            uname = raw.rstrip("/").rsplit("/", 1)[-1]
            chat_id_str = f"@{uname}"
            invite_link = f"https://t.me/{uname}"
        elif "t.me/+" in raw or "joinchat/" in raw:
            return await update.message.reply_text(
                "⚠️ <b>Private invite link detected!</b>\n\n"
                "Telegram requires the channel ID too for private links.\n"
                "Send it like:\n<code>-1001234567890 | https://t.me/+YourCode</code>",
                parse_mode="HTML",
            )
        else:
            return await update.message.reply_text(
                "❌ <b>Invalid format.</b>\n\n"
                "Send <code>@channel</code>, <code>https://t.me/channel</code>, or "
                "<code>-1001234567890 | https://t.me/+InviteCode</code>.",
                parse_mode="HTML",
            )

        warn_note = ""
        try:
            chat_obj = await context.bot.get_chat(_parse_chat_ref(chat_id_str))
            chat_id_str = str(chat_obj.id)
            title = (getattr(chat_obj, "title", None) or getattr(chat_obj, "username", None) or "Channel").strip()[:64]
            if not invite_link:
                invite_link = getattr(chat_obj, "invite_link", None) or (
                    f"https://t.me/{chat_obj.username}" if getattr(chat_obj, "username", None) else ""
                )
            try:
                me_member = await context.bot.get_chat_member(chat_id=chat_obj.id, user_id=context.bot.id)
                if getattr(me_member, "status", "") not in ("administrator", "creator"):
                    warn_note = "\n\n⚠️ <i>Bot is not Admin in this channel yet — make it Admin so it can verify joins!</i>"
            except Exception:
                warn_note = "\n\n⚠️ <i>Could not verify bot Admin status — make sure this bot is Admin in the channel!</i>"
        except Exception as e:
            title = parts[0] if len(parts) == 2 else chat_id_str.lstrip("@")
            warn_note = f"\n\n⚠️ <i>Could not fetch channel info ({esc(e)}). Make sure this bot is added as Admin there!</i>"

        with db() as con:
            con.execute(
                "INSERT INTO force_channels(chat_id, title, invite_link) VALUES(?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, invite_link=excluded.invite_link",
                (chat_id_str, title or "Channel", invite_link),
            )
            con.execute("UPDATE users SET fsub_passed=0")
        STATES.pop(uid, None)
        return await update.message.reply_text(
            f"✅ <b>Force Join Channel Added!</b>\n\n"
            f"📢 <b>Name:</b> {esc(title)}\n"
            f"🆔 <b>ID:</b> <code>{esc(chat_id_str)}</code>\n"
            f"🔗 <b>Link:</b> {esc(invite_link)}{warn_note}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ ADD ANOTHER", callback_data="ad:fsub_add")],
                [InlineKeyboardButton("🔗 MANAGE CHANNELS", callback_data="ad:fsub")],
                [InlineKeyboardButton("🔙 ADMIN PANEL", callback_data="ad:back")],
            ]),
            parse_mode="HTML",
        )

# ═══════════════════════════════════════════════════════════════
# BACKGROUND WORKER
# ═══════════════════════════════════════════════════════════════
async def payment_worker(app):
    log.info("🚀 Payment auto-detect worker started (interval=%ss)", WORKER_INTERVAL)
    await asyncio.sleep(5)  # let startup settle
    while not STOP_WORKER.is_set():
        try:
            credited = await asyncio.to_thread(FAMPAY.auto_scan_all_pending)
            for order_row, utr in credited:
                user_id = order_row["user_id"]
                oid = order_row["order_id"]
                amount = order_row["amount"]
                with db() as con:
                    bal = con.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()["balance"]
                text = (
                    f"🟢 <b>𝑷𝑨𝒀𝑴𝑬𝑵𝑻 𝑨𝑼𝑻𝑶-𝑫𝑬𝑻𝑬𝑪𝑻𝑬𝑫</b> 🟢\n"
                    f"{GLOW_DIV}\n"
                    f"🎉 <b>We received your payment!</b>\n\n"
                    f"💰 <b>Amount:</b> ₹{amount}\n"
                    f"🆔 <b>Order ID:</b> <code>{esc(oid)}</code>\n"
                    f"🔢 <b>UTR:</b> <code>{esc(utr or '—')}</code>\n\n"
                    f"<blockquote>💵 <b>New Balance:</b> <u>₹{bal}</u></blockquote>\n\n"
                    f"🛒 <i>You can now purchase products!</i>"
                )
                try:
                    await app.bot.send_message(chat_id=user_id, text=text, parse_mode="HTML")
                    await safe_dice(app.bot, user_id, "🎯")
                except Exception as e:
                    log.warning(f"notify user {user_id} failed: {e}")
                STATES.pop(user_id, None)
                log.info(f"✅ Auto-credited order {oid} for user {user_id} (₹{amount})")
        except Exception as e:
            log.warning(f"payment_worker error: {e}")
        await asyncio.sleep(WORKER_INTERVAL)

# ═══════════════════════════════════════════════════════════════
# APP LIFECYCLE
# ═══════════════════════════════════════════════════════════════
async def error_handler(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error:", exc_info=context.error)

async def post_init(app):
    log.info("🔧 post_init: initializing DB + worker")
    FAMPAY.init()
    STOP_WORKER.clear()
    app.bot_data["payment_worker_task"] = asyncio.create_task(payment_worker(app))
    log.info("✅ Bot ready")

async def post_shutdown(app):
    STOP_WORKER.set()
    task = app.bot_data.get("payment_worker_task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    log.info("Bot shutdown")

def main():
    log.info("📦 init_db...")
    init_db()
    log.info("✅ DB initialized at %s", DB_PATH)
    log.info("🤖 Building Application...")
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(20.0)
        .read_timeout(20.0)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("refer", refer_command))
    app.add_handler(CommandHandler("leaderboard", leaderboard_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("lock", lock_admin_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, message_router))
    app.add_error_handler(error_handler)
    log.info("▶️ Starting polling...")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
        bootstrap_retries=-1,
    )

if __name__ == "__main__":
    main()
