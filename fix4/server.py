"""VG7 — Multi-Tenant SaaS Backend (FastAPI + SQLite)
- Complete multi-company data isolation (Company A NEVER sees Company B's data)
- Company self-registration + per-company Admin (Director)
- Automatic Telegram Bot notifications (Director & Staff chat IDs)
- Built-in AI Chatbot / Assistant (Google Gemini / OpenAI-compatible + offline rule-based fallback)
- Telegram Webhook endpoint for interactive AI Q&A straight from Telegram
- Account expiration days + live countdown + automatic lock/unlock worker
- Automatic QR code generation & company-scoped QR lookup
- Strict server-side & client-side RBAC (exact 5-role matrix preserved)
"""

from __future__ import annotations
from starlette.concurrency import run_in_threadpool
from starlette.background import BackgroundTask

import csv
from contextlib import closing
from fastapi.responses import JSONResponse
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

# ---------------------------------------------------------------------------
# Paths & config
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DATA_DIR = Path(os.environ.get("G7_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get("G7_DB_PATH", str(DATA_DIR / "vg7.db")))
META_PATH = BASE_DIR / "meta_config.json"

SESSION_COOKIE = "g7_session"
SESSION_TTL_DAYS = 14
PBKDF2_ITERS = 120_000

with open(META_PATH, "r", encoding="utf-8") as _f:
    META = json.load(_f)

MODULES = META["modules"]
ENTITIES = META["entities"]
ROLES = META["roles"]
PERMS_BY_ROLE: dict[str, dict[str, str]] = META["perms_by_role"]
ENTITY_MAP = {e["name"]: e for e in ENTITIES}

try:
    import qrcode

    HAS_QRCODE = True
except ImportError:
    HAS_QRCODE = False

# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
VN_TZ = timezone(timedelta(hours=7))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def fmt_dt(dt_obj: Optional[datetime] = None) -> str:
    d = dt_obj or now_utc().astimezone(VN_TZ)
    return d.strftime("%Y-%m-%d %H:%M:%S")


def fmt_iso(dt_obj: Optional[datetime]) -> str:
    if not dt_obj:
        return ""
    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=timezone.utc)
    return dt_obj.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> Optional[datetime]:
    if not s:
        return None
    s = s.strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            d = datetime.strptime(s, fmt)
            if fmt.endswith("Z"):
                return d.replace(tzinfo=timezone.utc)
            return d.replace(tzinfo=VN_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def remaining_seconds(expires_at_str: str) -> Optional[int]:
    exp = parse_iso(expires_at_str)
    if not exp:
        return None
    return int((exp - now_utc()).total_seconds())


def clean_company_code(code: str) -> str:
    c = re.sub(r"[^A-Za-z0-9_-]", "", (code or "").strip().upper())
    return c[:32]


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------
def hash_pin(pin: str) -> str:
    salt = secrets.token_hex(12)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERS)
    return f"pbkdf2${PBKDF2_ITERS}${salt}${dk.hex()}"


def _tok_hash(tok: str) -> str:
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()


COOKIE_SECURE = os.environ.get("G7_COOKIE_SECURE", "0") == "1"
SETUP_TOKEN = os.environ.get("G7_SETUP_TOKEN", "").strip()
MAX_BODY_BYTES = int(os.environ.get("G7_MAX_BODY", str(2 * 1024 * 1024)))
VALID_ROLES = {"director", "accountant", "warehouse", "technician", "staff"}
PUBLIC_SETTING_KEYS = {"company_name", "company_short", "currency", "footer_note", "show_lead_hours"}
_FAILS: dict[str, list[float]] = {}
_RATE_BUCKETS: dict[str, list[float]] = {}
_DUMMY_PIN_HASH = hash_pin(secrets.token_hex(16))


def _rate_ok(key: str, limit: int = 10, window: int = 60) -> bool:
    now = time.time()
    arr = [t for t in _RATE_BUCKETS.get(key, []) if now - t < window]
    if len(arr) >= limit:
        _RATE_BUCKETS[key] = arr
        return False
    arr.append(now)
    _RATE_BUCKETS[key] = arr
    return True


def _too_many_fails(key: str, limit: int = 5, window: int = 900) -> bool:
    now = time.time()
    arr = [t for t in _FAILS.get(key, []) if now - t < window]
    _FAILS[key] = arr
    return len(arr) >= limit


def _record_fail(key: str) -> None:
    _FAILS.setdefault(key, []).append(time.time())


def pos_qty(v, field: str = "qty", hi: int = 100_000) -> int:
    try:
        q = int(str(v))
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} không hợp lệ.")
    if not (1 <= q <= hi):
        raise HTTPException(400, f"{field} phải trong khoảng 1..{hi}.")
    return q


def nonneg_num(v, field: str = "cost", hi: float = 1e12) -> float:
    try:
        n = float(v or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} không hợp lệ.")
    if not 0 <= n <= hi:
        raise HTTPException(400, f"{field} phải >= 0.")
    return n


OWNED_TABLES = {
    "item_id": "items",
    "warehouse_id": "warehouses",
    "show_id": "shows",
    "owner_id": "users",
    "to_user": "users",
    "from_user": "users",
    "technician_id": "users",
    "assigned_to": "users",
    "category_id": "categories",
    "keeper_id": "users",
    "dispatch_id": "dispatches",
}


def assert_owned(conn: sqlite3.Connection, cid: int, field: str, value) -> int:
    try:
        v = int(str(value or 0))
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} không hợp lệ.")
    if (
        v
        and not conn.execute(
            f"SELECT 1 FROM {OWNED_TABLES[field]} WHERE id=? AND company_id=?", (v, cid)
        ).fetchone()
    ):
        raise HTTPException(400, f"{field} không thuộc công ty của bạn.")
    return v


def guard_target_user(old_row, actor: dict) -> None:
    if old_row and old_row["is_super"] and old_row["id"] != actor["id"]:
        raise HTTPException(403, "Không thể thay đổi tài khoản chủ phần mềm.")


def csv_safe(v) -> str:
    s = "" if v is None else str(v)
    return ("'" + s) if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def verify_pin(pin: str, stored: str) -> bool:
    if not stored or not pin or not stored.startswith("pbkdf2$"):
        return False
    parts = stored.split("$")
    if len(parts) != 4:
        return False
    try:
        iters = int(parts[1])
    except ValueError:
        return False
    salt = parts[2]
    expected = parts[3]
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), iters)
    return hmac.compare_digest(dk.hex(), expected)


# ---------------------------------------------------------------------------
# SQLite helpers & multi-tenant schema
# ---------------------------------------------------------------------------
_db_lock = threading.RLock()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def rows_to_list(rows) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


TENANT_TABLES = [
    "users",
    "categories",
    "abbrs",
    "warehouses",
    "items",
    "stock",
    "stock_moves",
    "shows",
    "show_items",
    "dispatches",
    "dispatch_items",
    "handovers",
    "handover_items",
    "returns",
    "return_items",
    "repairs",
    "purchases",
    "stocktakes",
    "stocktake_items",
    "alerts",
    "audit",
]


def seed_company_defaults(
    conn: sqlite3.Connection,
    company_id: int,
    company_name: str,
    company_phone: str = "",
    company_addr: str = "",
) -> None:
    defaults = {
        "company_name": company_name,
        "company_short": company_name[:28],
        "company_addr": company_addr,
        "company_phone": company_phone,
        "email": "",
        "tax_code": "",
        "website": "",
        "currency": "VND",
        "stocktake_cycle_days": "90",
        "show_lead_hours": "24",
        "footer_note": "Phiếu chỉ có giá trị trong ngày",
        "bank_name": "",
        "bank_acc": "",
        "bank_owner": "",
    }
    for k, v in defaults.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings(company_id, key, value) VALUES(?, ?, ?)", (company_id, k, v)
        )
    # Default categories for new company if empty
    cat_cnt = conn.execute("SELECT COUNT(*) FROM categories WHERE company_id=?", (company_id,)).fetchone()[
        0
    ]
    if cat_cnt == 0:
        for nm in [
            "Hiệu ứng khói",
            "Ánh sáng",
            "Âm thanh",
            "Màn hình LED",
            "Sân khấu & khung",
            "Nguồn & dây",
            "Phụ tùng",
        ]:
            conn.execute(
                "INSERT INTO categories(company_id, code, name, kind, note) VALUES(?,?,?,?,?)",
                (company_id, "", nm, "device", ""),
            )
    wh_cnt = conn.execute("SELECT COUNT(*) FROM warehouses WHERE company_id=?", (company_id,)).fetchone()[0]
    if wh_cnt == 0:
        conn.execute(
            "INSERT INTO warehouses(company_id, code, name, address, keeper_id, active) VALUES(?,?,?,?,?,?)",
            (company_id, "KHO-CHINH", "Kho chính", company_addr, 0, 1),
        )


def init_db() -> None:
    with _db_lock, closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS companies(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              code TEXT UNIQUE NOT NULL,
              name TEXT NOT NULL,
              phone TEXT NOT NULL DEFAULT '',
              address TEXT NOT NULL DEFAULT '',
              active INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL DEFAULT '',
              duration_days INTEGER NOT NULL DEFAULT 0,
              expires_at TEXT NOT NULL DEFAULT '',
              auto_lock INTEGER NOT NULL DEFAULT 1,
              locked_reason TEXT NOT NULL DEFAULT '',
              tg_enabled INTEGER NOT NULL DEFAULT 0,
              tg_bot_token TEXT NOT NULL DEFAULT '',
              tg_director_chat_id TEXT NOT NULL DEFAULT '',
              tg_staff_chat_id TEXT NOT NULL DEFAULT '',
              ai_provider TEXT NOT NULL DEFAULT 'gemini',
              ai_api_key TEXT NOT NULL DEFAULT '',
              ai_model TEXT NOT NULL DEFAULT 'gemini-2.0-flash',
              ai_system_prompt TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS users(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              username TEXT NOT NULL,
              full_name TEXT NOT NULL DEFAULT '',
              role TEXT NOT NULL DEFAULT 'staff',
              phone TEXT NOT NULL DEFAULT '',
              pin TEXT NOT NULL DEFAULT '',
              active INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL DEFAULT '',
              duration_days INTEGER NOT NULL DEFAULT 0,
              expires_at TEXT NOT NULL DEFAULT '',
              auto_lock INTEGER NOT NULL DEFAULT 1,
              locked_reason TEXT NOT NULL DEFAULT '',
              last_login_at TEXT NOT NULL DEFAULT '',
              exp_notified INTEGER NOT NULL DEFAULT 0,
              is_super INTEGER NOT NULL DEFAULT 0,
              bound_device_id TEXT NOT NULL DEFAULT '',
              bound_device_name TEXT NOT NULL DEFAULT '',
              bound_at TEXT NOT NULL DEFAULT '',
              UNIQUE(company_id, username)
            );
            CREATE TABLE IF NOT EXISTS sessions(
              token TEXT PRIMARY KEY,
              user_id INTEGER NOT NULL,
              company_id INTEGER NOT NULL DEFAULT 1,
              expires_at TEXT NOT NULL,
              device_info TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS settings(
              company_id INTEGER NOT NULL DEFAULT 1,
              key TEXT NOT NULL,
              value TEXT NOT NULL DEFAULT '',
              PRIMARY KEY(company_id, key)
            );
            CREATE TABLE IF NOT EXISTS seqs(
              company_id INTEGER NOT NULL DEFAULT 1,
              name TEXT NOT NULL,
              val INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(company_id, name)
            );
            CREATE TABLE IF NOT EXISTS categories(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              name TEXT NOT NULL,
              kind TEXT NOT NULL DEFAULT 'device',
              note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS abbrs(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL,
              meaning TEXT NOT NULL,
              kind TEXT NOT NULL DEFAULT 'item',
              note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS warehouses(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              name TEXT NOT NULL,
              address TEXT NOT NULL DEFAULT '',
              keeper_id INTEGER NOT NULL DEFAULT 0,
              active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS items(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              name TEXT NOT NULL,
              abbr TEXT NOT NULL DEFAULT '',
              category_id INTEGER NOT NULL DEFAULT 0,
              unit TEXT NOT NULL DEFAULT 'cái',
              kind TEXT NOT NULL DEFAULT 'device',
              min_stock INTEGER NOT NULL DEFAULT 0,
              serial_tracked INTEGER NOT NULL DEFAULT 0,
              note TEXT NOT NULL DEFAULT '',
              photo TEXT NOT NULL DEFAULT '',
              active INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS stock(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              item_id INTEGER NOT NULL,
              warehouse_id INTEGER NOT NULL,
              qty_total INTEGER NOT NULL DEFAULT 0,
              qty_avail INTEGER NOT NULL DEFAULT 0,
              qty_out INTEGER NOT NULL DEFAULT 0,
              qty_broken INTEGER NOT NULL DEFAULT 0,
              UNIQUE(company_id, item_id, warehouse_id)
            );
            CREATE TABLE IF NOT EXISTS stock_moves(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              item_id INTEGER NOT NULL,
              warehouse_id INTEGER NOT NULL DEFAULT 0,
              qty INTEGER NOT NULL DEFAULT 0,
              mtype TEXT NOT NULL DEFAULT 'in',
              ref_type TEXT NOT NULL DEFAULT '',
              ref_id INTEGER NOT NULL DEFAULT 0,
              ref_code TEXT NOT NULL DEFAULT '',
              note TEXT NOT NULL DEFAULT '',
              user_id INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS shows(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              title TEXT NOT NULL,
              customer TEXT NOT NULL DEFAULT '',
              location TEXT NOT NULL DEFAULT '',
              contact TEXT NOT NULL DEFAULT '',
              start_at TEXT NOT NULL DEFAULT '',
              end_at TEXT NOT NULL DEFAULT '',
              owner_id INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'draft',
              note TEXT NOT NULL DEFAULT '',
              staff_count INTEGER NOT NULL DEFAULT 0,
              staff_ids TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS show_items(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              show_id INTEGER NOT NULL,
              item_id INTEGER NOT NULL,
              qty INTEGER NOT NULL DEFAULT 1,
              warehouse_id INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'reserved',
              note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS dispatches(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              show_id INTEGER NOT NULL DEFAULT 0,
              warehouse_id INTEGER NOT NULL DEFAULT 0,
              created_by INTEGER NOT NULL DEFAULT 0,
              wh_by INTEGER NOT NULL DEFAULT 0,
              wh_at TEXT NOT NULL DEFAULT '',
              tech_by INTEGER NOT NULL DEFAULT 0,
              tech_at TEXT NOT NULL DEFAULT '',
              issued_by INTEGER NOT NULL DEFAULT 0,
              issued_at TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'draft',
              note TEXT NOT NULL DEFAULT '',
              reject_reason TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS dispatch_items(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              dispatch_id INTEGER NOT NULL,
              item_id INTEGER NOT NULL,
              qty_req INTEGER NOT NULL DEFAULT 1,
              qty_issued INTEGER NOT NULL DEFAULT 0,
              note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS handovers(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              htype TEXT NOT NULL DEFAULT 'issue',
              show_id INTEGER NOT NULL DEFAULT 0,
              dispatch_id INTEGER NOT NULL DEFAULT 0,
              from_user INTEGER NOT NULL DEFAULT 0,
              to_user INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'pending',
              note TEXT NOT NULL DEFAULT '',
              created_by INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL DEFAULT '',
              confirmed_by INTEGER NOT NULL DEFAULT 0,
              confirmed_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS handover_items(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              handover_id INTEGER NOT NULL,
              item_id INTEGER NOT NULL,
              qty INTEGER NOT NULL DEFAULT 1,
              condition TEXT NOT NULL DEFAULT 'ok',
              note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS returns(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              show_id INTEGER NOT NULL DEFAULT 0,
              warehouse_id INTEGER NOT NULL DEFAULT 0,
              created_by INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'draft',
              note TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT '',
              confirmed_by INTEGER NOT NULL DEFAULT 0,
              confirmed_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS return_items(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              return_id INTEGER NOT NULL,
              item_id INTEGER NOT NULL,
              qty_expected INTEGER NOT NULL DEFAULT 0,
              qty_returned INTEGER NOT NULL DEFAULT 0,
              condition TEXT NOT NULL DEFAULT 'ok',
              accessory TEXT NOT NULL DEFAULT '',
              note TEXT NOT NULL DEFAULT '',
              photo TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS repairs(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              item_id INTEGER NOT NULL DEFAULT 0,
              qty INTEGER NOT NULL DEFAULT 1,
              show_id INTEGER NOT NULL DEFAULT 0,
              reported_by INTEGER NOT NULL DEFAULT 0,
              description TEXT NOT NULL DEFAULT '',
              fault_pos TEXT NOT NULL DEFAULT '',
              photo TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'new',
              technician_id INTEGER NOT NULL DEFAULT 0,
              due_date TEXT NOT NULL DEFAULT '',
              cost INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL DEFAULT '',
              started_at TEXT NOT NULL DEFAULT '',
              done_at TEXT NOT NULL DEFAULT '',
              verified_by INTEGER NOT NULL DEFAULT 0,
              verified_at TEXT NOT NULL DEFAULT '',
              note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS purchases(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              kind TEXT NOT NULL DEFAULT 'part',
              item_id INTEGER NOT NULL DEFAULT 0,
              item_name TEXT NOT NULL DEFAULT '',
              qty INTEGER NOT NULL DEFAULT 1,
              est_cost INTEGER NOT NULL DEFAULT 0,
              actual_cost INTEGER NOT NULL DEFAULT 0,
              supplier TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'requested',
              requested_by INTEGER NOT NULL DEFAULT 0,
              accountant_id INTEGER NOT NULL DEFAULT 0,
              accountant_at TEXT NOT NULL DEFAULT '',
              director_id INTEGER NOT NULL DEFAULT 0,
              director_at TEXT NOT NULL DEFAULT '',
              reject_reason TEXT NOT NULL DEFAULT '',
              pay_method TEXT NOT NULL DEFAULT '',
              pay_ref TEXT NOT NULL DEFAULT '',
              paid_at TEXT NOT NULL DEFAULT '',
              received_at TEXT NOT NULL DEFAULT '',
              warehouse_id INTEGER NOT NULL DEFAULT 0,
              note TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS stocktakes(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              code TEXT NOT NULL DEFAULT '',
              warehouse_id INTEGER NOT NULL DEFAULT 0,
              plan_date TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'open',
              assigned_to INTEGER NOT NULL DEFAULT 0,
              created_by INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL DEFAULT '',
              note TEXT NOT NULL DEFAULT '',
              reconciled_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS stocktake_items(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              stocktake_id INTEGER NOT NULL,
              item_id INTEGER NOT NULL,
              system_qty INTEGER NOT NULL DEFAULT 0,
              actual_qty INTEGER NOT NULL DEFAULT -1,
              reason TEXT NOT NULL DEFAULT '',
              photo TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS alerts(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              level TEXT NOT NULL DEFAULT 'info',
              atype TEXT NOT NULL DEFAULT '',
              title TEXT NOT NULL,
              body TEXT NOT NULL DEFAULT '',
              entity TEXT NOT NULL DEFAULT '',
              entity_id INTEGER NOT NULL DEFAULT 0,
              target_role TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'open',
              created_at TEXT NOT NULL DEFAULT '',
              resolved_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL DEFAULT 1,
              user_id INTEGER NOT NULL DEFAULT 0,
              user_name TEXT NOT NULL DEFAULT '',
              action TEXT NOT NULL DEFAULT '',
              entity TEXT NOT NULL DEFAULT '',
              entity_id INTEGER NOT NULL DEFAULT 0,
              detail TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS payments(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL,
              amount INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'paid',
              method TEXT NOT NULL DEFAULT 'transfer',
              package_name TEXT NOT NULL DEFAULT '',
              note TEXT NOT NULL DEFAULT '',
              paid_at TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS device_keys(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              key_code TEXT UNIQUE NOT NULL,
              user_id INTEGER NOT NULL DEFAULT 0,
              company_id INTEGER NOT NULL DEFAULT 0,
              used INTEGER NOT NULL DEFAULT 0,
              used_at TEXT NOT NULL DEFAULT '',
              used_device_id TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS chat_logs(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              company_id INTEGER NOT NULL,
              user_id INTEGER NOT NULL DEFAULT 0,
              channel TEXT NOT NULL DEFAULT 'web',
              question TEXT NOT NULL,
              answer TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT ''
            );
            """
        )

        # Safe migrations if upgrading an older DB
        for t in TENANT_TABLES + ["sessions"]:
            cols = {r["name"] for r in cur.execute(f"PRAGMA table_info({t})").fetchall()}
            if "company_id" not in cols:
                cur.execute(f"ALTER TABLE {t} ADD COLUMN company_id INTEGER NOT NULL DEFAULT 1")
        u_cols = {r["name"] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        for col, ddl in [
            ("exp_notified", "INTEGER NOT NULL DEFAULT 0"),
            ("is_super", "INTEGER NOT NULL DEFAULT 0"),
            ("bound_device_id", "TEXT NOT NULL DEFAULT ''"),
            ("bound_device_name", "TEXT NOT NULL DEFAULT ''"),
            ("bound_at", "TEXT NOT NULL DEFAULT ''"),
        ]:
            if col not in u_cols:
                cur.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        c_cols = {r["name"] for r in cur.execute("PRAGMA table_info(companies)").fetchall()}
        for col, ddl in [
            ("duration_days", "INTEGER NOT NULL DEFAULT 0"),
            ("expires_at", "TEXT NOT NULL DEFAULT ''"),
            ("auto_lock", "INTEGER NOT NULL DEFAULT 1"),
            ("locked_reason", "TEXT NOT NULL DEFAULT ''"),
        ]:
            if col not in c_cols:
                cur.execute(f"ALTER TABLE companies ADD COLUMN {col} {ddl}")
        sh_cols = {r["name"] for r in cur.execute("PRAGMA table_info(shows)").fetchall()}
        for col, ddl in [
            ("staff_count", "INTEGER NOT NULL DEFAULT 0"),
            ("staff_ids", "TEXT NOT NULL DEFAULT ''"),
        ]:
            if col not in sh_cols:
                cur.execute(f"ALTER TABLE shows ADD COLUMN {col} {ddl}")
        co_cols = {r[1] for r in cur.execute("PRAGMA table_info(companies)").fetchall()}
        for col, ddl in [("tg_webhook_id", "TEXT DEFAULT ''"), ("tg_webhook_secret", "TEXT DEFAULT ''")]:
            if col not in co_cols:
                cur.execute(f"ALTER TABLE companies ADD COLUMN {col} {ddl}")

        # Optional env bootstrap for cloud deploy
        env_user = os.environ.get("ADMIN_USER", "").strip()
        env_pass = os.environ.get("ADMIN_PASS", "").strip()
        env_co = clean_company_code(os.environ.get("COMPANY_CODE", "G7MAIN"))
        if "warehouse_id" not in {x[1] for x in cur.execute("PRAGMA table_info(repairs)")}:
            cur.execute("ALTER TABLE repairs ADD COLUMN warehouse_id INTEGER NOT NULL DEFAULT 0")
        if "snapshot" not in {x[1] for x in cur.execute("PRAGMA table_info(stocktakes)")}:
            cur.execute("ALTER TABLE stocktakes ADD COLUMN snapshot INTEGER NOT NULL DEFAULT -1")
        if not cur.execute(
            "SELECT 1 FROM items WHERE trim(code)<>'' GROUP BY company_id,lower(trim(code)) HAVING count(*)>1"
        ).fetchone():
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_item_code ON items(company_id,lower(trim(code))) WHERE trim(code)<>''"
            )
        env_co_name = os.environ.get("COMPANY_NAME", "G7 Manager")
        if env_user and env_pass:
            cnt = cur.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            if cnt == 0:
                c_cur = cur.execute(
                    "INSERT INTO companies(code, name, active, created_at) VALUES(?,?,1,?)",
                    (env_co or "G7MAIN", env_co_name, fmt_dt()),
                )
                cid = c_cur.lastrowid
                seed_company_defaults(conn, cid, env_co_name)
                cur.execute(
                    "INSERT INTO users(company_id, username, full_name, role, pin, active, created_at, duration_days, expires_at, auto_lock, is_super) VALUES(?,?,?,?,?,?,?,?,?,?,1)",
                    (
                        cid,
                        env_user,
                        "Giám đốc (Admin)",
                        "director",
                        hash_pin(env_pass),
                        1,
                        fmt_dt(),
                        0,
                        "",
                        0,
                    ),
                )
        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# Telegram Bot & AI Assistant helpers
# ---------------------------------------------------------------------------
def _send_telegram_raw(token: str, chat_id: str, text: str) -> tuple[bool, str]:
    token = (token or "").strip()
    chat_id = (chat_id or "").strip()
    if not token or not chat_id:
        return False, "Thiếu Bot Token hoặc Chat ID."
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": True}
    ).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return True, "Đã gửi Telegram thành công."
            return False, f"Telegram HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"Lỗi Telegram ({e.code}): {e.read().decode('utf-8', 'ignore')[:180]}"
    except Exception as e:
        return False, f"Không kết nối được Telegram: {e}"


def notify_company_telegram(company_id: int, target: str, text: str) -> None:
    """Send Telegram alert asynchronously. target: 'director' | 'staff' | 'both'."""

    def _worker():
        try:
            with _db_lock, closing(get_conn()) as conn:
                co = conn.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
                conn.close()
            if not co or not co["tg_enabled"] or not co["tg_bot_token"]:
                return
            header = f"🏢 [{co['name']}]\n"
            msg = header + text
            sent_ids = set()
            if target in ("director", "both") and co["tg_director_chat_id"]:
                for cid in str(co["tg_director_chat_id"]).split(","):
                    c = cid.strip()
                    if c and c not in sent_ids:
                        _send_telegram_raw(co["tg_bot_token"], c, msg)
                        sent_ids.add(c)
            if target in ("staff", "both") and co["tg_staff_chat_id"]:
                for cid in str(co["tg_staff_chat_id"]).split(","):
                    c = cid.strip()
                    if c and c not in sent_ids:
                        _send_telegram_raw(co["tg_bot_token"], c, msg)
                        sent_ids.add(c)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def build_company_snapshot(conn: sqlite3.Connection, company_id: int) -> dict[str, Any]:
    co = conn.execute("SELECT id, code, name FROM companies WHERE id=?", (company_id,)).fetchone()
    items_cnt = conn.execute(
        "SELECT COUNT(*) FROM items WHERE company_id=? AND active=1", (company_id,)
    ).fetchone()[0]
    sums = conn.execute(
        "SELECT COALESCE(SUM(qty_total),0) t, COALESCE(SUM(qty_avail),0) a, COALESCE(SUM(qty_out),0) o, COALESCE(SUM(qty_broken),0) b FROM stock WHERE company_id=?",
        (company_id,),
    ).fetchone()
    open_shows = rows_to_list(
        conn.execute(
            "SELECT code, title, customer, start_at, status FROM shows WHERE company_id=? AND status NOT IN ('returned','cancelled') ORDER BY start_at ASC LIMIT 8",
            (company_id,),
        ).fetchall()
    )
    open_repairs = rows_to_list(
        conn.execute(
            "SELECT r.code, i.name item_name, r.description, r.status FROM repairs r LEFT JOIN items i ON i.id=r.item_id AND i.company_id=r.company_id WHERE r.company_id=? AND r.status NOT IN ('verified','unrepairable') ORDER BY r.id DESC LIMIT 8",
            (company_id,),
        ).fetchall()
    )
    open_alerts = rows_to_list(
        conn.execute(
            "SELECT level, title FROM alerts WHERE company_id=? AND status='open' ORDER BY id DESC LIMIT 8",
            (company_id,),
        ).fetchall()
    )
    pending_purchases = conn.execute(
        "SELECT COUNT(*) FROM purchases WHERE company_id=? AND status NOT IN ('received','rejected')",
        (company_id,),
    ).fetchone()[0]
    low_stock = rows_to_list(
        conn.execute(
            """SELECT i.name, i.min_stock, st.qty_avail, w.name wname
           FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id
           WHERE st.company_id=? AND i.min_stock > 0 AND st.qty_avail < i.min_stock LIMIT 8""",
            (company_id,),
        ).fetchall()
    )
    exp_users = rows_to_list(
        conn.execute(
            "SELECT username, full_name, role, expires_at, active FROM users WHERE company_id=? AND role!='director' AND expires_at!=''",
            (company_id,),
        ).fetchall()
    )
    expiring_soon = []
    for u in exp_users:
        sec = remaining_seconds(u["expires_at"])
        if sec is not None and sec <= 86400 * 3:
            expiring_soon.append(
                {
                    "username": u["username"],
                    "full_name": u["full_name"],
                    "hours_left": round(max(0, sec) / 3600, 1),
                    "active": u["active"],
                }
            )
    return {
        "company_name": co["name"] if co else "",
        "company_code": co["code"] if co else "",
        "items_count": items_cnt,
        "stock_total": sums["t"],
        "stock_avail": sums["a"],
        "stock_out": sums["o"],
        "stock_broken": sums["b"],
        "open_shows": open_shows,
        "open_repairs": open_repairs,
        "open_alerts": open_alerts,
        "pending_purchases": pending_purchases,
        "low_stock": low_stock,
        "expiring_users": expiring_soon,
    }


def format_offline_ai_summary(snap: dict[str, Any], question: str = "") -> str:
    q = (question or "").lower()
    lines = [f"📊 Báo cáo nhanh · {snap['company_name']} ({snap['company_code']})"]
    if any(k in q for k in ("show", "lịch")):
        lines.append(f"\n🎬 Show đang mở ({len(snap['open_shows'])}):")
        if snap["open_shows"]:
            for s in snap["open_shows"]:
                lines.append(
                    f"- {s['code']}: {s['title']} ({s['status']}) — {s['start_at'] or 'Chưa đặt giờ'}"
                )
        else:
            lines.append("- Hiện không có show nào đang mở.")
    elif any(k in q for k in ("hỏng", "sửa", "repair", "lỗi")):
        lines.append(f"\n🛠 Máy đang báo hỏng / sửa chữa ({len(snap['open_repairs'])}):")
        if snap["open_repairs"]:
            for r in snap["open_repairs"]:
                lines.append(
                    f"- {r['code']}: {r['item_name'] or 'Thiết bị'} ({r['status']}) — {r['description'] or ''}"
                )
        else:
            lines.append("- Không có thiết bị nào đang hỏng.")
    elif any(k in q for k in ("tài khoản", "user", "hết hạn", "khóa")):
        lines.append(f"\n👤 Tài khoản sắp hết hạn / đã hết hạn ({len(snap['expiring_users'])}):")
        if snap["expiring_users"]:
            for u in snap["expiring_users"]:
                st = "Đang khóa" if not u["active"] else f"Còn ~{u['hours_left']} giờ"
                lines.append(f"- {u['full_name']} ({u['username']}): {st}")
        else:
            lines.append("- Tất cả tài khoản đều còn hạn dài.")
    else:
        lines.append(
            f"• Thiết bị: {snap['items_count']} mã | Tổng: {snap['stock_total']} | Khả dụng: {snap['stock_avail']} | Đang đi show: {snap['stock_out']} | Hỏng: {snap['stock_broken']}"
        )
        lines.append(
            f"• Show đang mở: {len(snap['open_shows'])} | Sửa chữa mở: {len(snap['open_repairs'])} | Mua sắm chờ: {snap['pending_purchases']} | Cảnh báo mở: {len(snap['open_alerts'])}"
        )
        if snap["low_stock"]:
            lines.append("\n⚠️ Thiết bị dưới định mức:")
            for l in snap["low_stock"][:5]:
                lines.append(f"- {l['name']} ({l['wname']}): {l['qty_avail']}/{l['min_stock']}")
        if snap["expiring_users"]:
            lines.append("\n⏳ Tài khoản cần chú ý gia hạn:")
            for u in snap["expiring_users"][:5]:
                lines.append(
                    f"- {u['full_name']} ({u['username']}): {'Đã khóa' if not u['active'] else str(u['hours_left']) + 'h còn lại'}"
                )
    pass
    return "\n".join(lines)


def ask_company_ai(company_id: int, question: str, include_users: bool = False) -> tuple[str, str]:
    """Ask AI model strictly scoped to company_id's snapshot. Returns (answer, provider_used)."""
    with _db_lock, closing(get_conn()) as conn:
        co = conn.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
        snap = build_company_snapshot(conn, company_id)
        if not include_users:
            snap["expiring_users"] = []
        conn.close()
    if not co:
        return "Không tìm thấy dữ liệu công ty.", "none"

    provider = (co["ai_provider"] or "gemini").strip().lower()
    api_key = (co["ai_api_key"] or "").strip()
    model = (co["ai_model"] or "gemini-2.0-flash").strip()
    custom_sys = (co["ai_system_prompt"] or "").strip()

    if not api_key or provider == "none":
        return format_offline_ai_summary(snap, question), "offline-data-bot"

    system_prompt = (
        f"Bạn là Trợ lý AI nội bộ của công ty '{co['name']}' (mã: {co['code']}). "
        f"CHỈ trả lời dựa trên dữ liệu thực tế của công ty này bên dưới, tuyệt đối không bịa số liệu. "
        f"Trả lời ngắn gọn, rõ ràng, thân thiện bằng tiếng Việt.\n"
        f"{custom_sys}\n\n"
        f"DỮ LIỆU HIỆN TẠI:\n{json.dumps(snap, ensure_ascii=False)}"
    )

    if provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = json.dumps(
            {"contents": [{"role": "user", "parts": [{"text": f"{system_prompt}\n\nCâu hỏi: {question}"}]}]}
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ans = data["candidates"][0]["content"]["parts"][0]["text"]
                return ans.strip(), f"gemini:{model}"
        except Exception:
            return format_offline_ai_summary(
                snap, question
            ) + "\n\n(Lưu ý: tạm thời không kết nối được dịch vụ AI.)", "offline-fallback"

    if provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        payload = json.dumps(
            {
                "model": model or "gpt-4o-mini",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ans = data["choices"][0]["message"]["content"]
                return ans.strip(), f"openai:{model}"
        except Exception as e:
            return format_offline_ai_summary(
                snap, question
            ) + f"\n\n(Lưu ý: không gọi được OpenAI API: {e})", "offline-fallback"

    return format_offline_ai_summary(snap, question), "offline-data-bot"


# ---------------------------------------------------------------------------
# Code sequence, audit, stock helpers (strictly company-scoped)
# ---------------------------------------------------------------------------
def next_code(conn: sqlite3.Connection, company_id: int, prefix: str) -> str:
    ym = now_utc().astimezone(VN_TZ).strftime("%y%m")
    key = f"{prefix}-{ym}"
    row = conn.execute("SELECT val FROM seqs WHERE company_id=? AND name=?", (company_id, key)).fetchone()
    val = (row["val"] + 1) if row else 1
    conn.execute(
        "INSERT OR REPLACE INTO seqs(company_id, name, val) VALUES(?, ?, ?)", (company_id, key, val)
    )
    return f"{prefix}-{ym}-{val:03d}"


def write_audit(
    conn: sqlite3.Connection,
    company_id: int,
    user: Optional[dict],
    action: str,
    entity: str,
    entity_id: int = 0,
    detail: str = "",
) -> None:
    uid = user["id"] if user else 0
    uname = (user.get("full_name") or user.get("username")) if user else "Hệ thống"
    conn.execute(
        "INSERT INTO audit(company_id, user_id, user_name, action, entity, entity_id, detail, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (company_id, uid, uname, action, entity, int(entity_id or 0), detail, fmt_dt()),
    )


def ensure_stock_row(
    conn: sqlite3.Connection, company_id: int, item_id: int, warehouse_id: int
) -> sqlite3.Row:
    record(conn, company_id, "items", item_id)
    record(conn, company_id, "warehouses", warehouse_id)
    row = conn.execute(
        "SELECT * FROM stock WHERE company_id=? AND item_id=? AND warehouse_id=?",
        (company_id, item_id, warehouse_id),
    ).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO stock(company_id, item_id, warehouse_id, qty_total, qty_avail, qty_out, qty_broken) VALUES(?,?,?,?,?,?,?)",
            (company_id, item_id, warehouse_id, 0, 0, 0, 0),
        )
        row = conn.execute(
            "SELECT * FROM stock WHERE company_id=? AND item_id=? AND warehouse_id=?",
            (company_id, item_id, warehouse_id),
        ).fetchone()
    return row


def serialize_user(row: sqlite3.Row | dict) -> dict[str, Any]:
    d = dict(row)
    d.pop("pin", None)
    rem = remaining_seconds(d.get("expires_at") or "")
    d["remaining_seconds"] = rem
    d["is_expired"] = bool(rem is not None and rem <= 0)
    return d


# ---------------------------------------------------------------------------
# Automatic expiration lock/unlock + Telegram warning worker
# ---------------------------------------------------------------------------
def enforce_expirations(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """Lock expired accounts and queue Telegram notifications."""
    tg_events: list[tuple[int, str]] = []
    now = now_utc()
    rows = conn.execute(
        "SELECT id, company_id, username, full_name, role, active, auto_lock, expires_at, exp_notified FROM users WHERE active=1 AND auto_lock=1 AND expires_at != ''"
    ).fetchall()
    for r in rows:
        if r["role"] == "director":
            continue
        exp = parse_iso(r["expires_at"])
        if not exp:
            continue
        sec_left = int((exp - now).total_seconds())
        if sec_left <= 0:
            conn.execute("UPDATE users SET active=0, locked_reason='expired' WHERE id=?", (r["id"],))
            conn.execute("DELETE FROM sessions WHERE user_id=?", (r["id"],))
            write_audit(
                conn,
                r["company_id"],
                None,
                "auto_lock",
                "users",
                r["id"],
                f"Tự động khóa tài khoản '{r['username']}' do hết hạn sử dụng",
            )
            tg_events.append(
                (
                    r["company_id"],
                    f"🔒 Tài khoản '{r['full_name']}' ({r['username']}) đã hết hạn và bị TỰ ĐỘNG KHÓA.",
                )
            )
        elif sec_left <= 86400 and not r["exp_notified"]:
            conn.execute("UPDATE users SET exp_notified=1 WHERE id=?", (r["id"],))
            hrs = max(1, round(sec_left / 3600))
            tg_events.append(
                (
                    r["company_id"],
                    f"⏳ Cảnh báo: Tài khoản '{r['full_name']}' ({r['username']}) sẽ hết hạn sau khoảng {hrs} giờ.",
                )
            )
    # Enforce company-level subscription expiration
    co_rows = conn.execute(
        "SELECT id, code, name, expires_at FROM companies WHERE active=1 AND auto_lock=1 AND expires_at!=''"
    ).fetchall()
    for co in co_rows:
        exp = parse_iso(co["expires_at"])
        if exp and exp <= now:
            conn.execute("UPDATE companies SET active=0, locked_reason='expired' WHERE id=?", (co["id"],))
            conn.execute("DELETE FROM sessions WHERE company_id=?", (co["id"],))
            tg_events.append(
                (co["id"], f"🔒 Gói sử dụng của công ty '{co['name']}' đã hết hạn và bị tạm khóa.")
            )
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (fmt_iso(now),))
    return tg_events


def _expiration_worker() -> None:
    while True:
        time.sleep(30)
        try:
            with _db_lock, closing(get_conn()) as conn:
                events = enforce_expirations(conn)
                conn.commit()
                conn.close()
            for cid, msg in events:
                notify_company_telegram(cid, "director", msg)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------
app = FastAPI(title="VG7 Multi-Tenant", docs_url=None, redoc_url=None)


@app.middleware("http")
async def security_and_limits_middleware(request: Request, call_next):
    # SEC-15: body size limit
    cl = request.headers.get("content-length")
    if cl:
        try:
            if int(cl) > MAX_BODY_BYTES:
                return Response(
                    json.dumps({"detail": "Payload quá lớn"}),
                    status_code=413,
                    media_type="application/json",
                )
        except ValueError:
            return JSONResponse({"detail": "Độ dài không hợp lệ."}, 400)
    # SEC-20: reject non-JSON body on state-changing API calls
    if request.url.path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH"):
        ct = (request.headers.get("content-type") or "").lower()
        if cl and int(cl or 0) > 0 and "application/json" not in ct and "multipart/form-data" not in ct:
            return Response(
                json.dumps({"detail": "Chỉ chấp nhận Content-Type: application/json"}),
                status_code=415,
                media_type="application/json",
            )
    resp = await call_next(request)
    # SEC-14: security headers
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=()")
    if COOKIE_SECURE:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    with _db_lock, closing(get_conn()) as conn:
        enforce_expirations(conn)
        conn.commit()
        conn.close()
    threading.Thread(target=_expiration_worker, daemon=True).start()


# ---------------------------------------------------------------------------
# Auth & strict RBAC dependencies
# ---------------------------------------------------------------------------
def get_perms(role: str) -> dict[str, str]:
    return dict(PERMS_BY_ROLE.get(role, {}))


def get_current_user(request: Request) -> dict[str, Any]:
    tok = request.cookies.get(SESSION_COOKIE, "").strip()
    if not tok:
        raise HTTPException(status_code=401, detail="Chưa đăng nhập")
    with _db_lock, closing(get_conn()) as conn:
        events = []
        row = conn.execute(
            """SELECT u.*, c.code company_code, c.name company_name, c.active company_active
               FROM sessions s
               JOIN users u ON u.id = s.user_id
               JOIN companies c ON c.id = u.company_id
               WHERE s.token = ? AND s.expires_at > ? AND s.company_id=u.company_id
               AND (u.is_super=1 OR c.auto_lock=0 OR c.expires_at='' OR c.expires_at>strftime('%Y-%m-%dT%H:%M:%SZ','now'))
               AND (u.role='director' OR u.auto_lock=0 OR u.expires_at='' OR u.expires_at>strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
            (_tok_hash(tok), fmt_iso(now_utc())),
        ).fetchone()
        conn.close()
    for cid, msg in events:
        notify_company_telegram(cid, "director", msg)
    if not row:
        raise HTTPException(status_code=401, detail="Phiên đăng nhập đã hết hạn")
    if not row["is_super"] and not row["company_active"]:
        raise HTTPException(status_code=403, detail="Tài khoản công ty đang tạm khóa.")
    if not row["active"]:
        reason = (
            "Tài khoản đã hết hạn sử dụng và bị tự động khóa."
            if row["locked_reason"] == "expired"
            else "Tài khoản đã bị khóa bởi quản trị viên."
        )
        raise HTTPException(status_code=401, detail=reason)
    return serialize_user(row)


def require_perm(user: dict[str, Any], module: str, write: bool = False) -> None:
    perms = get_perms(user["role"])
    p = perms.get(module, "-")
    if p == "-" or not p:
        raise HTTPException(status_code=403, detail=f"Bạn không có quyền xem mục '{module}'.")
    if write and p != "rw":
        raise HTTPException(
            status_code=403, detail=f"Bạn chỉ có quyền xem, không được chỉnh sửa mục '{module}'."
        )


# ---------------------------------------------------------------------------
# Setup / Multi-Company Registration / Auth
# ---------------------------------------------------------------------------
async def payload_json(request):
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(400, "Yêu cầu JSON không hợp lệ.")
    if "/telegram/webhook/" not in request.url.path and any(
        isinstance(v, (dict, list)) and k != "items" for k, v in data.items()
    ):
        raise HTTPException(400, "Dữ liệu cần là một đối tượng JSON.")
    return data


async def invalid_data(request, exc):
    return JSONResponse({"detail": "Dữ liệu thiếu, sai định dạng hoặc vượt giới hạn."}, 400)


for error in (ValueError, OverflowError, TypeError, KeyError, sqlite3.DataError):
    app.add_exception_handler(error, invalid_data)


@app.exception_handler(sqlite3.IntegrityError)
async def conflict(request, exc):
    return JSONResponse({"detail": "Bản ghi trùng hoặc vi phạm ràng buộc."}, 409)


def check_refs(conn, cid, data, required=()):
    if not isinstance(data, dict):
        raise HTTPException(400, "Dòng dữ liệu không hợp lệ.")
    if any(isinstance(v, (dict, list)) for k, v in data.items() if k != "items"):
        raise HTTPException(400, "Dữ liệu tham chiếu không hợp lệ.")
    for key in OWNED_TABLES.keys() & (data.keys() | set(required)):
        data[key] = assert_owned(conn, cid, key, data.get(key))
        if key in required and not data[key]:
            raise HTTPException(400, "Thiếu " + key)


def record(conn, cid, table, rid):
    row = conn.execute(f"SELECT * FROM {table} WHERE id=? AND company_id=?", (rid, cid)).fetchone()
    if not row:
        raise HTTPException(404, "Không tìm thấy bản ghi.")
    return row


def validate_entity(conn, cid, name, data, rid=0):
    check_refs(conn, cid, data)
    mandatory = {
        "users": "username",
        "categories": "name",
        "items": "name",
        "warehouses": "name",
        "abbrs": "code",
        "alerts": "title",
    }.get(name)
    if mandatory and (not rid or mandatory in data) and not str(data.get(mandatory) or "").strip():
        raise HTTPException(400, "Thiếu " + mandatory)
    if name == "users":
        if data.get("role", "staff") not in VALID_ROLES:
            raise HTTPException(400, "Vai trò không hợp lệ.")
        if (
            "username" in data
            and conn.execute(
                "SELECT 1 FROM users WHERE company_id=? AND lower(username)=lower(?) AND id<>?",
                (cid, data["username"].strip(), rid),
            ).fetchone()
        ):
            raise HTTPException(409, "Tên đăng nhập đã tồn tại.")
    if name == "items":
        if "min_stock" in data:
            data["min_stock"] = int(str(data["min_stock"] or 0))
            if data["min_stock"] < 0:
                raise HTTPException(400, "Định mức phải không âm.")
        if "code" in data:
            data["code"] = str(data["code"] or "").strip()
            if rid and not data["code"]:
                raise HTTPException(400, "Không được xóa mã thiết bị.")
            if (
                data["code"]
                and conn.execute(
                    "SELECT 1 FROM items WHERE company_id=? AND lower(trim(code))=lower(?) AND id<>?",
                    (cid, data["code"], rid),
                ).fetchone()
            ):
                raise HTTPException(409, "Trùng mã thiết bị.")


def prevent_orphans(conn, cid, table, rid):
    for field, parent in OWNED_TABLES.items():
        if parent != table:
            continue
        for (child,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ):
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{child}")')}
            if {field, "company_id"} <= cols and conn.execute(
                f'SELECT 1 FROM "{child}" WHERE company_id=? AND {field}=? LIMIT 1', (cid, rid)
            ).fetchone():
                raise HTTPException(409, "Bản ghi đang được sử dụng. Hãy ngừng sử dụng thay vì xóa.")


@app.get("/api/health")
def api_health():
    return {"ok": True, "version": "VG7"}


@app.get("/api/setup-status")
def api_setup_status():
    with _db_lock, closing(get_conn()) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
    return {"needs_setup": cnt == 0}


@app.post("/api/setup")
async def api_setup_owner(request: Request, response: Response):
    body = await payload_json(request)
    company_name = str(body.get("company_name", "")).strip() or "VG7"
    company_code = clean_company_code(body.get("company_code", "")) or "VG7"
    username = str(body.get("username", "")).strip()
    full_name = str(body.get("full_name", "")).strip() or "Giám đốc"
    pin = str(body.get("pin", "")).strip()
    phone = str(body.get("phone", "")).strip()
    if not company_name:
        raise HTTPException(400, "Vui lòng nhập tên công ty.")
    if not company_code:
        # Auto-generate short code from company name
        slug = re.sub(r"[^A-Za-z0-9]", "", company_name.upper())[:6] or "CTY"
        company_code = f"{slug}{secrets.randbelow(90) + 10}"
    if len(username) < 3:
        raise HTTPException(400, "Tên đăng nhập tối thiểu 3 ký tự.")
    if len(pin) < 6:
        raise HTTPException(400, "Mật khẩu tối thiểu 6 ký tự.")
    if not SETUP_TOKEN and (
        not request.client
        or request.client.host not in ("127.0.0.1", "::1", "testclient")
        or request.url.hostname not in ("localhost", "127.0.0.1", "::1", "testserver")
    ):
        raise HTTPException(403, "Cần cấu hình G7_SETUP_TOKEN khi khởi tạo từ xa.")
    if SETUP_TOKEN and not hmac.compare_digest(request.headers.get("X-Setup-Token", ""), SETUP_TOKEN):
        raise HTTPException(403, "Thiếu hoặc sai mã khởi tạo.")
    with _db_lock, closing(get_conn()) as conn:
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            conn.close()
            raise HTTPException(
                403, "Hệ thống đã được khởi tạo. Liên hệ Admin chủ phần mềm để cấp tài khoản công ty."
            )
        try:
            c_cur = conn.execute(
                "INSERT INTO companies(code, name, phone, active, created_at) VALUES(?,?,?,1,?)",
                (company_code, company_name, phone, fmt_dt()),
            )
            cid = c_cur.lastrowid
        except sqlite3.IntegrityError:
            conn.close()
            raise HTTPException(400, f"Mã công ty '{company_code}' đã tồn tại. Vui lòng chọn mã khác.")
        seed_company_defaults(conn, cid, company_name, phone)
        u_cur = conn.execute(
            "INSERT INTO users(company_id, username, full_name, role, phone, pin, active, created_at, duration_days, expires_at, auto_lock, is_super) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (cid, username, full_name, "director", phone, hash_pin(pin), 1, fmt_dt(), 0, "", 0),
        )
        uid = u_cur.lastrowid
        tok = secrets.token_urlsafe(32)
        exp = fmt_iso(now_utc() + timedelta(days=SESSION_TTL_DAYS))
        ua = request.headers.get("user-agent", "")[:120]
        conn.execute(
            "INSERT INTO sessions(token, user_id, company_id, expires_at, device_info) VALUES(?,?,?,?,?)",
            (_tok_hash(tok), uid, cid, exp, ua),
        )
        write_audit(
            conn,
            cid,
            {"id": uid, "username": username, "full_name": full_name},
            "register_company",
            "companies",
            cid,
            f"Đăng ký công ty {company_name} ({company_code})",
        )
        conn.commit()
        conn.close()
    response.set_cookie(
        SESSION_COOKIE,
        tok,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="strict",
        max_age=SESSION_TTL_DAYS * 86400,
        path="/",
    )
    return {"ok": True, "company_code": company_code, "company_name": company_name}


@app.post("/api/login")
async def api_login(request: Request, response: Response):
    body = await payload_json(request)
    company_code = clean_company_code(body.get("company_code", ""))
    username = str(body.get("username", "")).strip()
    pin = str(body.get("pin", "")).strip()
    if not username or not pin:
        raise HTTPException(400, "Vui lòng nhập tên đăng nhập và mật khẩu.")
    with _db_lock, closing(get_conn()) as conn:
        events = enforce_expirations(conn)
        conn.commit()
        if company_code:
            rows = conn.execute(
                """SELECT u.*, c.code company_code, c.name company_name, c.active company_active
                   FROM users u JOIN companies c ON c.id=u.company_id
                   WHERE upper(c.code)=? AND lower(u.username)=lower(?)""",
                (company_code, username),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT u.*, c.code company_code, c.name company_name, c.active company_active
                   FROM users u JOIN companies c ON c.id=u.company_id
                   WHERE lower(u.username)=lower(?)""",
                (username,),
            ).fetchall()
        if len(rows) > 1:
            conn.close()
            raise HTTPException(
                400, "Có nhiều công ty cùng dùng tên đăng nhập này. Vui lòng nhập thêm Mã công ty."
            )
        ip = request.client.host if request.client else "?"
        acct_key = f"acct:{company_code}:{username.lower()}"
        ip_key = f"ip:{ip}"
        if _too_many_fails(ip_key, 25, 900) or _too_many_fails(acct_key, 5, 900):
            conn.close()
            raise HTTPException(429, "Đăng nhập sai quá nhiều lần. Vui lòng thử lại sau 15 phút.")
        row = rows[0] if rows else None
        conn.close()
    # Run PBKDF2 outside _db_lock with constant-time dummy hash
    ok_pw = await run_in_threadpool(verify_pin, pin, row["pin"] if row else _DUMMY_PIN_HASH)
    if not row or not ok_pw:
        _record_fail(ip_key)
        _record_fail(acct_key)
        raise HTTPException(401, "Sai mã công ty, tên đăng nhập hoặc mật khẩu.")
    _FAILS.pop(acct_key, None)
    with _db_lock, closing(get_conn()) as conn:
        fresh = conn.execute(
            "SELECT u.*, c.code company_code, c.name company_name, c.active company_active FROM users u JOIN companies c ON c.id=u.company_id WHERE u.id=?",
            (row["id"],),
        ).fetchone()
        if not fresh or fresh["pin"] != row["pin"]:
            raise HTTPException(401, "Thông tin đăng nhập đã thay đổi.")
        row = fresh
        if not row["is_super"] and not row["company_active"]:
            conn.close()
            raise HTTPException(
                403,
                "Gói sử dụng của công ty đã hết hạn hoặc bị tạm khóa. Vui lòng liên hệ Admin chủ phần mềm để gia hạn.",
            )
        if not row["active"]:
            conn.close()
            raise HTTPException(403, "Tài khoản đã bị khóa. Liên hệ Admin để mở khóa.")
        # Device binding / virtual IMEI check (skip only for owner is_super=1)
        device_id = str(body.get("device_id", "")).strip()[:128]
        device_name = str(body.get("device_name", "")).strip()[:120]
        device_key = str(body.get("device_key", "")).strip().upper()
        if not row["is_super"]:
            if not device_id:
                conn.close()
                return Response(
                    content=json.dumps(
                        {
                            "error": "Thiếu định danh thiết bị. Vui lòng đăng nhập từ ứng dụng VG7.",
                            "require_device_key": True,
                        },
                        ensure_ascii=False,
                    ),
                    status_code=403,
                    media_type="application/json",
                )
            bound = str(row["bound_device_id"] or "").strip()
            if not bound:
                conn.execute(
                    "UPDATE users SET bound_device_id=?, bound_device_name=?, bound_at=? WHERE id=?",
                    (device_id, device_name, fmt_dt(), row["id"]),
                )
            elif bound != device_id:
                if not device_key:
                    conn.close()
                    return Response(
                        content=json.dumps(
                            {
                                "error": "Tài khoản này đang gắn với 1 thiết bị khác. Vui lòng nhập Key kích hoạt do Admin chủ phần mềm cấp để chuyển sang thiết bị này.",
                                "require_device_key": True,
                            },
                            ensure_ascii=False,
                        ),
                        status_code=403,
                        media_type="application/json",
                    )
                krow = conn.execute(
                    "SELECT * FROM device_keys WHERE upper(key_code)=? AND used=0 AND (user_id=0 OR user_id=?) AND (company_id=0 OR company_id=?)",
                    (device_key, row["id"], row["company_id"]),
                ).fetchone()
                if not krow:
                    conn.close()
                    return Response(
                        content=json.dumps(
                            {
                                "error": "Key kích hoạt không hợp lệ hoặc đã được sử dụng.",
                                "require_device_key": True,
                            },
                            ensure_ascii=False,
                        ),
                        status_code=403,
                        media_type="application/json",
                    )
                conn.execute(
                    "UPDATE device_keys SET used=1, used_at=?, used_device_id=? WHERE id=?",
                    (fmt_dt(), device_id, krow["id"]),
                )
                conn.execute(
                    "UPDATE users SET bound_device_id=?, bound_device_name=?, bound_at=? WHERE id=?",
                    (device_id, device_name, fmt_dt(), row["id"]),
                )
                write_audit(
                    conn,
                    row["company_id"],
                    dict(row),
                    "device_switch",
                    "users",
                    row["id"],
                    "Đổi thiết bị bằng mã kích hoạt",
                )
            if bound != device_id:
                conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
                conn.execute("DELETE FROM device_keys WHERE user_id=? AND used=0", (row["id"],))
        tok = secrets.token_urlsafe(32)
        exp = fmt_iso(now_utc() + timedelta(days=SESSION_TTL_DAYS))
        ua = request.headers.get("user-agent", "")[:120]
        conn.execute(
            "INSERT INTO sessions(token, user_id, company_id, expires_at, device_info) VALUES(?,?,?,?,?)",
            (_tok_hash(tok), row["id"], row["company_id"], exp, ua),
        )
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (fmt_dt(), row["id"]))
        write_audit(
            conn,
            row["company_id"],
            dict(row),
            "login",
            "users",
            row["id"],
            f"Đăng nhập từ thiết bị: {ua[:60]}",
        )
        conn.commit()
        u = serialize_user(
            dict(row) | dict(conn.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone())
        )
        conn.close()
    for cid, msg in events:
        notify_company_telegram(cid, "director", msg)
    response.set_cookie(
        SESSION_COOKIE,
        tok,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="strict",
        max_age=SESSION_TTL_DAYS * 86400,
        path="/",
    )
    return {"ok": True, "user": u}


@app.post("/api/logout")
def api_logout(request: Request, response: Response):
    tok = request.cookies.get(SESSION_COOKIE, "").strip()
    if tok:
        with _db_lock, closing(get_conn()) as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (_tok_hash(tok),))
            conn.commit()
            conn.close()
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Meta & Lookups (STRICT company_id isolation)
# ---------------------------------------------------------------------------
@app.get("/api/meta")
def api_meta(user: dict = Depends(get_current_user)):
    perms = get_perms(user["role"])
    allowed_modules = [m for m in MODULES if perms.get(m["key"], "-") != "-"]
    allowed_entities = [e for e in ENTITIES if perms.get(e["module"], "-") != "-"]
    return {
        "user": user,
        "company": {"id": user["company_id"], "code": user["company_code"], "name": user["company_name"]},
        "is_super": bool(user.get("is_super")),
        "perms": perms,
        "modules": allowed_modules,
        "entities": allowed_entities,
        "roles": ROLES,
    }


@app.get("/api/lookups")
def api_lookups(user: dict = Depends(get_current_user)):
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        items = rows_to_list(
            conn.execute(
                "SELECT id, code, name, abbr, category_id, unit, kind, min_stock, active FROM items WHERE company_id=? ORDER BY name",
                (cid,),
            ).fetchall()
        )
        warehouses = rows_to_list(
            conn.execute(
                "SELECT id, code, name, address, keeper_id, active FROM warehouses WHERE company_id=? ORDER BY name",
                (cid,),
            ).fetchall()
        )
        users = rows_to_list(
            conn.execute(
                "SELECT id, username, full_name, role, active FROM users WHERE company_id=? ORDER BY full_name, username",
                (cid,),
            ).fetchall()
        )
        categories = rows_to_list(
            conn.execute(
                "SELECT id, code, name, kind FROM categories WHERE company_id=? ORDER BY name", (cid,)
            ).fetchall()
        )
        shows = rows_to_list(
            conn.execute(
                "SELECT id, code, title, customer, status, start_at FROM shows WHERE company_id=? ORDER BY id DESC LIMIT 100",
                (cid,),
            ).fetchall()
        )
        _can_settings = get_perms(user["role"]).get("settings") in ("r", "rw")
        settings = {
            r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM settings WHERE company_id=?", (cid,)).fetchall()
            if _can_settings or r["key"] in PUBLIC_SETTING_KEYS
        }
        conn.close()
    return {
        "items": items,
        "warehouses": warehouses,
        "users": users,
        "categories": categories,
        "shows": shows,
        "settings": settings,
    }


# ---------------------------------------------------------------------------
# Dashboard (STRICT company_id isolation)
# ---------------------------------------------------------------------------
@app.get("/api/dashboard")
def api_dashboard(user: dict = Depends(get_current_user)):
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        items_cnt = conn.execute(
            "SELECT COUNT(*) FROM items WHERE company_id=? AND active=1", (cid,)
        ).fetchone()[0]
        sums = conn.execute(
            "SELECT COALESCE(SUM(qty_total),0) t, COALESCE(SUM(qty_avail),0) a, COALESCE(SUM(qty_out),0) o, COALESCE(SUM(qty_broken),0) b FROM stock WHERE company_id=?",
            (cid,),
        ).fetchone()
        alerts_cnt = conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE company_id=? AND status='open'", (cid,)
        ).fetchone()[0]
        open_shows = conn.execute(
            "SELECT COUNT(*) FROM shows WHERE company_id=? AND status NOT IN ('returned','cancelled')",
            (cid,),
        ).fetchone()[0]
        open_repairs = conn.execute(
            "SELECT COUNT(*) FROM repairs WHERE company_id=? AND status NOT IN ('verified','unrepairable')",
            (cid,),
        ).fetchone()[0]
        pending_purchases = conn.execute(
            "SELECT COUNT(*) FROM purchases WHERE company_id=? AND status NOT IN ('received','rejected')",
            (cid,),
        ).fetchone()[0]
        upcoming = rows_to_list(
            conn.execute(
                """SELECT s.*, COALESCE(u.full_name, u.username, '') owner_name,
               (SELECT COUNT(*) FROM show_items si WHERE si.show_id=s.id AND si.company_id=?) item_count
               FROM shows s LEFT JOIN users u ON u.id=s.owner_id AND u.company_id=?
               WHERE s.company_id=? AND s.status NOT IN ('returned','cancelled')
               ORDER BY s.start_at ASC, s.id DESC LIMIT 8""",
                (cid, cid, cid),
            ).fetchall()
        )
        alerts = rows_to_list(
            conn.execute(
                "SELECT * FROM alerts WHERE company_id=? AND status='open' ORDER BY id DESC LIMIT 8", (cid,)
            ).fetchall()
        )
        warehouses = rows_to_list(
            conn.execute(
                """SELECT w.id, w.name, COALESCE(SUM(st.qty_total),0) total, COALESCE(SUM(st.qty_avail),0) avail
               FROM warehouses w LEFT JOIN stock st ON st.warehouse_id=w.id AND st.company_id=?
               WHERE w.company_id=? GROUP BY w.id ORDER BY w.name""",
                (cid, cid),
            ).fetchall()
        )
        out_now = rows_to_list(
            conn.execute(
                """SELECT i.name item_name, w.name warehouse_name, st.qty_out
               FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id
               WHERE st.company_id=? AND st.qty_out > 0 ORDER BY st.qty_out DESC LIMIT 10""",
                (cid,),
            ).fetchall()
        )
        repairs = rows_to_list(
            conn.execute(
                """SELECT r.code,r.status,r.id,r.qty,r.description,i.name item_name FROM repairs r LEFT JOIN items i ON i.id=r.item_id AND i.company_id=r.company_id
               WHERE r.company_id=? AND r.status NOT IN ('verified','unrepairable') ORDER BY r.id DESC LIMIT 8""",
                (cid,),
            ).fetchall()
        )
        conn.close()
    return {
        "kpi": {
            "items": items_cnt,
            "total": sums["t"],
            "avail": sums["a"],
            "out": sums["o"],
            "broken": sums["b"],
            "alerts": alerts_cnt,
            "open_shows": open_shows,
            "open_repairs": open_repairs,
            "pending_purchases": pending_purchases,
        },
        "upcoming": upcoming,
        "alerts": alerts,
        "warehouses": warehouses,
        "out_now": out_now,
        "repairs": repairs,
    }


# ---------------------------------------------------------------------------
# Generic Entity CRUD Engine (STRICT company_id isolation)
# ---------------------------------------------------------------------------
@app.get("/api/e/{ent_name}")
def api_entity_list(
    ent_name: str,
    q: str = "",
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    user: dict = Depends(get_current_user),
):
    ent = ENTITY_MAP.get(ent_name)
    if not ent:
        raise HTTPException(404, f"Không tìm thấy bảng {ent_name}")
    require_perm(user, ent["module"], write=False)
    cid = user["company_id"]
    allowed_cols = [f["name"] for f in ent.get("fields", [])]
    with _db_lock, closing(get_conn()) as conn:
        where = " WHERE company_id=?"
        params: list[Any] = [cid]
        if q.strip():
            like = f"%{q.strip()}%"
            search_cols = [c for c in allowed_cols if c not in ("pin",)]
            if search_cols:
                where += " AND (" + " OR ".join([f"CAST({c} AS TEXT) LIKE ?" for c in search_cols]) + ")"
                params.extend([like] * len(search_cols))
        total = conn.execute(f"SELECT COUNT(*) FROM {ent_name}{where}", params).fetchone()[0]
        offset = (page - 1) * size
        rows = conn.execute(
            f"SELECT * FROM {ent_name}{where} ORDER BY id DESC LIMIT ? OFFSET ?", params + [size, offset]
        ).fetchall()
        conn.close()
    out_rows = [serialize_user(r) for r in rows] if ent_name == "users" else rows_to_list(rows)
    return {"rows": out_rows, "total": total, "page": page, "pages": max(1, (total + size - 1) // size)}


@app.post("/api/e/{ent_name}")
async def api_entity_create(ent_name: str, request: Request, user: dict = Depends(get_current_user)):
    ent = ENTITY_MAP.get(ent_name)
    if not ent or ent.get("noWrite"):
        raise HTTPException(404, f"Không thể thêm vào bảng {ent_name}")
    require_perm(user, ent["module"], write=True)
    cid = user["company_id"]
    body = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        validate_entity(conn, cid, ent_name, body)
        if ent_name == "users":
            username = str(body.get("username", "")).strip()
            pin = str(body.get("pin", "")).strip()
            if not username or len(pin) < 6:
                conn.close()
                raise HTTPException(400, "Vui lòng nhập tên đăng nhập và mật khẩu tối thiểu 6 ký tự.")
            role = str(body.get("role", "staff")).strip() or "staff"
            full_name = str(body.get("full_name", "")).strip() or username
            phone = str(body.get("phone", "")).strip()
            active = int(body.get("active", 1) or 0)
            duration_days = max(0, int(body.get("duration_days", 0) or 0))
            auto_lock = 1 if int(body.get("auto_lock", 1) or 0) else 0
            expires_at = (
                fmt_iso(now_utc() + timedelta(days=duration_days))
                if (role != "director" and duration_days > 0)
                else ""
            )
            try:
                cur = conn.execute(
                    """INSERT INTO users(company_id, username, full_name, role, phone, pin, active, created_at, duration_days, expires_at, auto_lock, locked_reason)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cid,
                        username,
                        full_name,
                        role,
                        phone,
                        hash_pin(pin),
                        active,
                        fmt_dt(),
                        duration_days,
                        expires_at,
                        auto_lock,
                        "",
                    ),
                )
            except sqlite3.IntegrityError:
                conn.close()
                raise HTTPException(400, f"Tên đăng nhập '{username}' đã tồn tại trong công ty bạn.")
            nid = cur.lastrowid
            write_audit(
                conn,
                cid,
                user,
                "create",
                "users",
                nid,
                f"Tạo tài khoản {username} ({role}), {duration_days} ngày",
            )
            row = conn.execute("SELECT * FROM users WHERE id=? AND company_id=?", (nid, cid)).fetchone()
            conn.commit()
            conn.close()
            notify_company_telegram(
                cid,
                "director",
                f"👤 Admin vừa tạo tài khoản mới: {full_name} ({username}) · Vai trò: {role} · Thời hạn: {duration_days or 'Vĩnh viễn'} ngày.",
            )
            return serialize_user(row)

        if ent_name == "items":
            name = str(body.get("name", "")).strip()
            if not name:
                conn.close()
                raise HTTPException(400, "Vui lòng nhập tên thiết bị / sản phẩm.")
            code = str(body.get("code", "")).strip()
            if not code:
                cnt = conn.execute("SELECT COUNT(*)+1 FROM items WHERE company_id=?", (cid,)).fetchone()[0]
                while conn.execute(
                    "SELECT 1 FROM items WHERE company_id=? AND lower(code)=?", (cid, f"vt-{cnt:03d}")
                ).fetchone():
                    cnt += 1
                code = f"VT-{cnt:03d}"
            cur = conn.execute(
                """INSERT INTO items(company_id, code, name, abbr, category_id, unit, kind, min_stock, serial_tracked, note, photo, active, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid,
                    code,
                    name,
                    str(body.get("abbr", "")).strip(),
                    int(body.get("category_id", 0) or 0),
                    str(body.get("unit", "cái")).strip() or "cái",
                    str(body.get("kind", "device")).strip() or "device",
                    int(body.get("min_stock", 0) or 0),
                    int(body.get("serial_tracked", 0) or 0),
                    str(body.get("note", "")).strip(),
                    str(body.get("photo", "")).strip(),
                    int(body.get("active", 1) if body.get("active", "") != "" else 1),
                    fmt_dt(),
                ),
            )
            nid = cur.lastrowid
            write_audit(conn, cid, user, "create", "items", nid, f"Thêm sản phẩm {code} - {name}")
            row = dict(
                conn.execute("SELECT * FROM items WHERE id=? AND company_id=?", (nid, cid)).fetchone()
            )
            conn.commit()
            conn.close()
            return row

        fields = [f["name"] for f in ent.get("fields", []) if f["name"] in body and f["name"] != "id"]
        vals = []
        for f in fields:
            fd = next((x for x in ent["fields"] if x["name"] == f), {})
            v = body[f]
            if fd.get("type") in ("num", "money", "bool", "ref"):
                v = int(float(v)) if v not in ("", None) else 0
            vals.append(v)
        if not fields:
            raise HTTPException(400, "Thiếu dữ liệu.")
        cols_sql = "company_id," + ",".join(fields)
        ph_sql = "?," + ",".join(["?"] * len(fields))
        cur = conn.execute(f"INSERT INTO {ent_name}({cols_sql}) VALUES({ph_sql})", [cid] + vals)
        nid = cur.lastrowid
        write_audit(conn, cid, user, "create", ent_name, nid, f"Thêm mới {ent_name} #{nid}")
        row = dict(
            conn.execute(f"SELECT * FROM {ent_name} WHERE id=? AND company_id=?", (nid, cid)).fetchone()
        )
        conn.commit()
        conn.close()
        return row


@app.put("/api/e/{ent_name}")
@app.put("/api/e/{ent_name}/{item_id}")
async def api_entity_update(
    ent_name: str, request: Request, item_id: Optional[int] = None, user: dict = Depends(get_current_user)
):
    ent = ENTITY_MAP.get(ent_name)
    if not ent or ent.get("noWrite"):
        raise HTTPException(404, f"Không thể cập nhật bảng {ent_name}")
    require_perm(user, ent["module"], write=True)
    cid = user["company_id"]
    body = await payload_json(request)
    rid = int(item_id or body.get("id") or 0)
    if not rid:
        raise HTTPException(400, "Thiếu ID bản ghi.")
    with _db_lock, closing(get_conn()) as conn:
        validate_entity(conn, cid, ent_name, body, rid)
        old = conn.execute(f"SELECT * FROM {ent_name} WHERE id=? AND company_id=?", (rid, cid)).fetchone()
        if not old:
            conn.close()
            raise HTTPException(404, "Không tìm thấy bản ghi trong công ty bạn.")
        if ent_name == "users":
            updates: dict[str, Any] = {}
            for k in ("username", "full_name", "role", "phone"):
                if k in body:
                    updates[k] = str(body[k]).strip()
            if "active" in body:
                updates["active"] = 1 if int(body["active"] or 0) else 0
                if updates["active"] == 1:
                    updates["locked_reason"] = ""
            if "auto_lock" in body:
                updates["auto_lock"] = 1 if int(body["auto_lock"] or 0) else 0
            guard_target_user(old, user)
            if "role" in updates and str(updates["role"]) not in VALID_ROLES:
                conn.close()
                raise HTTPException(400, "Vai trò không hợp lệ.")
            if body.get("pin"):
                new_pin = str(body["pin"]).strip()
                if len(new_pin) < 6:
                    conn.close()
                    raise HTTPException(400, "Mật khẩu mới phải từ 6 ký tự trở lên.")
                updates["pin"] = hash_pin(new_pin)
            if rid == user["id"] and (
                updates.get("active") == 0 or updates.get("role", old["role"]) != old["role"]
            ):
                raise HTTPException(400, "Không thể tự khóa hoặc tự đổi quyền.")
            if updates.get("role") == "director":
                updates.update(expires_at="", duration_days=0, auto_lock=0)
            if "duration_days" in body:
                days = max(0, int(body.get("duration_days") or 0))
                updates["duration_days"] = days
                updates["exp_notified"] = 0
                eff_role = updates.get("role", old["role"])
                updates["expires_at"] = (
                    ""
                    if (eff_role == "director" or days == 0)
                    else fmt_iso(now_utc() + timedelta(days=days))
                )
            if updates:
                set_sql = ",".join([f"{k}=?" for k in updates.keys()])
                conn.execute(
                    f"UPDATE users SET {set_sql} WHERE id=? AND company_id=?",
                    list(updates.values()) + [rid, cid],
                )
            if (
                updates.get("active") == 0
                or "pin" in updates
                or updates.get("role", old["role"]) != old["role"]
            ):
                conn.execute("DELETE FROM sessions WHERE user_id=? AND company_id=?", (rid, cid))
            write_audit(conn, cid, user, "update", "users", rid, f"Cập nhật tài khoản {old['username']}")
            row = conn.execute("SELECT * FROM users WHERE id=? AND company_id=?", (rid, cid)).fetchone()
            conn.commit()
            conn.close()
            return serialize_user(row)
        if ent_name == "alerts" and "status" in body:
            resolved_at = fmt_dt() if body["status"] == "resolved" else ""
            conn.execute(
                "UPDATE alerts SET status=?, resolved_at=? WHERE id=? AND company_id=?",
                (body["status"], resolved_at, rid, cid),
            )
            row = dict(
                conn.execute("SELECT * FROM alerts WHERE id=? AND company_id=?", (rid, cid)).fetchone()
            )
            conn.commit()
            conn.close()
            return row
        fields = [f["name"] for f in ent.get("fields", []) if f["name"] in body and f["name"] != "id"]
        if fields:
            vals = []
            for f in fields:
                fd = next((x for x in ent["fields"] if x["name"] == f), {})
                v = body[f]
                if fd.get("type") in ("num", "money", "bool", "ref"):
                    v = int(float(v)) if v not in ("", None) else 0
                vals.append(v)
            set_sql = ",".join([f"{f}=?" for f in fields])
            conn.execute(f"UPDATE {ent_name} SET {set_sql} WHERE id=? AND company_id=?", vals + [rid, cid])
            write_audit(conn, cid, user, "update", ent_name, rid, f"Cập nhật {ent_name} #{rid}")
        row = dict(
            conn.execute(f"SELECT * FROM {ent_name} WHERE id=? AND company_id=?", (rid, cid)).fetchone()
        )
        conn.commit()
        conn.close()
        return row


@app.delete("/api/e/{ent_name}/{item_id}")
def api_entity_delete(ent_name: str, item_id: int, user: dict = Depends(get_current_user)):
    ent = ENTITY_MAP.get(ent_name)
    if not ent or ent.get("noDel") or ent.get("noWrite"):
        raise HTTPException(404, f"Không thể xoá từ bảng {ent_name}")
    require_perm(user, ent["module"], write=True)
    cid = user["company_id"]
    if ent_name == "users" and item_id == user["id"]:
        raise HTTPException(400, "Bạn không thể tự xoá chính tài khoản đang đăng nhập.")
    with _db_lock, closing(get_conn()) as conn:
        prevent_orphans(conn, cid, ent_name, item_id)
        if ent_name == "users":
            _old_u = conn.execute(
                "SELECT * FROM users WHERE id=? AND company_id=?", (item_id, cid)
            ).fetchone()
            guard_target_user(_old_u, user)
        _dcur = conn.execute(f"DELETE FROM {ent_name} WHERE id=? AND company_id=?", (item_id, cid))
        if _dcur.rowcount == 0:
            conn.close()
            raise HTTPException(404, "Không tìm thấy bản ghi.")
        if ent_name == "users":
            conn.execute("DELETE FROM sessions WHERE user_id=? AND company_id=?", (item_id, cid))
        write_audit(conn, cid, user, "delete", ent_name, item_id, f"Xoá {ent_name} #{item_id}")
        conn.commit()
        conn.close()
    return {"ok": True}


# ---------------------------------------------------------------------------
# User Extend / Lock (company-scoped + Telegram alert)
# ---------------------------------------------------------------------------
@app.post("/api/users/{user_id}/extend")
async def api_user_extend(user_id: int, request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "users", write=True)
    cid = user["company_id"]
    body = await payload_json(request)
    days = int(body.get("days", 30) or 0)
    with _db_lock, closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM users WHERE id=? AND company_id=?", (user_id, cid)).fetchone()
        if not row:
            conn.close()
            raise HTTPException(404, "Không tìm thấy tài khoản trong công ty bạn.")
        if days < 0:
            raise HTTPException(400, "Số ngày phải không âm.")
        guard_target_user(row, user)
        if days == 0:
            conn.execute(
                "UPDATE users SET duration_days=0, expires_at='', active=1, locked_reason='', exp_notified=0 WHERE id=? AND company_id=?",
                (user_id, cid),
            )
            msg = f"Chuyển tài khoản '{row['username']}' sang không giới hạn thời hạn."
        else:
            cur_exp = parse_iso(row["expires_at"]) if row["expires_at"] else None
            base = cur_exp if (cur_exp and cur_exp > now_utc()) else now_utc()
            new_exp = fmt_iso(base + timedelta(days=days))
            new_days = (
                max(0, int(row["duration_days"] or 0)) + days if (cur_exp and cur_exp > now_utc()) else days
            )
            conn.execute(
                "UPDATE users SET duration_days=?, expires_at=?, active=1, locked_reason='', auto_lock=1, exp_notified=0 WHERE id=? AND company_id=?",
                (new_days, new_exp, user_id, cid),
            )
            msg = f"Gia hạn tài khoản '{row['username']}' thêm {days} ngày (hết hạn: {new_exp})."
        write_audit(conn, cid, user, "extend_user", "users", user_id, msg)
        updated = serialize_user(
            conn.execute("SELECT * FROM users WHERE id=? AND company_id=?", (user_id, cid)).fetchone()
        )
        conn.commit()
        conn.close()
    notify_company_telegram(cid, "director", f"⏱ {msg}")
    return updated


@app.post("/api/users/{user_id}/toggle-lock")
async def api_user_toggle_lock(user_id: int, user: dict = Depends(get_current_user)):
    require_perm(user, "users", write=True)
    cid = user["company_id"]
    if user_id == user["id"]:
        raise HTTPException(400, "Không thể tự khóa tài khoản đang đăng nhập.")
    with _db_lock, closing(get_conn()) as conn:
        row = conn.execute("SELECT * FROM users WHERE id=? AND company_id=?", (user_id, cid)).fetchone()
        if not row:
            conn.close()
            raise HTTPException(404, "Không tìm thấy tài khoản trong công ty bạn.")
        guard_target_user(row, user)
        new_active = 0 if row["active"] else 1
        if new_active == 1 and row["expires_at"]:
            exp = parse_iso(row["expires_at"])
            if exp and exp <= now_utc():
                conn.execute(
                    "UPDATE users SET active=1, locked_reason='', expires_at=?, duration_days=1, exp_notified=0 WHERE id=? AND company_id=?",
                    (fmt_iso(now_utc() + timedelta(days=1)), user_id, cid),
                )
            else:
                conn.execute(
                    "UPDATE users SET active=1, locked_reason='' WHERE id=? AND company_id=?",
                    (user_id, cid),
                )
        else:
            conn.execute(
                "UPDATE users SET active=?, locked_reason=? WHERE id=? AND company_id=?",
                (new_active, "manual" if new_active == 0 else "", user_id, cid),
            )
            if new_active == 0:
                conn.execute("DELETE FROM sessions WHERE user_id=? AND company_id=?", (user_id, cid))
        detail = f"{'Mở khóa' if new_active else 'Khóa'} tài khoản {row['username']}"
        write_audit(conn, cid, user, "toggle_lock", "users", user_id, detail)
        updated = serialize_user(
            conn.execute("SELECT * FROM users WHERE id=? AND company_id=?", (user_id, cid)).fetchone()
        )
        conn.commit()
        conn.close()
    notify_company_telegram(cid, "director", f"{'🔓' if new_active else '🔒'} {detail}.")
    return updated


# ---------------------------------------------------------------------------
# QR Code & Company-scoped Lookup
# ---------------------------------------------------------------------------
@app.get("/api/qr")
def api_qr(text: str = Query(..., min_length=1, max_length=500)):
    if HAS_QRCODE:
        qr = qrcode.QRCode(
            version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2
        )
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#0b1526", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return StreamingResponse(
            buf, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"}
        )
    raise HTTPException(501, "Chưa cài thư viện qrcode trên máy chủ.")


@app.get("/api/qr/lookup/{code:path}")
def api_qr_lookup(code: str, user: dict = Depends(get_current_user)):
    cid = user["company_id"]
    c = code.strip()
    if c.startswith("G7:ITEM:"):
        c = c.replace("G7:ITEM:", "", 1).strip()
    if not c:
        raise HTTPException(400, "Mã trống.")
    with _db_lock, closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT * FROM items WHERE company_id=? AND (lower(code)=lower(?) OR lower(abbr)=lower(?) OR CAST(id AS TEXT)=?) ORDER BY lower(code)=lower(?) DESC, id LIMIT 1",
            (cid, c, c, c, c),
        ).fetchone()
        if not row:
            conn.close()
            raise HTTPException(404, f"Không tìm thấy sản phẩm mã '{c}' trong công ty của bạn.")
        st = rows_to_list(
            conn.execute(
                "SELECT st.*, w.name warehouse_name FROM stock st LEFT JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id WHERE st.company_id=? AND st.item_id=?",
                (cid, row["id"]),
            ).fetchall()
        )
        conn.close()
    return {"item": dict(row), "stock": st}


# ---------------------------------------------------------------------------
# Stock & Item History (STRICT company_id)
# ---------------------------------------------------------------------------
@app.get("/api/stock")
def api_stock(warehouse_id: Optional[int] = None, user: dict = Depends(get_current_user)):
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        if warehouse_id:
            rows = conn.execute(
                """SELECT st.*, i.code, i.name item_name, i.abbr, i.unit, i.min_stock, w.name warehouse_name
                   FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id
                   WHERE st.company_id=? AND st.warehouse_id=? ORDER BY i.name""",
                (cid, warehouse_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT st.*, i.code, i.name item_name, i.abbr, i.unit, i.min_stock, w.name warehouse_name
                   FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id
                   WHERE st.company_id=? ORDER BY i.name, w.name""",
                (cid,),
            ).fetchall()
        conn.close()
    return rows_to_list(rows)


@app.get("/api/items/{item_id}/history")
def api_item_history(item_id: int, user: dict = Depends(get_current_user)):
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        item = conn.execute("SELECT * FROM items WHERE id=? AND company_id=?", (item_id, cid)).fetchone()
        if not item:
            conn.close()
            raise HTTPException(404, "Không tìm thấy thiết bị trong công ty bạn.")
        stock = rows_to_list(
            conn.execute(
                "SELECT st.*, w.name warehouse_name FROM stock st LEFT JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id WHERE st.company_id=? AND st.item_id=?",
                (cid, item_id),
            ).fetchall()
        )
        moves = rows_to_list(
            conn.execute(
                "SELECT m.*, w.name warehouse_name FROM stock_moves m LEFT JOIN warehouses w ON w.id=m.warehouse_id AND w.company_id=m.company_id WHERE m.company_id=? AND m.item_id=? ORDER BY m.id DESC LIMIT 100",
                (cid, item_id),
            ).fetchall()
        )
        repairs = rows_to_list(
            conn.execute(
                "SELECT * FROM repairs WHERE company_id=? AND item_id=? ORDER BY id DESC LIMIT 50",
                (cid, item_id),
            ).fetchall()
        )
        shows = rows_to_list(
            conn.execute(
                "SELECT s.id,(SELECT full_name FROM users WHERE company_id=s.company_id AND id=s.owner_id) owner,s.code,s.title,s.start_at,s.status,si.qty FROM show_items si JOIN shows s ON s.id=si.show_id AND s.company_id=si.company_id WHERE si.company_id=? AND si.item_id=? ORDER BY s.id DESC LIMIT 50",
                (cid, item_id),
            ).fetchall()
        )
        usage = conn.execute(
            """SELECT count(distinct d.show_id) FROM dispatches d JOIN dispatch_items di ON d.id=di.dispatch_id
            AND d.company_id=di.company_id WHERE d.company_id=? AND di.item_id=? AND d.status='issued'""",
            (cid, item_id),
        ).fetchone()[0]
        cost = None
        if get_perms(user["role"]).get("finance", "-") != "-":
            cost = conn.execute(
                "SELECT coalesce(sum(cost),0) FROM repairs WHERE company_id=? AND item_id=?", (cid, item_id)
            ).fetchone()[0]
        else:
            for repair in repairs:
                repair.pop("cost", None)
    return {
        "usage": usage,
        "cost": cost,
        "item": dict(item),
        "stock": stock,
        "moves": moves,
        "repairs": repairs,
        "shows": shows,
    }


# ---------------------------------------------------------------------------
# Shows, Dispatches, Handovers, Returns, Repairs, Purchases, Stocktakes
# ---------------------------------------------------------------------------
@app.get("/api/shows")
def api_shows(user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                """SELECT s.*, COALESCE(u.full_name, u.username, '') owner_name,
               (SELECT COUNT(*) FROM show_items si WHERE si.show_id=s.id AND si.company_id=?) item_count
               FROM shows s LEFT JOIN users u ON u.id=s.owner_id AND u.company_id=?
               WHERE s.company_id=? ORDER BY s.id DESC""",
                (cid, cid, cid),
            ).fetchall()
        )
        conn.close()
    return rows


@app.post("/api/shows")
async def api_show_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    title = str(b.get("title", "")).strip()
    if not title:
        raise HTTPException(400, "Vui lòng nhập tên show.")
    with _db_lock, closing(get_conn()) as conn:
        check_refs(conn, cid, b)
        if "title" in b and not str(b["title"] or "").strip():
            raise HTTPException(400, "Thiếu tên show.")
        if b.get("start_at") and b.get("end_at") and b["end_at"] < b["start_at"]:
            raise HTTPException(400, "Ngày kết thúc trước ngày bắt đầu.")
        code = next_code(conn, cid, "SH")
        cur = conn.execute(
            """INSERT INTO shows(company_id, code, title, customer, location, contact, start_at, end_at, owner_id, status, note, staff_count, staff_ids, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                code,
                title,
                b.get("customer", ""),
                b.get("location", ""),
                b.get("contact", ""),
                b.get("start_at", ""),
                b.get("end_at", ""),
                int(b.get("owner_id") or user["id"]),
                b.get("status", "draft") or "draft",
                b.get("note", ""),
                int(b.get("staff_count") or 0),
                str(b.get("staff_ids") or ""),
                fmt_dt(),
            ),
        )
        sid = cur.lastrowid
        write_audit(conn, cid, user, "create", "shows", sid, f"Tạo show {code} - {title}")
        row = dict(conn.execute("SELECT * FROM shows WHERE id=? AND company_id=?", (sid, cid)).fetchone())
        conn.commit()
        conn.close()
    notify_company_telegram(
        cid,
        "both",
        f"🎬 Show mới: {code} — {title}\nKhách hàng: {b.get('customer') or '—'}\nĐịa điểm: {b.get('location') or '—'}\nBắt đầu: {b.get('start_at') or '—'}",
    )
    return row


@app.get("/api/shows/{show_id}")
def api_show_detail(show_id: int, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        s = conn.execute(
            "SELECT s.*, COALESCE(u.full_name, u.username, '') owner_name FROM shows s LEFT JOIN users u ON u.id=s.owner_id AND u.company_id=s.company_id WHERE s.id=? AND s.company_id=?",
            (show_id, cid),
        ).fetchone()
        if not s:
            conn.close()
            raise HTTPException(404, "Không tìm thấy show trong công ty bạn.")
        items = rows_to_list(
            conn.execute(
                "SELECT si.*, i.code, i.name item_name, i.abbr, i.unit, w.name warehouse_name FROM show_items si LEFT JOIN items i ON i.id=si.item_id AND i.company_id=si.company_id LEFT JOIN warehouses w ON w.id=si.warehouse_id AND w.company_id=si.company_id WHERE si.show_id=? AND si.company_id=?",
                (show_id, cid),
            ).fetchall()
        )
        dispatches = rows_to_list(
            conn.execute(
                "SELECT * FROM dispatches WHERE show_id=? AND company_id=? ORDER BY id DESC", (show_id, cid)
            ).fetchall()
        )
        conn.close()
    return {
        "show": dict(s),
        "items": items,
        "dispatches": dispatches,
        "availability": api_show_check(show_id, user)["items"],
    }


@app.put("/api/shows/{show_id}")
async def api_show_update(show_id: int, request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        record(conn, cid, "shows", show_id)
        check_refs(conn, cid, b)
        if "title" in b and not str(b["title"] or "").strip():
            raise HTTPException(400, "Thiếu tên show.")
        if b.get("start_at") and b.get("end_at") and b["end_at"] < b["start_at"]:
            raise HTTPException(400, "Ngày kết thúc trước ngày bắt đầu.")
        if "owner_id" in b and not b["owner_id"]:
            b["owner_id"] = user["id"]
        allowed = [
            "title",
            "customer",
            "location",
            "contact",
            "start_at",
            "end_at",
            "owner_id",
            "status",
            "note",
            "staff_count",
            "staff_ids",
        ]
        upd = {k: b[k] for k in allowed if k in b}
        if upd:
            sql = ",".join([f"{k}=?" for k in upd.keys()])
            conn.execute(
                f"UPDATE shows SET {sql} WHERE id=? AND company_id=?", list(upd.values()) + [show_id, cid]
            )
            write_audit(conn, cid, user, "update", "shows", show_id, f"Cập nhật show #{show_id}")
        row = conn.execute("SELECT * FROM shows WHERE id=? AND company_id=?", (show_id, cid)).fetchone()
        conn.commit()
        conn.close()
    return dict(row) if row else {}


@app.delete("/api/shows/{show_id}")
def api_show_delete(show_id: int, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=True)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        record(conn, cid, "shows", show_id)
        for child in ("dispatches", "returns", "handovers", "repairs"):
            if conn.execute(
                f"SELECT 1 FROM {child} WHERE company_id=? AND show_id=?", (cid, show_id)
            ).fetchone():
                raise HTTPException(409, "Show đã có phiếu liên quan.")
        conn.execute("DELETE FROM show_items WHERE show_id=? AND company_id=?", (show_id, cid))
        conn.execute("DELETE FROM shows WHERE id=? AND company_id=?", (show_id, cid))
        write_audit(conn, cid, user, "delete", "shows", show_id, f"Xoá show #{show_id}")
        conn.commit()
        conn.close()
    return {"ok": True}


@app.post("/api/shows/{show_id}/items")
async def api_show_add_item(show_id: int, request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        record(conn, cid, "shows", show_id)
        check_refs(conn, cid, b, ("item_id",))
        b["qty"] = pos_qty(b.get("qty", 1))
        cur = conn.execute(
            "INSERT INTO show_items(company_id, show_id, item_id, qty, warehouse_id, status, note) VALUES(?,?,?,?,?,?,?)",
            (
                cid,
                show_id,
                int(b["item_id"]),
                max(1, int(b.get("qty", 1) or 1)),
                int(b.get("warehouse_id", 0) or 0),
                "reserved",
                b.get("note", ""),
            ),
        )
        sid = cur.lastrowid
        conn.commit()
        conn.close()
    return {"ok": True, "id": sid}


@app.delete("/api/show-items/{si_id}")
def api_show_del_item(si_id: int, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", write=True)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        conn.execute("DELETE FROM show_items WHERE id=? AND company_id=?", (si_id, cid))
        conn.commit()
        conn.close()
    return {"ok": True}


@app.post("/api/shows/{show_id}/check")
def api_show_check(show_id: int, user: dict = Depends(get_current_user)):
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        event = record(conn, cid, "shows", show_id)
        require_perm(user, "shows")
        used = {}
        items = conn.execute(
            "SELECT si.*, i.name item_name, i.unit, i.abbr FROM show_items si LEFT JOIN items i ON i.id=si.item_id AND i.company_id=si.company_id WHERE si.show_id=? AND si.company_id=?",
            (show_id, cid),
        ).fetchall()
        results, shortages = [], 0
        for it in items:
            if it["warehouse_id"]:
                avail = conn.execute(
                    "SELECT COALESCE(SUM(qty_avail),0) FROM stock WHERE company_id=? AND item_id=? AND warehouse_id=?",
                    (cid, it["item_id"], it["warehouse_id"]),
                ).fetchone()[0]
            else:
                avail = conn.execute(
                    "SELECT COALESCE(SUM(qty_avail),0) FROM stock WHERE company_id=? AND item_id=?",
                    (cid, it["item_id"]),
                ).fetchone()[0]
            need = int(it["qty"])
            key = (it["item_id"], it["warehouse_id"])
            total = conn.execute(
                "SELECT coalesce(sum(qty_total),0) FROM stock WHERE company_id=? AND item_id=? AND (?=0 OR warehouse_id=?)",
                (cid, key[0], key[1], key[1]),
            ).fetchone()[0]
            avail = max(0, avail - used.get(key, 0))
            reserved = 0
            if event["start_at"] and event["end_at"] and event["status"] not in ("cancelled", "returned"):
                reserved = conn.execute(
                    """SELECT coalesce(sum(si.qty),0) FROM show_items si
                    JOIN shows s ON s.id=si.show_id AND s.company_id=si.company_id
                    WHERE si.company_id=? AND si.item_id=? AND s.id<>? AND s.status IN ('confirmed','prepping')
                    AND s.start_at<>'' AND s.end_at<>'' AND s.start_at<? AND s.end_at>?
                    AND (?=0 OR si.warehouse_id IN (0,?))""",
                    (cid, key[0], show_id, event["end_at"], event["start_at"], key[1], key[1]),
                ).fetchone()[0]
            conflict = avail >= need and avail - reserved < need
            avail = max(0, avail - reserved)
            used[key] = used.get(key, 0) + need
            lack = max(0, need - int(avail))
            if lack > 0:
                shortages += 1
            results.append(
                {
                    "show_item_id": it["id"],
                    "total": total,
                    "abbr": it["abbr"],
                    "available": avail,
                    "shortage": lack,
                    "state": "trùng lịch" if conflict else ("ok" if not lack else "short"),
                    "item_id": it["item_id"],
                    "item_name": it["item_name"],
                    "unit": it["unit"],
                    "need": need,
                    "avail": avail,
                    "lack": lack,
                    "ok": lack == 0,
                }
            )
        conn.close()
    return {"show_id": show_id, "shortage_count": shortages, "shortages": shortages, "items": results}


@app.post("/api/shows/{show_id}/copy")
def copy_show(show_id: int, user: dict = Depends(get_current_user)):
    require_perm(user, "shows", True)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        old = record(conn, cid, "shows", show_id)
        code = next_code(conn, cid, "SH")
        sid = conn.execute(
            """INSERT INTO shows(company_id,code,title,customer,location,contact,owner_id,status,note,created_at)
            VALUES(?,?,?,?,?,?,?,'draft',?,?)""",
            (
                cid,
                code,
                old["title"] + " (bản sao)",
                old["customer"],
                old["location"],
                old["contact"],
                user["id"],
                old["note"],
                fmt_dt(),
            ),
        ).lastrowid
        conn.execute(
            """INSERT INTO show_items(company_id,show_id,item_id,qty,warehouse_id,status,note)
            SELECT company_id,?,item_id,qty,warehouse_id,'reserved',note FROM show_items WHERE company_id=? AND show_id=?""",
            (sid, cid, show_id),
        )
        conn.commit()
        return {"id": sid, "code": code}


def pending_return(conn, cid, sid, wid, iid):
    args = (cid, sid, wid, iid)
    issued = conn.execute(
        """SELECT coalesce(sum(x.qty_issued),0) FROM dispatches d JOIN dispatch_items x
        ON x.dispatch_id=d.id AND x.company_id=d.company_id WHERE d.company_id=? AND d.show_id=? AND d.warehouse_id=? AND x.item_id=? AND d.status='issued'""",
        args,
    ).fetchone()[0]
    received = conn.execute(
        """SELECT coalesce(sum(x.qty_returned),0) FROM returns r JOIN return_items x
        ON x.return_id=r.id AND x.company_id=r.company_id WHERE r.company_id=? AND r.show_id=? AND r.warehouse_id=? AND x.item_id=? AND r.status='confirmed'""",
        args,
    ).fetchone()[0]
    return issued - received


@app.get("/api/shows/{show_id}/outstanding")
def outstanding(show_id: int, warehouse_id: int, user: dict = Depends(get_current_user)):
    require_perm(user, "returns")
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        record(conn, cid, "shows", show_id)
        record(conn, cid, "warehouses", warehouse_id)
        rows = conn.execute(
            """SELECT item_id,i.name item_name,i.abbr FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id
            WHERE st.company_id=? AND st.warehouse_id=? AND st.qty_out>0""",
            (cid, warehouse_id),
        )
        return [
            dict(r) | {"qty": q}
            for r in rows
            if (q := pending_return(conn, cid, show_id, warehouse_id, r["item_id"])) > 0
        ]


@app.get("/api/handovers/{doc_id}")
@app.get("/api/returns/{doc_id}")
def document_details(doc_id: int, request: Request, user: dict = Depends(get_current_user)):
    table = "returns" if request.url.path.startswith("/api/returns/") else "handovers"
    require_perm(user, table)
    cid = user["company_id"]
    key = table[:-1]
    with _db_lock, closing(get_conn()) as conn:
        data = dict(record(conn, cid, table, doc_id))
        if data["show_id"]:
            show = record(conn, cid, "shows", data["show_id"])
            data.update(show_title=show["title"], show_code=show["code"])
        for field, label in (
            ("warehouse_id", "warehouse_name"),
            ("from_user", "from_name"),
            ("to_user", "to_name"),
            ("created_by", "creator_name"),
        ):
            if data.get(field):
                data[label] = record(
                    conn, cid, "warehouses" if field == "warehouse_id" else "users", data[field]
                )["name" if field == "warehouse_id" else "full_name"]
        items = conn.execute(
            f"""SELECT x.*,i.name item_name,i.abbr FROM {key}_items x JOIN items i ON i.id=x.item_id AND i.company_id=x.company_id
            WHERE x.company_id=? AND x.{key}_id=?""",
            (cid, doc_id),
        )
        return {key: data, "items": rows_to_list(items.fetchall())}


@app.get("/api/dispatches")
def api_dispatches(user: dict = Depends(get_current_user)):
    require_perm(user, "dispatches", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT d.*,s.start_at,(SELECT sum(qty_req) FROM dispatch_items WHERE dispatch_id=d.id AND company_id=d.company_id) qty_req,(SELECT sum(qty_issued) FROM dispatch_items WHERE dispatch_id=d.id AND company_id=d.company_id) qty_issued, s.code show_code, s.title show_title, w.name warehouse_name FROM dispatches d LEFT JOIN shows s ON s.id=d.show_id AND s.company_id=d.company_id LEFT JOIN warehouses w ON w.id=d.warehouse_id AND w.company_id=d.company_id WHERE d.company_id=? ORDER BY d.id DESC",
                (cid,),
            ).fetchall()
        )
        conn.close()
    return rows


@app.post("/api/dispatches")
async def api_dispatch_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "dispatches", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        check_refs(conn, cid, b, ("show_id", "warehouse_id"))
        if record(conn, cid, "shows", b["show_id"])["status"] in ("cancelled", "returned"):
            raise HTTPException(409, "Show đã đóng.")
        if "items" not in b:
            b["items"] = rows_to_list(
                conn.execute(
                    """SELECT item_id,sum(qty) qty_req FROM show_items WHERE company_id=? AND show_id=? AND warehouse_id IN (0,?) GROUP BY item_id""",
                    (cid, b["show_id"], b["warehouse_id"]),
                ).fetchall()
            )
        if not isinstance(b.get("items"), list) or not b["items"]:
            raise HTTPException(400, "Phiếu cần ít nhất một thiết bị.")
        for line in b["items"]:
            check_refs(conn, cid, line, ("item_id",))
            line["qty_req"] = pos_qty(line.get("qty_req"))
        code = next_code(conn, cid, "PX")
        cur = conn.execute(
            "INSERT INTO dispatches(company_id, code, show_id, warehouse_id, created_by, status, note, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                cid,
                code,
                int(b.get("show_id", 0) or 0),
                int(b.get("warehouse_id", 0) or 0),
                user["id"],
                "submitted",
                b.get("note", ""),
                fmt_dt(),
            ),
        )
        did = cur.lastrowid
        for it in b.get("items", []):
            conn.execute(
                "INSERT INTO dispatch_items(company_id, dispatch_id, item_id, qty_req, qty_issued, note) VALUES(?,?,?,?,?,?)",
                (cid, did, int(it["item_id"]), int(it.get("qty_req", 1) or 1), 0, it.get("note", "")),
            )
        write_audit(conn, cid, user, "create", "dispatches", did, f"Lập phiếu xuất {code}")
        conn.commit()
        conn.close()
    notify_company_telegram(
        cid, "both", f"📦 Phiếu xuất mới: {code} (người lập: {user.get('full_name') or user['username']})"
    )
    return {"ok": True, "id": did, "code": code}


@app.get("/api/dispatches/{did}")
def api_dispatch_detail(did: int, user: dict = Depends(get_current_user)):
    require_perm(user, "dispatches", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        d = conn.execute(
            "SELECT d.*,s.code show_code,s.start_at,s.location,s.title show_title, w.name warehouse_name FROM dispatches d LEFT JOIN shows s ON s.id=d.show_id AND s.company_id=d.company_id LEFT JOIN warehouses w ON w.id=d.warehouse_id AND w.company_id=d.company_id WHERE d.id=? AND d.company_id=?",
            (did, cid),
        ).fetchone()
        if not d:
            conn.close()
            raise HTTPException(404, "Không tìm thấy phiếu xuất.")
        items = rows_to_list(
            conn.execute(
                "SELECT di.*, (SELECT qty_avail FROM stock WHERE company_id=di.company_id AND item_id=di.item_id AND warehouse_id=?) avail_wh, i.abbr,i.name item_name, i.unit FROM dispatch_items di LEFT JOIN items i ON i.id=di.item_id AND i.company_id=di.company_id WHERE di.dispatch_id=? AND di.company_id=?",
                (d["warehouse_id"], did, cid),
            ).fetchall()
        )
        conn.close()
    return {"dispatch": dict(d), "items": items}


@app.post("/api/dispatches/{did}/{action}")
async def api_dispatch_action(
    did: int, action: str, request: Request, user: dict = Depends(get_current_user)
):
    require_perm(user, "dispatches", write=True)
    cid = user["company_id"]
    b = await payload_json(request) if (await request.body()) else {}
    with _db_lock, closing(get_conn()) as conn:
        d = conn.execute("SELECT * FROM dispatches WHERE id=? AND company_id=?", (did, cid)).fetchone()
        if not d:
            conn.close()
            raise HTTPException(404, "Không tìm thấy phiếu xuất.")
        if action == "wh-approve":
            if user["role"] not in ("warehouse", "director"):
                conn.close()
                raise HTTPException(403, "Chỉ Thủ kho hoặc Giám đốc được duyệt kho.")
            cur = conn.execute(
                "UPDATE dispatches SET status='wh_approved', wh_by=?, wh_at=? WHERE id=? AND company_id=? AND status IN ('draft', 'submitted')",
                (user["id"], fmt_dt(), did, cid),
            )
            if cur.rowcount != 1:
                conn.close()
                raise HTTPException(409, "Trạng thái phiếu không hợp lệ.")
        elif action == "tech-approve":
            if user["role"] not in ("technician", "director"):
                conn.close()
                raise HTTPException(403, "Chỉ Kỹ thuật hoặc Giám đốc được duyệt kỹ thuật.")
            cur = conn.execute(
                "UPDATE dispatches SET status='tech_approved', tech_by=?, tech_at=? WHERE id=? AND company_id=? AND status='wh_approved'",
                (user["id"], fmt_dt(), did, cid),
            )
            if cur.rowcount != 1:
                conn.close()
                raise HTTPException(409, "Phiếu cần được kho duyệt trước.")
        elif action == "reject":
            if user["role"] not in ("warehouse", "technician", "director"):
                conn.close()
                raise HTTPException(403, "Không có quyền từ chối phiếu xuất.")
            cur = conn.execute(
                "UPDATE dispatches SET status='rejected', reject_reason=? WHERE id=? AND company_id=? AND status IN ('draft', 'submitted', 'wh_approved', 'tech_approved')",
                (str(b.get("reason", ""))[:300], did, cid),
            )
            if cur.rowcount != 1:
                conn.close()
                raise HTTPException(409, "Phiếu không thể từ chối ở trạng thái hiện tại.")
        elif action == "issue":
            if user["role"] not in ("warehouse", "director"):
                conn.close()
                raise HTTPException(403, "Chỉ Thủ kho hoặc Giám đốc được xuất kho.")
            cur = conn.execute(
                "UPDATE dispatches SET status='issued', issued_by=?, issued_at=? WHERE id=? AND company_id=? AND status='tech_approved'",
                (user["id"], fmt_dt(), did, cid),
            )
            if cur.rowcount != 1:
                conn.close()
                raise HTTPException(409, "Phiếu chưa được duyệt đủ hoặc đã xuất kho.")
            record(conn, cid, "warehouses", d["warehouse_id"])
            if not conn.execute(
                "SELECT 1 FROM dispatch_items WHERE dispatch_id=? AND company_id=?", (did, cid)
            ).fetchone():
                raise HTTPException(409, "Phiếu rỗng.")
            for it in conn.execute(
                "SELECT * FROM dispatch_items WHERE dispatch_id=? AND company_id=?", (did, cid)
            ).fetchall():
                qty = pos_qty(it["qty_req"], "qty_req")
                st = ensure_stock_row(conn, cid, it["item_id"], d["warehouse_id"])
                sc = conn.execute(
                    "UPDATE stock SET qty_avail=qty_avail-?, qty_out=qty_out+? WHERE id=? AND qty_avail >= ?",
                    (qty, qty, st["id"], qty),
                )
                if sc.rowcount != 1:
                    conn.rollback()
                    conn.close()
                    raise HTTPException(409, "Không đủ tồn kho khả dụng.")
                conn.execute("UPDATE dispatch_items SET qty_issued=? WHERE id=?", (qty, it["id"]))
                conn.execute(
                    "INSERT INTO stock_moves(company_id, item_id, warehouse_id, qty, mtype, ref_type, ref_id, ref_code, note, user_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        it["item_id"],
                        d["warehouse_id"],
                        -qty,
                        "out",
                        "dispatch",
                        did,
                        d["code"],
                        "Xuất kho đi show",
                        user["id"],
                        fmt_dt(),
                    ),
                )
            show = record(conn, cid, "shows", d["show_id"])
            if show["status"] in ("cancelled", "returned"):
                raise HTTPException(409, "Show đã đóng.")
            conn.execute("UPDATE shows SET status='out' WHERE id=? AND company_id=?", (show["id"], cid))
            record(conn, cid, "users", show["owner_id"])
            hid = conn.execute(
                """INSERT INTO handovers(company_id,code,htype,show_id,dispatch_id,from_user,to_user,status,created_by,created_at)
                VALUES(?,?,'issue',?,?,?,?,'pending',?,?)""",
                (
                    cid,
                    next_code(conn, cid, "BG"),
                    show["id"],
                    did,
                    user["id"],
                    show["owner_id"],
                    user["id"],
                    fmt_dt(),
                ),
            ).lastrowid
            conn.execute(
                """INSERT INTO handover_items(company_id,handover_id,item_id,qty)
                SELECT company_id,?,item_id,qty_issued FROM dispatch_items WHERE company_id=? AND dispatch_id=?""",
                (hid, cid, did),
            )
        else:
            conn.close()
            raise HTTPException(400, "Hành động không hợp lệ.")
        write_audit(conn, cid, user, action, "dispatches", did, f"{action} phiếu xuất {d['code']}")
        conn.commit()
        conn.close()
    notify_company_telegram(cid, "both", f"✅ Phiếu xuất {d['code']} cập nhật: {action}")
    return {"ok": True}


@app.get("/api/handovers")
def api_handovers(user: dict = Depends(get_current_user)):
    require_perm(user, "handovers", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT h.*,s.code show_code,(SELECT full_name FROM users WHERE company_id=h.company_id AND id=h.from_user) from_name,(SELECT full_name FROM users WHERE company_id=h.company_id AND id=h.to_user) to_name,(SELECT sum(qty) FROM handover_items WHERE company_id=h.company_id AND handover_id=h.id) qty_total,s.title show_title FROM handovers h LEFT JOIN shows s ON s.id=h.show_id AND s.company_id=h.company_id WHERE h.company_id=? ORDER BY h.id DESC",
                (cid,),
            ).fetchall()
        )
        conn.close()
    return rows


@app.post("/api/handovers")
async def api_handover_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "handovers", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        check_refs(conn, cid, b, ("to_user",))
        if not isinstance(b.get("items"), list) or not b["items"]:
            raise HTTPException(400, "Phiếu cần ít nhất một thiết bị.")
        for line in b["items"]:
            check_refs(conn, cid, line, ("item_id",))
            line["qty"] = pos_qty(line.get("qty"))
        code = next_code(conn, cid, "BG")
        cur = conn.execute(
            "INSERT INTO handovers(company_id, code, htype, show_id, dispatch_id, from_user, to_user, status, note, created_by, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                code,
                b.get("htype", "issue"),
                int(b.get("show_id", 0) or 0),
                int(b.get("dispatch_id", 0) or 0),
                int(b.get("from_user") or user["id"]),
                int(b.get("to_user", 0) or 0),
                "pending",
                b.get("note", ""),
                user["id"],
                fmt_dt(),
            ),
        )
        hid = cur.lastrowid
        for it in b.get("items", []):
            conn.execute(
                "INSERT INTO handover_items(company_id, handover_id, item_id, qty, condition, note) VALUES(?,?,?,?,?,?)",
                (
                    cid,
                    hid,
                    int(it["item_id"]),
                    int(it.get("qty", 1) or 1),
                    it.get("condition", "ok"),
                    it.get("note", ""),
                ),
            )
        write_audit(conn, cid, user, "create", "handovers", hid, f"Tạo bàn giao {code}")
        conn.commit()
        conn.close()
    return {"ok": True, "id": hid, "code": code}


@app.post("/api/handovers/{hid}/{action}")
def api_handover_action(hid: int, action: str, user: dict = Depends(get_current_user)):
    require_perm(user, "handovers", write=True)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        if action not in ("confirm", "reject"):
            conn.close()
            raise HTTPException(400, "Hành động không hợp lệ.")
        hrow = conn.execute("SELECT * FROM handovers WHERE id=? AND company_id=?", (hid, cid)).fetchone()
        if not hrow:
            conn.close()
            raise HTTPException(404, "Không tìm thấy biên bản bàn giao.")
        if user["role"] != "director" and int(hrow["to_user"] or 0) != int(user["id"]):
            conn.close()
            raise HTTPException(403, "Chỉ người nhận mới được xác nhận biên bản.")
        if action == "confirm":
            cur = conn.execute(
                "UPDATE handovers SET status='confirmed', confirmed_by=?, confirmed_at=? WHERE id=? AND company_id=? AND status='pending'",
                (user["id"], fmt_dt(), hid, cid),
            )
        else:
            cur = conn.execute(
                "UPDATE handovers SET status='rejected' WHERE id=? AND company_id=? AND status='pending'",
                (hid, cid),
            )
        if cur.rowcount != 1:
            conn.close()
            raise HTTPException(409, "Biên bản đã được xử lý.")
        conn.commit()
        conn.close()
    return {"ok": True}


@app.get("/api/returns")
def api_returns(user: dict = Depends(get_current_user)):
    require_perm(user, "returns", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT r.*,s.code show_code,(SELECT sum(qty_returned) FROM return_items WHERE return_id=r.id AND company_id=r.company_id) qty_returned, s.title show_title, w.name warehouse_name FROM returns r LEFT JOIN shows s ON s.id=r.show_id AND s.company_id=r.company_id LEFT JOIN warehouses w ON w.id=r.warehouse_id AND w.company_id=r.company_id WHERE r.company_id=? ORDER BY r.id DESC",
                (cid,),
            ).fetchall()
        )
        conn.close()
    return rows


@app.post("/api/returns")
async def api_return_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "returns", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        check_refs(conn, cid, b, ("show_id", "warehouse_id"))
        if not isinstance(b.get("items"), list) or not b["items"]:
            raise HTTPException(400, "Phiếu cần ít nhất một thiết bị.")
        for line in b["items"]:
            check_refs(conn, cid, line, ("item_id",))
            line["qty_returned"] = pos_qty(line.get("qty_returned"))
            if line.get("condition", "ok") not in ("ok", "broken"):
                raise HTTPException(400, "Chỉ ghi số đã trả tốt hoặc hỏng.")
            line["qty_expected"] = pending_return(
                conn, cid, b["show_id"], b["warehouse_id"], line["item_id"]
            )
        code = next_code(conn, cid, "PT")
        cur = conn.execute(
            "INSERT INTO returns(company_id, code, show_id, warehouse_id, created_by, status, note, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                cid,
                code,
                int(b.get("show_id", 0) or 0),
                int(b.get("warehouse_id", 0) or 0),
                user["id"],
                "submitted",
                b.get("note", ""),
                fmt_dt(),
            ),
        )
        rid = cur.lastrowid
        for it in b.get("items", []):
            conn.execute(
                "INSERT INTO return_items(company_id, return_id, item_id, qty_expected, qty_returned, condition, accessory, note) VALUES(?,?,?,?,?,?,?,?)",
                (
                    cid,
                    rid,
                    int(it["item_id"]),
                    int(it.get("qty_expected", 0) or 0),
                    int(it.get("qty_returned", 0) or 0),
                    it.get("condition", "ok"),
                    it.get("accessory", ""),
                    it.get("note", ""),
                ),
            )
        write_audit(conn, cid, user, "create", "returns", rid, f"Tạo phiếu trả {code}")
        conn.commit()
        conn.close()
    return {"ok": True, "id": rid, "code": code}


@app.post("/api/returns/{rid}/confirm")
def api_return_confirm(rid: int, user: dict = Depends(get_current_user)):
    require_perm(user, "returns", write=True)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        r = conn.execute("SELECT * FROM returns WHERE id=? AND company_id=?", (rid, cid)).fetchone()
        if not r:
            conn.close()
            raise HTTPException(404, "Không tìm thấy phiếu trả.")
        if user["role"] not in ("warehouse", "director"):
            conn.close()
            raise HTTPException(403, "Chỉ Thủ kho hoặc Giám đốc được xác nhận phiếu trả.")
        lines = conn.execute(
            "SELECT * FROM return_items WHERE return_id=? AND company_id=?", (rid, cid)
        ).fetchall()
        if not lines:
            raise HTTPException(409, "Phiếu rỗng.")
        requested = {}
        for line in lines:
            iid = line["item_id"]
            requested[iid] = requested.get(iid, 0) + pos_qty(line["qty_returned"])
            if line["condition"] not in ("ok", "broken") or requested[iid] > pending_return(
                conn, cid, r["show_id"], r["warehouse_id"], iid
            ):
                raise HTTPException(
                    409, "Số trả vượt số còn ngoài kho của show hoặc tình trạng không hợp lệ."
                )
        cur = conn.execute(
            "UPDATE returns SET status='confirmed', confirmed_by=?, confirmed_at=? WHERE id=? AND company_id=? AND status='submitted'",
            (user["id"], fmt_dt(), rid, cid),
        )
        if cur.rowcount != 1:
            conn.close()
            raise HTTPException(409, "Phiếu trả đã được xác nhận.")
        for it in conn.execute(
            "SELECT * FROM return_items WHERE return_id=? AND company_id=?", (rid, cid)
        ).fetchall():
            qty = pos_qty(it["qty_returned"] or 0, "qty_returned")
            st = ensure_stock_row(conn, cid, it["item_id"], r["warehouse_id"])
            if st["qty_out"] < qty:
                raise HTTPException(409, "Số đang xuất không đủ.")
            if it["condition"] == "broken":
                conn.execute(
                    "UPDATE stock SET qty_out=qty_out-?, qty_broken=qty_broken+? WHERE id=?",
                    (qty, qty, st["id"]),
                )
            else:
                conn.execute(
                    "UPDATE stock SET qty_out=qty_out-?, qty_avail=qty_avail+? WHERE id=?",
                    (qty, qty, st["id"]),
                )
            conn.execute(
                "INSERT INTO stock_moves(company_id, item_id, warehouse_id, qty, mtype, ref_type, ref_id, ref_code, note, user_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    it["item_id"],
                    r["warehouse_id"],
                    qty,
                    "in" if it["condition"] != "broken" else "broken",
                    "return",
                    rid,
                    r["code"],
                    "Nhận trả đồ",
                    user["id"],
                    fmt_dt(),
                ),
            )
        conn.commit()
        conn.close()
    return {"ok": True}


@app.get("/api/repairs")
def api_repairs(user: dict = Depends(get_current_user)):
    require_perm(user, "repairs", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT r.*,(SELECT code FROM shows WHERE company_id=r.company_id AND id=r.show_id) show_code,(SELECT full_name FROM users WHERE company_id=r.company_id AND id=r.technician_id) tech_name,(SELECT full_name FROM users WHERE company_id=r.company_id AND id=r.reported_by) reporter_name,i.abbr,i.name item_name, i.code item_code FROM repairs r LEFT JOIN items i ON i.id=r.item_id AND i.company_id=r.company_id WHERE r.company_id=? ORDER BY r.id DESC",
                (cid,),
            ).fetchall()
        )
        conn.close()
    if get_perms(user["role"]).get("finance", "-") == "-":
        for row in rows:
            for field in ("cost", "actual_cost", "est_cost", "pay_ref", "pay_method", "supplier"):
                row.pop(field, None)
    return rows


@app.post("/api/repairs")
async def api_repair_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "repairs", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        check_refs(conn, cid, b, ("item_id", "warehouse_id"))
        qty = pos_qty(b.get("qty", 1))
        b["cost"] = int(nonneg_num(b.get("cost")))
        if not str(b.get("description", "")).strip():
            raise HTTPException(400, "Nhập mô tả lỗi.")
        st = ensure_stock_row(conn, cid, b["item_id"], b["warehouse_id"])
        reserved = conn.execute(
            """SELECT coalesce(sum(qty),0) FROM repairs WHERE company_id=? AND item_id=? AND warehouse_id=?
            AND status NOT IN ('verified','unrepairable')""",
            (cid, b["item_id"], b["warehouse_id"]),
        ).fetchone()[0]
        broken = qty if b.get("source") == "broken" else 0
        if broken and st["qty_broken"] - reserved < qty:
            raise HTTPException(409, "Không đủ thiết bị hỏng chưa lập phiếu.")
        if not broken:
            if st["qty_avail"] < qty:
                raise HTTPException(409, "Không đủ thiết bị khả dụng.")
            conn.execute(
                "UPDATE stock SET qty_avail=qty_avail-?,qty_broken=qty_broken+? WHERE id=?",
                (qty, qty, st["id"]),
            )
        code = next_code(conn, cid, "SC")
        cur = conn.execute(
            "INSERT INTO repairs(company_id, code, item_id, qty, show_id, reported_by, description, fault_pos, status, technician_id, due_date, cost, created_at, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                code,
                int(b.get("item_id", 0) or 0),
                int(b.get("qty", 1) or 1),
                int(b.get("show_id", 0) or 0),
                user["id"],
                b.get("description", ""),
                b.get("fault_pos", ""),
                "new",
                int(b.get("technician_id", 0) or 0),
                b.get("due_date", ""),
                int(b.get("cost", 0) or 0),
                fmt_dt(),
                b.get("note", ""),
            ),
        )
        rid = cur.lastrowid
        conn.execute("UPDATE repairs SET warehouse_id=? WHERE id=?", (b["warehouse_id"], rid))
        if not broken:
            move(
                conn,
                user,
                b["item_id"],
                b["warehouse_id"],
                -qty,
                "broken",
                "repair",
                {"id": rid, "code": code},
            )
        write_audit(conn, cid, user, "create", "repairs", rid, f"Báo hỏng {code}")
        conn.commit()
        conn.close()
    notify_company_telegram(
        cid,
        "both",
        f"🛠 Báo hỏng mới: {code}\nMô tả: {b.get('description') or '—'}\nNgười báo: {user.get('full_name') or user['username']}",
    )
    return {"ok": True, "id": rid, "code": code}


@app.put("/api/repairs/{rid}")
@app.post("/api/repairs/{rid}/{action}")
async def api_repair_update(
    rid: int, request: Request, action: Optional[str] = None, user: dict = Depends(get_current_user)
):
    require_perm(user, "repairs", write=True)
    cid = user["company_id"]
    b = await payload_json(request) if (await request.body()) else {}
    with _db_lock, closing(get_conn()) as conn:
        r = record(conn, cid, "repairs", rid)
        check_refs(conn, cid, b)
        flow = {
            "new": {"accepted"},
            "accepted": {"waiting_parts", "waiting_funds", "done", "unrepairable"},
            "waiting_parts": {"accepted", "waiting_funds", "done", "unrepairable"},
            "waiting_funds": {"accepted", "waiting_parts", "done", "unrepairable"},
            "done": {"verified", "accepted"},
        }
        status = b.get("status") or action or r["status"]
        if status == "verify":
            status = "verified"
        if r["status"] not in flow or (status != r["status"] and status not in flow[r["status"]]):
            raise HTTPException(409, "Bước sửa chữa không hợp lệ.")
        if status == "verified":
            if user["role"] not in ("warehouse", "director"):
                raise HTTPException(403, "Chỉ thủ kho hoặc giám đốc được kiểm đạt.")
            st = ensure_stock_row(conn, cid, r["item_id"], r["warehouse_id"])
            q = pos_qty(r["qty"])
            if st["qty_broken"] < q:
                raise HTTPException(409, "Số máy hỏng không đủ.")
            conn.execute(
                "UPDATE stock SET qty_broken=qty_broken-?,qty_avail=qty_avail+? WHERE id=?",
                (q, q, st["id"]),
            )
            conn.execute(
                "UPDATE repairs SET verified_at=?,verified_by=? WHERE id=?", (fmt_dt(), user["id"], rid)
            )
            move(conn, user, r["item_id"], r["warehouse_id"], q, "repaired", "repair", r)
        if status == "accepted" and not r["started_at"]:
            conn.execute("UPDATE repairs SET started_at=? WHERE id=?", (fmt_dt(), rid))
        if status == "done":
            conn.execute("UPDATE repairs SET done_at=? WHERE id=?", (fmt_dt(), rid))
        conn.execute(
            "UPDATE repairs SET status=?,technician_id=?,due_date=? WHERE id=?",
            (status, b.get("technician_id", r["technician_id"]), b.get("due_date", r["due_date"]), rid),
        )
        write_audit(conn, cid, user, status, "repairs", rid)
        if "cost" in b and get_perms(user["role"]).get("finance", "-") != "-":
            cval = int(nonneg_num(b.get("cost"), "cost"))
            conn.execute("UPDATE repairs SET cost=? WHERE id=? AND company_id=?", (cval, rid, cid))
        if "note" in b:
            conn.execute(
                "UPDATE repairs SET note=? WHERE id=? AND company_id=?",
                (str(b.get("note") or ""), rid, cid),
            )
        conn.commit()
        conn.close()
    return {"ok": True}


@app.get("/api/purchases")
def api_purchases(user: dict = Depends(get_current_user)):
    require_perm(user, "purchases", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT p.*,(SELECT full_name FROM users WHERE company_id=p.company_id AND id=p.requested_by) requester FROM purchases p WHERE p.company_id=? ORDER BY p.id DESC",
                (cid,),
            ).fetchall()
        )
        conn.close()
    if get_perms(user["role"]).get("finance", "-") == "-":
        for row in rows:
            for field in ("cost", "actual_cost", "est_cost", "pay_ref", "pay_method", "supplier"):
                row.pop(field, None)
    return rows


@app.post("/api/purchases")
async def api_purchase_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "purchases", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    p_qty = pos_qty(b.get("qty", 1), "qty")
    p_est = int(nonneg_num(b.get("est_cost", 0), "est_cost"))
    p_act = int(nonneg_num(b.get("actual_cost", 0), "actual_cost"))
    with _db_lock, closing(get_conn()) as conn:
        try:
            p_item = assert_owned(conn, cid, "item_id", b.get("item_id", 0))
            p_wh = assert_owned(conn, cid, "warehouse_id", b.get("warehouse_id", 0))
        except Exception:
            conn.close()
            raise
        if p_item and not str(b.get("item_name") or "").strip():
            b["item_name"] = record(conn, cid, "items", p_item)["name"]
        if not str(b.get("item_name") or "").strip():
            raise HTTPException(400, "Nhập tên vật tư hoặc chọn thiết bị.")
        code = next_code(conn, cid, "MS")
        cur = conn.execute(
            "INSERT INTO purchases(company_id, code, kind, item_id, item_name, qty, est_cost, actual_cost, supplier, status, requested_by, warehouse_id, note, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                code,
                b.get("kind", "part"),
                p_item,
                str(b.get("item_name", ""))[:200],
                p_qty,
                p_est,
                p_act,
                b.get("supplier", ""),
                "requested",
                user["id"],
                int(b.get("warehouse_id", 0) or 0),
                b.get("note", ""),
                fmt_dt(),
            ),
        )
        pid = cur.lastrowid
        write_audit(conn, cid, user, "create", "purchases", pid, f"Đề nghị mua {code}")
        conn.commit()
        conn.close()
    notify_company_telegram(
        cid,
        "director",
        f"💰 Đề nghị mua sắm mới: {code} — {b.get('item_name') or 'Vật tư'} (SL: {b.get('qty', 1)}, dự toán: {b.get('est_cost', 0)} đ)",
    )
    return {"ok": True, "id": pid, "code": code}


@app.post("/api/purchases/{pid}/{action}")
async def api_purchase_action(
    pid: int, action: str, request: Request, user: dict = Depends(get_current_user)
):
    require_perm(user, "purchases", write=not (action == "receive" and user["role"] == "warehouse"))
    cid = user["company_id"]
    b = await payload_json(request) if (await request.body()) else {}
    with _db_lock, closing(get_conn()) as conn:
        p = conn.execute("SELECT * FROM purchases WHERE id=? AND company_id=?", (pid, cid)).fetchone()
        if not p:
            conn.close()
            raise HTTPException(404, "Không tìm thấy đề nghị mua.")
        PURCHASE_FLOW = {
            "process": ({"requested"}, {"accountant", "director"}, "processing"),
            "approve": ({"processing"}, {"director"}, "approved"),
            "reject": ({"requested", "processing"}, {"accountant", "director"}, "rejected"),
            "pay": ({"approved"}, {"accountant", "director"}, "paid"),
            "receive": ({"paid"}, {"warehouse", "director"}, "received"),
        }
        flow = PURCHASE_FLOW.get(action)
        if not flow:
            conn.close()
            raise HTTPException(400, "Hành động không hợp lệ.")
        src_sts, roles, dst_st = flow
        if user["role"] not in roles:
            conn.close()
            raise HTTPException(403, "Vai trò không được thực hiện bước này.")
        if (
            action in ("approve", "pay")
            and int(p["requested_by"] or 0) == int(user["id"])
            and user["role"] != "director"
        ):
            conn.close()
            raise HTTPException(403, "Người đề nghị không được tự duyệt/thanh toán.")
        ph = ",".join("?" for _ in src_sts)
        cur = conn.execute(
            f"UPDATE purchases SET status=? WHERE id=? AND company_id=? AND status IN ({ph})",
            [dst_st, pid, cid, *src_sts],
        )
        if cur.rowcount != 1:
            conn.close()
            raise HTTPException(409, "Trạng thái phiếu đã thay đổi hoặc không hợp lệ.")
        if action == "process":
            conn.execute(
                "UPDATE purchases SET est_cost=?,note=?,pay_method=?,pay_ref=? WHERE id=?",
                (
                    int(nonneg_num(b.get("est_cost", p["est_cost"]))),
                    b.get("note", p["note"]),
                    b.get("pay_method", ""),
                    b.get("pay_ref", ""),
                    pid,
                ),
            )
            conn.execute(
                "UPDATE purchases SET accountant_id=?, accountant_at=?, supplier=?, actual_cost=? WHERE id=? AND company_id=?",
                (
                    user["id"],
                    fmt_dt(),
                    str(b.get("supplier", p["supplier"]))[:200],
                    int(nonneg_num(b.get("actual_cost", p["est_cost"] or 0), "actual_cost")),
                    pid,
                    cid,
                ),
            )
        elif action == "approve":
            conn.execute(
                "UPDATE purchases SET director_id=?, director_at=? WHERE id=? AND company_id=?",
                (user["id"], fmt_dt(), pid, cid),
            )
        elif action == "reject":
            conn.execute(
                "UPDATE purchases SET reject_reason=? WHERE id=? AND company_id=?",
                (str(b.get("reason", ""))[:300], pid, cid),
            )
        elif action == "pay":
            conn.execute(
                "UPDATE purchases SET actual_cost=? WHERE id=?",
                (int(nonneg_num(b.get("actual_cost", p["actual_cost"]))), pid),
            )
            conn.execute(
                "UPDATE purchases SET pay_method=?, pay_ref=?, paid_at=? WHERE id=? AND company_id=?",
                (
                    str(b.get("pay_method", "transfer"))[:40],
                    str(b.get("pay_ref", ""))[:120],
                    fmt_dt(),
                    pid,
                    cid,
                ),
            )
        elif action == "receive":
            conn.execute(
                "UPDATE purchases SET received_at=? WHERE id=? AND company_id=?", (fmt_dt(), pid, cid)
            )
            data = dict(p) | b
            check_refs(conn, cid, data, ("item_id", "warehouse_id"))
            iid, wid, pq = data["item_id"], data["warehouse_id"], pos_qty(data["qty"])
            if pq != p["qty"] or (p["item_id"] and p["item_id"] != iid):
                raise HTTPException(409, "Cần nhận đủ số lượng và đúng thiết bị đã duyệt.")
            st = ensure_stock_row(conn, cid, iid, wid)
            conn.execute("UPDATE purchases SET item_id=?,warehouse_id=? WHERE id=?", (iid, wid, pid))
            conn.execute(
                "UPDATE stock SET qty_total=qty_total+?,qty_avail=qty_avail+? WHERE id=?",
                (pq, pq, st["id"]),
            )
            move(conn, user, iid, wid, pq, "in", "purchase", p)
        write_audit(conn, cid, user, action, "purchases", pid)
        conn.commit()
        conn.close()
    notify_company_telegram(cid, "director", f"📋 Mua sắm {p['code']} cập nhật: {action}")
    return {"ok": True}


@app.get("/api/stocktakes")
def api_stocktakes(user: dict = Depends(get_current_user)):
    require_perm(user, "stocktakes", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT s.*, (SELECT full_name FROM users WHERE company_id=s.company_id AND id=s.assigned_to) assignee,(SELECT count(*) FROM stocktake_items x WHERE x.stocktake_id=s.id AND x.company_id=s.company_id) item_count,(SELECT count(*) FROM stocktake_items x WHERE x.stocktake_id=s.id AND x.company_id=s.company_id AND actual_qty>=0) counted,w.name warehouse_name FROM stocktakes s LEFT JOIN warehouses w ON w.id=s.warehouse_id AND w.company_id=s.company_id WHERE s.company_id=? ORDER BY s.id DESC",
                (cid,),
            ).fetchall()
        )
        conn.close()
    return rows


@app.post("/api/stocktakes")
async def api_stocktake_create(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "stocktakes", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    wid = int(b.get("warehouse_id", 0) or 0)
    with _db_lock, closing(get_conn()) as conn:
        check_refs(conn, cid, b, ("warehouse_id",))
        code = next_code(conn, cid, "KK")
        cur = conn.execute(
            "INSERT INTO stocktakes(company_id, code, warehouse_id, plan_date, status, assigned_to, created_by, created_at, note) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                cid,
                code,
                wid,
                b.get("plan_date", ""),
                "open",
                int(b.get("assigned_to", 0) or 0),
                user["id"],
                fmt_dt(),
                b.get("note", ""),
            ),
        )
        sid = cur.lastrowid
        conn.execute("UPDATE stocktakes SET snapshot=? WHERE id=?", (last_move(conn, cid, wid), sid))
        rows = conn.execute(
            """SELECT i.id item_id,coalesce(st.qty_total,0) qty_total FROM items i LEFT JOIN stock st
            ON st.item_id=i.id AND st.company_id=i.company_id AND st.warehouse_id=? WHERE i.company_id=? AND (i.active=1 OR st.qty_total>0)""",
            (wid, cid),
        ).fetchall()
        if not rows:
            raise HTTPException(400, "Cần tạo danh mục thiết bị trước khi kiểm kê.")
        for r in rows:
            conn.execute(
                "INSERT INTO stocktake_items(company_id, stocktake_id, item_id, system_qty, actual_qty) VALUES(?,?,?,?,?)",
                (cid, sid, r["item_id"], r["qty_total"], -1),
            )
        conn.commit()
        conn.close()
    return {"ok": True, "id": sid, "code": code}


def move(conn, user, iid, wid, qty, kind, source, doc):
    conn.execute(
        """INSERT INTO stock_moves(company_id,item_id,warehouse_id,qty,mtype,ref_type,ref_id,ref_code,user_id,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (user["company_id"], iid, wid, qty, kind, source, doc["id"], doc["code"], user["id"], fmt_dt()),
    )


def last_move(conn, cid, wid):
    return conn.execute(
        "SELECT coalesce(max(id),0) FROM stock_moves WHERE company_id=? AND warehouse_id=?", (cid, wid)
    ).fetchone()[0]


@app.get("/api/stocktakes/{sid}")
def stocktake_detail(sid: int, user: dict = Depends(get_current_user)):
    require_perm(user, "stocktakes")
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        doc = dict(record(conn, cid, "stocktakes", sid))
        doc["warehouse_name"] = record(conn, cid, "warehouses", doc["warehouse_id"])["name"]
        rows = conn.execute(
            """SELECT x.*,i.name item_name,i.abbr FROM stocktake_items x JOIN items i ON i.id=x.item_id AND i.company_id=x.company_id
            WHERE x.stocktake_id=? AND x.company_id=?""",
            (sid, cid),
        ).fetchall()
        return {"stocktake": doc, "items": rows_to_list(rows)}


@app.post("/api/stocktakes/{sid}/{action}")
async def stocktake_action(sid: int, action: str, request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "stocktakes", True)
    cid = user["company_id"]
    body = await payload_json(request) if await request.body() else {}
    with _db_lock, closing(get_conn()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        doc = record(conn, cid, "stocktakes", sid)
        wid = doc["warehouse_id"]
        if doc["status"] != "open":
            raise HTTPException(409, "Đợt đã đóng.")
        if action == "save":
            if not body.get("items"):
                raise HTTPException(400, "Chưa nhập số đếm.")
            for line in body["items"]:
                check_refs(conn, cid, line, ("item_id",))
                qty = int(str(line["actual_qty"]))
                if not 0 <= qty <= 1000000000:
                    raise HTTPException(400, "Số đếm không hợp lệ.")
                if (
                    conn.execute(
                        "UPDATE stocktake_items SET actual_qty=?,reason=? WHERE company_id=? AND stocktake_id=? AND item_id=?",
                        (qty, str(line.get("reason", "")), cid, sid, line["item_id"]),
                    ).rowcount
                    != 1
                ):
                    raise HTTPException(400, "Sai dòng kiểm kê.")
        elif action == "reconcile":
            rows = conn.execute(
                "SELECT * FROM stocktake_items WHERE company_id=? AND stocktake_id=?", (cid, sid)
            ).fetchall()
            if not rows or last_move(conn, cid, wid) != doc["snapshot"]:
                raise HTTPException(409, "Kho đã biến động hoặc đợt cũ thiếu dữ liệu. Hãy tạo đợt mới.")
            for r in rows:
                st = ensure_stock_row(conn, cid, r["item_id"], wid)
                total = r["actual_qty"]
                avail = total - st["qty_out"] - st["qty_broken"]
                if avail < 0 or st["qty_total"] != r["system_qty"]:
                    raise HTTPException(
                        409, "Cần đếm đủ cả máy hỏng và máy đang xuất. Kiểm tra lại số liệu."
                    )
                delta = total - st["qty_total"]
                conn.execute(
                    "UPDATE stock SET qty_total=?,qty_avail=? WHERE id=?", (total, avail, st["id"])
                )
                if delta:
                    move(conn, user, r["item_id"], wid, delta, "adjust", "stocktake", doc)
            conn.execute(
                "UPDATE stocktakes SET status='reconciled',reconciled_at=? WHERE id=?", (fmt_dt(), sid)
            )
        else:
            raise HTTPException(404, "Không có thao tác này.")
        write_audit(conn, cid, user, action, "stocktakes", sid)
        conn.commit()
        return {"ok": True}


@app.post("/api/alerts/scan")
def api_alerts_scan(user: dict = Depends(get_current_user)):
    require_perm(user, "alerts", write=True)
    cid = user["company_id"]
    created = 0
    with _db_lock, closing(get_conn()) as conn:
        for r in conn.execute(
            "SELECT i.id, i.name, i.min_stock, w.name wname, st.qty_avail FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id WHERE st.company_id=? AND i.min_stock > 0 AND st.qty_avail < i.min_stock",
            (cid,),
        ).fetchall():
            title = f"Tồn thấp: {r['name']} tại {r['wname']} ({r['qty_avail']}/{r['min_stock']})"
            if not conn.execute(
                "SELECT id FROM alerts WHERE company_id=? AND title=? AND status='open'", (cid, title)
            ).fetchone():
                conn.execute(
                    "INSERT INTO alerts(company_id, level, atype, title, body, entity, entity_id, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        "warn",
                        "low_stock",
                        title,
                        "Cần kiểm tra bổ sung tồn kho.",
                        "items",
                        r["id"],
                        "open",
                        fmt_dt(),
                    ),
                )
                created += 1
        conn.commit()
        conn.close()
    if created:
        notify_company_telegram(
            cid, "director", f"⚠️ Quét cảnh báo phát hiện {created} thiết bị dưới định mức tồn kho!"
        )
    return {"ok": True, "created": created, "open": api_dashboard(user)["kpi"]["alerts"]}


# ---------------------------------------------------------------------------
# Telegram Bot & AI Chatbot endpoints (per-company!)
# ---------------------------------------------------------------------------
@app.get("/api/integrations/bot-config")
def api_bot_config_get(user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=False)
    with _db_lock, closing(get_conn()) as conn:
        co = dict(
            conn.execute(
                "SELECT id, code, name, tg_enabled, tg_bot_token, tg_director_chat_id, tg_staff_chat_id, ai_provider, ai_api_key, ai_model, ai_system_prompt FROM companies WHERE id=?",
                (user["company_id"],),
            ).fetchone()
        )
        conn.close()
    # Mask secrets safely
    co["has_tg_token"] = bool(co.get("tg_bot_token"))
    co["has_ai_key"] = bool(co.get("ai_api_key"))
    co["tg_bot_token"] = ""
    co["ai_api_key"] = ""
    return co


@app.put("/api/integrations/bot-config")
async def api_bot_config_put(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=True)
    cid = user["company_id"]
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        co = conn.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        secret = str(b.get("tg_webhook_secret") or "").strip()
        if secret:
            if not re.fullmatch("[A-Za-z0-9_-]{16,256}", secret):
                raise HTTPException(400, "Secret Telegram cần 16–256 ký tự chữ, số, _ hoặc -.")
            conn.execute("UPDATE companies SET tg_webhook_secret=? WHERE id=?", (secret, cid))
        new_tg_token = str(b.get("tg_bot_token", "")).strip() or co["tg_bot_token"]
        new_ai_key = str(b.get("ai_api_key", "")).strip() or co["ai_api_key"]
        conn.execute(
            """UPDATE companies SET tg_enabled=?, tg_bot_token=?, tg_director_chat_id=?, tg_staff_chat_id=?,
               ai_provider=?, ai_api_key=?, ai_model=?, ai_system_prompt=? WHERE id=?""",
            (
                1 if b.get("tg_enabled") else 0,
                new_tg_token,
                str(b.get("tg_director_chat_id", "")).strip(),
                str(b.get("tg_staff_chat_id", "")).strip(),
                str(b.get("ai_provider", "gemini")).strip(),
                new_ai_key,
                str(b.get("ai_model", "gemini-2.0-flash")).strip(),
                str(b.get("ai_system_prompt", co["ai_system_prompt"])).strip(),
                cid,
            ),
        )
        write_audit(
            conn, cid, user, "update_bot", "companies", cid, "Cập nhật cấu hình Telegram Bot & Trợ lý AI"
        )
        conn.commit()
        conn.close()
    return {"ok": True}


@app.post("/api/telegram/test")
async def api_telegram_test(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=True)
    cid = user["company_id"]
    b = await payload_json(request) if (await request.body()) else {}
    target = b.get("target", "director")
    with _db_lock, closing(get_conn()) as conn:
        co = conn.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        conn.close()
    if not co or not co["tg_bot_token"]:
        raise HTTPException(400, "Chưa cấu hình Telegram Bot Token.")
    chat_id = co["tg_director_chat_id"] if target == "director" else co["tg_staff_chat_id"]
    if not chat_id:
        raise HTTPException(400, f"Chưa nhập Chat ID cho {target}.")
    ok_send, msg = _send_telegram_raw(
        co["tg_bot_token"],
        str(chat_id).split(",")[0].strip(),
        f"✅ [{co['name']}] Kết nối Telegram Bot VG7 thành công!",
    )
    if not ok_send:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@app.post("/api/telegram/daily-report")
def api_telegram_daily_report(user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=True)
    cid = user["company_id"]
    ans, prov = ask_company_ai(
        cid,
        "Hãy tóm tắt ngắn gọn tình hình thiết bị, show sắp tới, máy hỏng và tài khoản sắp hết hạn hôm nay.",
    )
    notify_company_telegram(cid, "director", f"🤖 [Báo cáo AI tự động · {prov}]\n\n{ans}")
    return {"ok": True, "preview": ans, "provider": prov}


@app.post("/api/ai/chat")
async def api_ai_chat(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "dashboard", write=False)
    cid = user["company_id"]
    if not _rate_ok(f"ai:{cid}:{user['id']}", limit=15, window=60):
        raise HTTPException(429, "Bạn hỏi quá nhanh. Vui lòng thử lại sau ít phút.")
    b = await payload_json(request)
    q = str(b.get("message", "")).strip()[:500]
    if not q:
        raise HTTPException(400, "Vui lòng nhập câu hỏi.")
    ans, prov = await run_in_threadpool(ask_company_ai, cid, q, user["role"] == "director")
    with _db_lock, closing(get_conn()) as conn:
        conn.execute(
            "INSERT INTO chat_logs(company_id, user_id, channel, question, answer, created_at) VALUES(?,?,?,?,?,?)",
            (cid, user["id"], "web", q, ans, fmt_dt()),
        )
        conn.commit()
        conn.close()
    return {"answer": ans, "provider": prov, "company_code": user["company_code"]}


@app.post("/api/telegram/webhook/{company_code}")
async def api_telegram_webhook(company_code: str, request: Request):
    """Receive verified Telegram webhook messages and answer only whitelisted chats."""
    code = clean_company_code(company_code)
    with _db_lock, closing(get_conn()) as conn:
        co = conn.execute(
            "SELECT * FROM companies WHERE (tg_webhook_id=? OR upper(code)=?) AND active=1",
            (company_code, code),
        ).fetchone()
        conn.close()
    if not co or not co["tg_enabled"] or not co["tg_bot_token"]:
        raise HTTPException(403, "Webhook không hợp lệ.")
    secret = str(co["tg_webhook_secret"] or "").strip()
    hdr_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(hdr_secret, secret):
        raise HTTPException(403, "Thiếu hoặc sai secret token Telegram.")
    payload = await payload_json(request)
    msg = payload.get("message") or payload.get("edited_message") or {}
    text = str(msg.get("text", "")).strip()[:500]
    chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
    if not text or not chat_id:
        return {"ok": True}
    allowed = {
        c.strip()
        for c in (str(co["tg_director_chat_id"] or "") + "," + str(co["tg_staff_chat_id"] or "")).split(",")
        if c.strip()
    }
    if chat_id not in allowed:
        return {"ok": True}
    if not _rate_ok(f"tg:{co['id']}:{chat_id}", limit=10, window=60):
        return {"ok": True}
    ans, _ = await run_in_threadpool(ask_company_ai, co["id"], text)
    await run_in_threadpool(_send_telegram_raw, co["tg_bot_token"], chat_id, ans)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Settings, Reports CSV, Backup/Restore, Clear Demo (company-scoped)
# ---------------------------------------------------------------------------
@app.get("/api/settings")
def api_settings_get(user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=False)
    cid = user["company_id"]
    with _db_lock, closing(get_conn()) as conn:
        s = {
            r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM settings WHERE company_id=?", (cid,)).fetchall()
        }
        conn.close()
    s["company_code"] = user["company_code"]
    return s


@app.put("/api/settings")
async def api_settings_put(request: Request, user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=True)
    cid = user["company_id"]
    body = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        for k, v in body.items():
            if k == "company_code":
                continue
            conn.execute(
                "INSERT OR REPLACE INTO settings(company_id, key, value) VALUES(?, ?, ?)",
                (cid, str(k), str(v)),
            )
        if body.get("company_name"):
            conn.execute("UPDATE companies SET name=? WHERE id=?", (str(body["company_name"]).strip(), cid))
        write_audit(conn, cid, user, "update", "settings", cid, "Cập nhật cài đặt công ty")
        conn.commit()
        conn.close()
    return {"ok": True}


@app.get("/api/reports/{kind}")
def api_reports_csv(kind: str, user: dict = Depends(get_current_user)):
    require_perm(user, "reports", write=False)
    if kind == "cost":
        require_perm(user, "finance")
    cid = user["company_id"]
    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf)
    with _db_lock, closing(get_conn()) as conn:
        if kind == "stock":
            w.writerow(["Mã", "Thiết bị", "Kho", "Tổng", "Khả dụng", "Đang đi show", "Hỏng"])
            for r in conn.execute(
                "SELECT i.code, i.name, wn.name, st.qty_total, st.qty_avail, st.qty_out, st.qty_broken FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses wn ON wn.id=st.warehouse_id AND wn.company_id=st.company_id WHERE st.company_id=?",
                (cid,),
            ):
                w.writerow([csv_safe(x) for x in r])
        elif kind == "repairs":
            w.writerow(["Mã", "Thiết bị", "SL", "Mô tả lỗi", "Trạng thái", "Chi phí", "Ngày báo"])
            for r in conn.execute(
                "SELECT r.code, i.name, r.qty, r.description, r.status, r.cost, r.created_at FROM repairs r LEFT JOIN items i ON i.id=r.item_id AND i.company_id=r.company_id WHERE r.company_id=?",
                (cid,),
            ):
                w.writerow(
                    [
                        csv_safe(x)
                        for x in (
                            r if get_perms(user["role"]).get("finance", "-") != "-" else [*r[:5], "", r[6]]
                        )
                    ]
                )
        elif kind == "cost":
            w.writerow(["Mã", "Hạng mục", "SL", "Dự toán", "Thực tế", "Nhà cung cấp", "Trạng thái"])
            for r in conn.execute(
                "SELECT code, item_name, qty, est_cost, actual_cost, supplier, status FROM purchases WHERE company_id=?",
                (cid,),
            ):
                w.writerow([csv_safe(x) for x in r])
        elif kind in ("usage", "out"):
            w.writerow(["Mã", "Thiết bị", "Kho", "Đang đi show", "Số lượt xuất", "Tổng SL xuất"])
            for r in conn.execute(
                """SELECT i.code,i.name,w.name,st.qty_out,count(distinct m.ref_id),coalesce(-sum(m.qty),0)
                FROM stock st JOIN items i ON i.id=st.item_id AND i.company_id=st.company_id JOIN warehouses w ON w.id=st.warehouse_id AND w.company_id=st.company_id
                LEFT JOIN stock_moves m ON m.company_id=st.company_id AND m.item_id=i.id AND m.warehouse_id=w.id AND m.mtype='out'
                WHERE st.company_id=? AND (?='usage' OR st.qty_out>0) GROUP BY st.id""",
                (cid, kind),
            ):
                w.writerow([csv_safe(x) for x in r])
        elif kind == "items":
            w.writerow(["Mã", "Tên", "Viết tắt", "Đơn vị", "Tồn tối thiểu"])
            for r in conn.execute(
                "SELECT code, name, abbr, unit, min_stock FROM items WHERE company_id=?", (cid,)
            ):
                w.writerow([csv_safe(x) for x in r])
        else:
            raise HTTPException(404, "Loại báo cáo không hợp lệ.")
        conn.close()
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="g7-{user["company_code"]}-{kind}.csv"'},
    )


@app.get("/api/backup")
def api_backup(user: dict = Depends(get_current_user)):
    require_super(user)
    if not DB_PATH.exists():
        raise HTTPException(404, "Chưa có file cơ sở dữ liệu.")
    tmp = DATA_DIR / f"backup-{secrets.token_hex(6)}.db"
    with _db_lock:
        src_c = get_conn()
        dst_c = sqlite3.connect(str(tmp))
        src_c.backup(dst_c)
        dst_c.close()
        write_audit(
            src_c, user["company_id"], user, "backup_full", "system", 0, "Super Admin full DB backup"
        )
        src_c.commit()
        src_c.close()
    return FileResponse(
        str(tmp),
        filename=f"vg7-full-backup-{now_utc().strftime('%Y%m%d')}.db",
        media_type="application/octet-stream",
        background=BackgroundTask(lambda: tmp.exists() and tmp.unlink()),
    )


@app.get("/api/export")
def api_tenant_export(user: dict = Depends(get_current_user)):
    require_perm(user, "settings", write=True)
    cid = user["company_id"]
    export_tables = [
        "categories",
        "abbrs",
        "warehouses",
        "items",
        "stock",
        "stock_moves",
        "shows",
        "show_items",
        "dispatches",
        "dispatch_items",
        "handovers",
        "handover_items",
        "returns",
        "return_items",
        "repairs",
        "purchases",
        "stocktakes",
        "stocktake_items",
        "alerts",
    ]
    with _db_lock, closing(get_conn()) as conn:
        data = {
            t: rows_to_list(conn.execute(f"SELECT * FROM {t} WHERE company_id=?", (cid,)).fetchall())
            for t in export_tables
        }
        data["users"] = [
            serialize_user(r)
            for r in conn.execute("SELECT * FROM users WHERE company_id=?", (cid,)).fetchall()
        ]
        write_audit(conn, cid, user, "export", "system", 0, "Tenant JSON export")
        conn.commit()
        conn.close()
    return Response(
        json.dumps(data, ensure_ascii=False),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="vg7-{user["company_code"]}-export.json"'},
    )


# ---------------------------------------------------------------------------
# SUPER ADMIN (Owner only — manages ALL companies, subscriptions, payments, devices & keys)
# ---------------------------------------------------------------------------
def require_super(user: dict[str, Any]) -> None:
    if not user.get("is_super"):
        raise HTTPException(403, "Chỉ tài khoản Admin chủ phần mềm mới có quyền truy cập trang này.")


@app.get("/api/super/companies")
def api_super_companies(user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        rows = conn.execute(
            """SELECT c.*,
               (SELECT COUNT(*) FROM users u WHERE u.company_id=c.id) user_count,
               (SELECT COALESCE(SUM(p.amount),0) FROM payments p WHERE p.company_id=c.id AND p.status='paid') total_paid
               FROM companies c ORDER BY c.id DESC"""
        ).fetchall()
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("tg_bot_token", None)
        d.pop("ai_api_key", None)
        d.pop("tg_webhook_secret", None)
        d["remaining_seconds"] = remaining_seconds(d.get("expires_at") or "")
        out.append(d)
    return out


@app.post("/api/super/companies")
async def api_super_company_create(request: Request, user: dict = Depends(get_current_user)):
    require_super(user)
    b = await payload_json(request)
    name = str(b.get("name", "")).strip()
    code = clean_company_code(b.get("code", ""))
    dir_user = str(b.get("director_username", "")).strip()
    dir_name = str(b.get("director_name", "")).strip() or "Giám đốc"
    dir_pin = str(b.get("director_pin", "")).strip()
    phone = str(b.get("phone", "")).strip()
    days = max(0, int(b.get("duration_days", 30) or 0))
    price = max(0, int(b.get("price", 0) or 0))
    if not name or not code or not dir_user or len(dir_pin) < 6:
        raise HTTPException(
            400, "Nhập tên công ty, mã công ty, tài khoản giám đốc và mật khẩu tối thiểu 6 ký tự."
        )
    expires_at = fmt_iso(now_utc() + timedelta(days=days)) if days > 0 else ""
    with _db_lock, closing(get_conn()) as conn:
        try:
            cur = conn.execute(
                "INSERT INTO companies(code, name, phone, active, created_at, duration_days, expires_at, auto_lock) VALUES(?,?,?,1,?,?,?,1)",
                (code, name, phone, fmt_dt(), days, expires_at),
            )
            cid = cur.lastrowid
        except sqlite3.IntegrityError:
            conn.close()
            raise HTTPException(400, f"Mã công ty '{code}' đã tồn tại.")
        seed_company_defaults(conn, cid, name, phone)
        conn.execute(
            "INSERT INTO users(company_id, username, full_name, role, phone, pin, active, created_at, duration_days, expires_at, auto_lock) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (cid, dir_user, dir_name, "director", phone, hash_pin(dir_pin), 1, fmt_dt(), 0, "", 0),
        )
        if price > 0:
            conn.execute(
                "INSERT INTO payments(company_id, amount, status, method, package_name, note, paid_at, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    cid,
                    price,
                    "paid",
                    "transfer",
                    f"Gói {days or 'vĩnh viễn'} ngày",
                    "Thanh toán khi khởi tạo",
                    fmt_dt(),
                    fmt_dt(),
                ),
            )
        conn.commit()
        conn.close()
    return {"ok": True, "id": cid, "code": code}


@app.post("/api/super/companies/{cid}/extend")
async def api_super_company_extend(cid: int, request: Request, user: dict = Depends(get_current_user)):
    require_super(user)
    b = await payload_json(request)
    days = int(b.get("days", 30) or 0)
    with _db_lock, closing(get_conn()) as conn:
        co = conn.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        if not co:
            conn.close()
            raise HTTPException(404, "Không tìm thấy công ty.")
        if days < 0:
            raise HTTPException(400, "Số ngày phải không âm.")
        if days == 0:
            conn.execute(
                "UPDATE companies SET duration_days=0, expires_at='', active=1, locked_reason='' WHERE id=?",
                (cid,),
            )
        else:
            cur_exp = parse_iso(co["expires_at"]) if co["expires_at"] else None
            base = cur_exp if (cur_exp and cur_exp > now_utc()) else now_utc()
            new_exp = fmt_iso(base + timedelta(days=days))
            conn.execute(
                "UPDATE companies SET duration_days=?, expires_at=?, active=1, locked_reason='', auto_lock=1 WHERE id=?",
                (days, new_exp, cid),
            )
        conn.commit()
        conn.close()
    return {"ok": True}


@app.post("/api/super/companies/{cid}/toggle-lock")
def api_super_company_lock(cid: int, user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        co = conn.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        if not co:
            conn.close()
            raise HTTPException(404, "Không tìm thấy công ty.")
        if cid == user["company_id"]:
            raise HTTPException(400, "Không thể tự khóa công ty chủ.")
        new_active = 0 if co["active"] else 1
        conn.execute(
            "UPDATE companies SET active=?, locked_reason=? WHERE id=?",
            (new_active, "manual" if new_active == 0 else "", cid),
        )
        if new_active == 0:
            conn.execute("DELETE FROM sessions WHERE company_id=?", (cid,))
        conn.commit()
        conn.close()
    return {"ok": True, "active": new_active}


@app.get("/api/super/companies/{cid}/users")
def api_super_company_users(cid: int, user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        rows = conn.execute("SELECT * FROM users WHERE company_id=? ORDER BY id DESC", (cid,)).fetchall()
        keys = rows_to_list(
            conn.execute(
                "SELECT * FROM device_keys WHERE company_id=? AND used=0 ORDER BY id DESC", (cid,)
            ).fetchall()
        )
        conn.close()
    return {"users": [serialize_user(r) for r in rows], "unused_keys": keys}


@app.post("/api/super/users/{uid}/reset-device")
def api_super_reset_device(uid: int, user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        conn.execute("DELETE FROM device_keys WHERE user_id=?", (uid,))
        conn.execute(
            "UPDATE users SET bound_device_id='', bound_device_name='', bound_at='' WHERE id=?", (uid,)
        )
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        conn.commit()
        conn.close()
    return {"ok": True}


@app.post("/api/super/users/{uid}/generate-key")
def api_super_generate_key(uid: int, user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        u = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u:
            conn.close()
            raise HTTPException(404, "Không tìm thấy tài khoản.")
        conn.execute("DELETE FROM device_keys WHERE user_id=? AND used=0", (uid,))
        code = "VG7-" + secrets.token_hex(12).upper()
        conn.execute(
            "INSERT INTO device_keys(key_code, user_id, company_id, used, created_at) VALUES(?,?,?,0,?)",
            (code, uid, u["company_id"], fmt_dt()),
        )
        conn.commit()
        conn.close()
    return {"ok": True, "key_code": code, "username": u["username"]}


@app.put("/api/super/users/{uid}")
async def api_super_update_user(uid: int, request: Request, user: dict = Depends(get_current_user)):
    require_super(user)
    b = await payload_json(request)
    with _db_lock, closing(get_conn()) as conn:
        if uid == user["id"] and "active" in b and not b["active"]:
            raise HTTPException(400, "Không thể tự khóa.")
        if "active" in b:
            act = 1 if b["active"] else 0
            conn.execute("UPDATE users SET active=?, locked_reason='' WHERE id=?", (act, uid))
            if act == 0:
                conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        if b.get("pin"):
            if len(str(b["pin"]).strip()) < 6:
                raise HTTPException(400, "Mật khẩu quá ngắn.")
            conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            conn.execute("UPDATE users SET pin=? WHERE id=?", (hash_pin(str(b["pin"]).strip()), uid))
        conn.commit()
        conn.close()
    return {"ok": True}


@app.delete("/api/super/users/{uid}")
def api_super_delete_user(uid: int, user: dict = Depends(get_current_user)):
    require_super(user)
    if uid == user["id"]:
        raise HTTPException(400, "Không thể tự xoá tài khoản chủ phần mềm.")
    with _db_lock, closing(get_conn()) as conn:
        target = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not target:
            raise HTTPException(404, "Không tìm thấy tài khoản.")
        prevent_orphans(conn, target["company_id"], "users", uid)
        conn.execute("DELETE FROM device_keys WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM users WHERE id=?", (uid,))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        conn.commit()
        conn.close()
    return {"ok": True}


@app.get("/api/super/payments")
def api_super_payments(user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT p.*, c.code company_code, c.name company_name FROM payments p LEFT JOIN companies c ON c.id=p.company_id ORDER BY p.id DESC LIMIT 200"
            ).fetchall()
        )
        conn.close()
    return rows


@app.post("/api/super/payments")
async def api_super_payment_create(request: Request, user: dict = Depends(get_current_user)):
    require_super(user)
    b = await payload_json(request)
    cid = int(b.get("company_id") or 0)
    amount = max(0, int(b.get("amount") or 0))
    status = str(b.get("status") or "paid")
    if not cid or amount <= 0:
        raise HTTPException(400, "Chọn công ty và nhập số tiền hợp lệ.")
    with _db_lock, closing(get_conn()) as conn:
        conn.execute(
            "INSERT INTO payments(company_id, amount, status, method, package_name, note, paid_at, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                cid,
                amount,
                status,
                str(b.get("method") or "transfer"),
                str(b.get("package_name") or ""),
                str(b.get("note") or ""),
                fmt_dt() if status == "paid" else "",
                fmt_dt(),
            ),
        )
        conn.commit()
        conn.close()
    return {"ok": True}


@app.delete("/api/super/payments/{pid}")
def api_super_payment_delete(pid: int, user: dict = Depends(get_current_user)):
    require_super(user)
    with _db_lock, closing(get_conn()) as conn:
        conn.execute("DELETE FROM payments WHERE id=?", (pid,))
        conn.commit()
        conn.close()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Static frontend + SPA fallback
# ---------------------------------------------------------------------------
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/{full_path:path}")
def serve_spa(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(404, "API không tồn tại.")
    target = WEB_DIR / full_path
    if full_path and target.is_file() and WEB_DIR in target.resolve().parents:
        return FileResponse(str(target))
    return FileResponse(str(WEB_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run("server:app", host="127.0.0.1", port=port, reload=False)
