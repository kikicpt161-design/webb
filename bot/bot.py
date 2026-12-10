# ==============================================================================
# HAK CIPTA JOCELYN STORE / OWNER HANS LIEBERT @HANVIP
# DILARANG JUAL SCRIPT ATAU UBAH SCRIPT
# ==============================================================================

import os
import io
import re
import json
import uuid
import html
import random
import asyncio
from functools import wraps
import logging
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Message,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    FSInputFile,
)
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from dotenv import load_dotenv
import qrcode

from database import (
    get_db,
    init_db,
    upsert_user,
    get_user_balance,
    add_user_balance,
    deduct_user_balance,
    seed_default_products_if_empty,
    claim_stock_for_bot,
)
from preorder import DAILY_LIMIT, remaining_quota, allocate_preorders, buy_preorder, next_delivery
from store_reports import orders_page, payments_page, restock_page, restock_needs
from parser import _clean_field_token, _extract_stock_pairs, parse_stock_flexible
from payinaja import PayinajaClient, extract_qris_info

load_dotenv()
init_db()
seed_default_products_if_empty()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("autostore_v5")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
FORCE_JOIN_CHANNEL = os.getenv("FORCE_JOIN_CHANNEL", "")
LOG_CHANNEL = os.getenv("LOG_CHANNEL", "")
STORE_NAME = os.getenv("STORE_NAME", "RAFKY STORE")
OWNER_CONTACT = os.getenv("OWNER_CONTACT", "").strip()
ADMIN_CONTACT_HTML = (html.escape(OWNER_CONTACT) if OWNER_CONTACT else f'<a href="tg://user?id={ADMIN_ID}">Admin {html.escape(STORE_NAME)}</a>')
MANUAL_QRIS_IMAGE = os.getenv("MANUAL_QRIS_IMAGE", "").strip()
BANNER_URL = os.getenv("BANNER_URL", "").strip()
ORDER_TIMEOUT_MINUTES = int(os.getenv("ORDER_TIMEOUT_MINUTES", "15"))
AUTO_BACKUP_HOURS = int(os.getenv("AUTO_BACKUP_HOURS", "6"))
BACKUP_TARGET = os.getenv("BACKUP_TARGET", "admin").strip().lower()
DAILY_SCHEDULE_TIME = os.getenv("DAILY_SCHEDULE_TIME", "00:00").strip()


def _env_flag(key: str, default: bool = True) -> bool:
    raw = os.getenv(key, "1" if default else "0").strip().lower()
    return raw in {"1", "true", "yes", "on", "ya"}


RESTOCK_NOTIFY_LOG = _env_flag("RESTOCK_NOTIFY_LOG", True)
RESTOCK_NOTIFY_USERS = _env_flag("RESTOCK_NOTIFY_USERS", False)
WIB = ZoneInfo("Asia/Jakarta")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)
payinaja = PayinajaClient()

active_pollers: dict[str, asyncio.Task] = {}
qr_messages: dict[str, tuple[int, int]] = {}
user_catalog_state: dict[int, tuple[str, int]] = {}
PAGE_SIZE = 10
USER_LIST_PAGE_SIZE = 15

EXCLUDED_DIRS = {"venv", ".venv", "env", ".env_dir", "__pycache__", ".git", ".pytest_cache", "node_modules"}
EXCLUDED_EXTS = {".pyc", ".pyo", ".log", ".tmp", ".bak"}

STOCK_FORMAT_PRESETS: dict[str, tuple[str, str]] = {
    "1": ("pipe_only", "Email|Password"),
    "email_pass": ("pipe_only", "Email|Password"),
    "2": ("pipe_only", "Email|Password|Akses"),
    "email_pass_akses": ("pipe_only", "Email|Password|Akses"),
    "3": ("pipe_only", "Email|Password|Refresh-token|Client-id"),
    "oauth_4": ("pipe_only", "Email|Password|Refresh-token|Client-id"),
    "4": ("pipe_only", "Email|Password|Refresh-token|Client-id|Akses"),
    "oauth_5": ("pipe_only", "Email|Password|Refresh-token|Client-id|Akses"),
    "auto": ("auto", ""),
    "pipe_only": ("pipe_only", ""),
    "key_value": ("key_value", ""),
}


def resolve_stock_format_choice(raw_choice: str) -> tuple[str, str]:
    txt = (raw_choice or "").strip()
    key_low = txt.lower()
    if key_low in STOCK_FORMAT_PRESETS:
        return STOCK_FORMAT_PRESETS[key_low]
    if "|" in txt or ":" in txt:
        clean_lbl = "|".join(p.strip() for p in txt.replace(":", "|").split("|") if p.strip())
        return "pipe_only", clean_lbl
    return "auto", txt


def normalize_stock_line(raw_line: str, delivery_label: str = "") -> str:
    pairs = _extract_stock_pairs(raw_line, delivery_label)
    if not pairs:
        return (raw_line or "").strip()
    return "|".join(val for _, val in pairs if val)


def format_stock_delivery(raw_data: str, delivery_label: str = "", stock_format: str = "auto") -> str:
    s = (raw_data or "").strip()
    if not s:
        return "• Data Akun : -"

    pairs = _extract_stock_pairs(s, delivery_label)
    joined_pipe = "|".join(val for _, val in pairs if val) if pairs else _clean_field_token(s)

    # Khusus format panjang ber-pipe (seperti akun Outlook) digabung utuh agar mudah langsung di-copy
    if (stock_format or "").strip().lower() == "pipe_only" and len(pairs) >= 3:
        return f"• Akun : <code>{html.escape(joined_pipe)}</code>"

    if not pairs:
        return f"• Data Akun : <code>{html.escape(joined_pipe)}</code>"

    lines = []
    for col_name, val in pairs:
        lines.append(f"• {html.escape(col_name)} : <code>{html.escape(val)}</code>")
    return "\n".join(lines)


def _save_env_key(key: str, value: str):
    env_path = os.path.join(os.getcwd(), ".env")
    if os.path.isfile(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            updated = False
            new_lines = []
            for ln in lines:
                if ln.startswith(f"{key}="):
                    new_lines.append(f'{key}="{value}"')
                    updated = True
                else:
                    new_lines.append(ln)
            if not updated:
                new_lines.append(f'{key}="{value}"')
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("\n".join(new_lines) + "\n")
        except Exception as e:
            logger.warning("Gagal simpan %s ke .env: %s", key, e)


def get_manual_qris_source() -> str:
    return MANUAL_QRIS_IMAGE.strip()


def set_manual_qris_source(val: str):
    global MANUAL_QRIS_IMAGE
    MANUAL_QRIS_IMAGE = val.strip()
    _save_env_key("MANUAL_QRIS_IMAGE", MANUAL_QRIS_IMAGE)


def set_restock_notify_flag(target: str, enabled: bool):
    global RESTOCK_NOTIFY_LOG, RESTOCK_NOTIFY_USERS
    if target == "log":
        RESTOCK_NOTIFY_LOG = bool(enabled)
        _save_env_key("RESTOCK_NOTIFY_LOG", "1" if RESTOCK_NOTIFY_LOG else "0")
    elif target == "users":
        RESTOCK_NOTIFY_USERS = bool(enabled)
        _save_env_key("RESTOCK_NOTIFY_USERS", "1" if RESTOCK_NOTIFY_USERS else "0")


def mask_username(username: str | None) -> str:
    if not username:
        return "tanpa_usn"
    u = username.lstrip("@").strip()
    if not u:
        return "tanpa_usn"
    if len(u) <= 2:
        return f"@{u[0]}***"
    if len(u) <= 4:
        return f"@{u[0]}***{u[-1]}"
    return f"@{u[:2]}***{u[-2:]}"


def mask_user_id(user_id: int | str) -> str:
    s = str(user_id).strip()
    if len(s) <= 4:
        return f"{s[:1]}***{s[-1:]}" if len(s) > 1 else "***"
    return f"{s[:3]}***{s[-4:]}"


def _ensure_unique_code_column():
    try:
        with get_db() as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()]
            if "unique_code" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN unique_code INTEGER")
    except Exception as e:
        logger.warning("Gagal cek/tambah kolom unique_code: %s", e)


_ensure_unique_code_column()


def create_full_project_backup_zip() -> tuple[bytes, str, dict]:
    base_dir = os.path.abspath(os.getcwd())
    ts_str = datetime.now(WIB).strftime("%Y%m%d_%H%M%S")
    zip_name = f"full_backup_{ts_str}.zip"

    buf = io.BytesIO()
    file_count = 0
    total_bytes = 0
    included_sample: list[str] = []

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith(".")]
            for fname in sorted(files):
                if fname.startswith("full_backup_") and fname.endswith(".zip"):
                    continue
                _, ext = os.path.splitext(fname.lower())
                if ext in EXCLUDED_EXTS:
                    continue

                full_path = os.path.join(root, fname)
                rel_path = os.path.relpath(full_path, base_dir).replace("\\", "/")
                try:
                    zf.write(full_path, arcname=rel_path)
                    sz = os.path.getsize(full_path)
                    file_count += 1
                    total_bytes += sz
                    if len(included_sample) < 12:
                        included_sample.append(rel_path)
                except Exception as e:
                    logger.warning("Lewati file backup %s: %s", rel_path, e)

    buf.seek(0)
    stats = {
        "files": file_count,
        "size_kb": max(1, total_bytes // 1024),
        "sample": included_sample,
    }
    return buf.getvalue(), zip_name, stats


def restore_full_project_zip(zip_bytes: bytes) -> dict:
    base_dir = os.path.abspath(os.getcwd())
    restored = 0
    skipped = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").lstrip("/")
            if not rel or rel.startswith(".."):
                skipped += 1
                continue

            parts = [p for p in rel.split("/") if p]
            if any(p in EXCLUDED_DIRS for p in parts[:-1]):
                skipped += 1
                continue

            dest_path = os.path.abspath(os.path.join(base_dir, *parts))
            if not dest_path.startswith(base_dir + os.sep) and dest_path != base_dir:
                skipped += 1
                continue

            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(zf.read(info.filename))
            restored += 1

    try:
        init_db()
    except Exception as e:
        logger.warning("Init DB setelah restore: %s", e)

    return {"restored": restored, "skipped": skipped}


class UserStates(StatesGroup):
    issue_description = State()
    product_quantity = State()
    deposit_custom_amount = State()


class AdminStates(StatesGroup):
    add_saldo_user = State()
    add_saldo_amount = State()
    search_user_query = State()
    set_manual_qris = State()

    add_prod_code = State()
    add_prod_name = State()
    add_prod_desc = State()
    add_prod_price = State()
    add_prod_format = State()
    add_prod_label = State()

    edit_prod_field = State()
    edit_prod_format_preset = State()
    add_var_name = State()
    add_var_price = State()

    add_stock_data = State()
    edit_stock_item = State()

    announce_target = State()
    announce_text = State()
    restore_waiting_file = State()


def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID


def now_wib_str() -> str:
    return datetime.now(WIB).strftime("%d %B %Y pukul %H.%M")


def now_clock_str() -> str:
    return datetime.now(WIB).strftime("%I:%M:%S %p")


def make_qr_bytes(qr_string: str) -> bytes:
    img = qrcode.make(qr_string)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


async def delete_qr_message(order_id: str, fallback_chat_id: int | None = None, fallback_msg_id: int | None = None):
    pair = qr_messages.pop(order_id, None)
    chat_id = pair[0] if pair else fallback_chat_id
    msg_id = pair[1] if pair else fallback_msg_id
    if chat_id and msg_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass


def generate_unique_code_1_100() -> int:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT unique_code FROM orders
            WHERE status = 'pending'
              AND payment_method = 'qris'
              AND unique_code IS NOT NULL
            """
        ).fetchall()
    used = {int(r["unique_code"]) for r in rows if r["unique_code"] is not None}
    available = [n for n in range(1, 101) if n not in used]
    if available:
        return random.choice(available)
    return random.randint(1, 100)


async def is_user_joined(user_id: int) -> bool | None:
    if is_admin(user_id) or not FORCE_JOIN_CHANNEL:
        return True
    try:
        member = await bot.get_chat_member(chat_id=FORCE_JOIN_CHANNEL, user_id=user_id)
        return member.status in {"member", "administrator", "creator"} or (
            member.status == "restricted" and member.is_member
        )
    except TelegramAPIError as exc:
        logger.warning("Verifikasi grup %s gagal: %s", FORCE_JOIN_CHANNEL, type(exc).__name__)
        return None


def force_join_keyboard() -> InlineKeyboardMarkup:
    clean_ch = FORCE_JOIN_CHANNEL.lstrip("@")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"Gabung @{clean_ch}", url=f"https://t.me/{clean_ch}")],
            [InlineKeyboardButton(text="✅ Saya Sudah Join", callback_data="check_join")],
        ]
    )


async def require_group_membership(handler, event, data):
    if not event.from_user:
        return
    joined = await is_user_joined(event.from_user.id)
    if joined:
        return await handler(event, data)
    prompt = (f"Gabung ke grup {FORCE_JOIN_CHANNEL} untuk membuka toko. "
              "Setelah bergabung, tekan ✅ Saya Sudah Join.")
    if joined is None:
        prompt = (f"Keanggotaan di {FORCE_JOIN_CHANNEL} belum bisa diverifikasi. "
                  "Kalau sudah bergabung, coba lagi sebentar atau hubungi admin.")
    if isinstance(event, CallbackQuery):
        if event.data == "check_join":
            await event.answer(prompt, show_alert=True)
            return
        await event.answer()
        message = event.message
    else:
        message = event
    if isinstance(message, Message):
        await message.answer(prompt, reply_markup=force_join_keyboard())


router.message.middleware(require_group_membership)
router.callback_query.middleware(require_group_membership)


def get_stock_stats(product_id: int, variant_id: int | None = None) -> tuple[int, int, int]:
    with get_db() as conn:
        if variant_id is None:
            avail = conn.execute(
                "SELECT COUNT(*) AS c FROM stock_items WHERE product_id = ? AND variant_id IS NULL AND status = 'available'",
                (product_id,),
            ).fetchone()["c"]
            sold = conn.execute(
                "SELECT COUNT(*) AS c FROM stock_items WHERE product_id = ? AND variant_id IS NULL AND status = 'sold'",
                (product_id,),
            ).fetchone()["c"]
        else:
            avail = conn.execute(
                "SELECT COUNT(*) AS c FROM stock_items WHERE product_id = ? AND variant_id = ? AND status = 'available'",
                (product_id, variant_id),
            ).fetchone()["c"]
            sold = conn.execute(
                "SELECT COUNT(*) AS c FROM stock_items WHERE product_id = ? AND variant_id = ? AND status = 'sold'",
                (product_id, variant_id),
            ).fetchone()["c"]
        avail_i = int(avail or 0)
        sold_i = int(sold or 0)
        return avail_i, sold_i, avail_i + sold_i


def fetch_catalog_products(mode: str = "all") -> list:
    with get_db() as conn:
        if mode == "popular":
            return conn.execute(
                "SELECT * FROM products WHERE is_active = 1 AND is_popular = 1 ORDER BY sold_count DESC, name COLLATE NOCASE ASC"
            ).fetchall()
        if mode == "flash":
            return conn.execute(
                "SELECT * FROM products WHERE is_active = 1 AND is_flash_sale = 1 ORDER BY name COLLATE NOCASE ASC"
            ).fetchall()
        return conn.execute(
            "SELECT * FROM products WHERE is_active = 1 ORDER BY id"
        ).fetchall()


def bottom_reply_keyboard(user_id: int = 0, page: int = 1, mode: str = "all") -> ReplyKeyboardMarkup:
    products = fetch_catalog_products(mode)
    total_items = len(products)
    total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))

    start_idx = (page - 1) * PAGE_SIZE + 1
    end_idx = min(total_items, page * PAGE_SIZE)

    rows: list[list[KeyboardButton]] = [
        [
            KeyboardButton(text="🛒 Katalog"),
            KeyboardButton(text="💰 Deposit"),
            KeyboardButton(text="👤 Akun & Saldo"),
        ]
    ]

    if total_items > 0 and start_idx <= end_idx:
        nums = [str(n) for n in range(start_idx, end_idx + 1)]
        for i in range(0, len(nums), 5):
            rows.append([KeyboardButton(text=x) for x in nums[i : i + 5]])

    rows.append([KeyboardButton(text="📦 Pesanan Saya"), KeyboardButton(text="🧾 Riwayat Pembayaran")])
    rows.append([
        KeyboardButton(text="📜 Riwayat"),
        KeyboardButton(text="🔄 Refresh"),
    ])
    if is_admin(user_id):
        rows.append([KeyboardButton(text="⚙️ Panel Admin")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def build_catalog_view(page: int = 1, mode: str = "all") -> tuple[str, InlineKeyboardMarkup]:
    products = fetch_catalog_products(mode)
    total_items = len(products)
    total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))

    start = (page - 1) * PAGE_SIZE
    end = start + PAGE_SIZE
    slice_prods = products[start:end]

    title_map = {
        "all": "KATALOG PRODUK",
        "popular": "🔥 PRODUK POPULER",
        "flash": "⚡ FLASH SALE",
    }

    lines = [title_map.get(mode, "KATALOG PRODUK"), ""]
    if not slice_prods:
        lines.append("Belum ada produk pada kategori ini.")
    else:
        for idx, p in enumerate(slice_prods, start=start + 1):
            avail, _, _ = get_stock_stats(p["id"], None)
            if p["has_variants"]:
                with get_db() as conn:
                    vars_rows = conn.execute(
                        "SELECT id FROM product_variants WHERE product_id = ?", (p["id"],)
                    ).fetchall()
                avail = sum(get_stock_stats(p["id"], v["id"])[0] for v in vars_rows)
            tag = ""
            if p["is_flash_sale"]:
                tag += " ⚡"
            if p["is_grosir"]:
                tag += " 📦"
            lines.append(f"[{idx}]. {p['name']} ( {avail} ){tag}")

    lines.append("")
    lines.append(f"📄 Halaman {page} / {total_pages}")
    lines.append(f"🕒 {now_clock_str()}")

    page_row: list[InlineKeyboardButton] = []
    if total_pages > 1:
        if page > 1:
            page_row.append(InlineKeyboardButton(text="<", callback_data=f"cat:{mode}:{page - 1}"))
        page_row.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data=f"cat:{mode}:{page}"))
        if page < total_pages:
            page_row.append(InlineKeyboardButton(text=">", callback_data=f"cat:{mode}:{page + 1}"))
    else:
        page_row.append(InlineKeyboardButton(text=f"1/{total_pages}", callback_data=f"cat:{mode}:1"))

    kb_rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="↻ Perbarui", callback_data=f"cat:{mode}:{page}")],
        page_row,
    ]
    if mode != "all":
        kb_rows.append([InlineKeyboardButton(text="« Kembali", callback_data="cat:all:1")])

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


def build_product_detail_view(product_id: int, variant_id: int | None = None, qty: int = 1, user_id: int | None = None) -> tuple[str, InlineKeyboardMarkup] | None:
    with get_db() as conn:
        p = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,)).fetchone()
        if not p:
            return None
        variants = conn.execute(
            "SELECT * FROM product_variants WHERE product_id = ? ORDER BY id ASC", (product_id,)
        ).fetchall()

    var_label = ""
    if variants:
        if variant_id is None:
            variant_id = variants[0]["id"]
        cur_var = next((v for v in variants if v["id"] == variant_id), variants[0])
        variant_id = cur_var["id"]
        unit_price = int(cur_var["price"])
        var_label = f" ({cur_var['name']})"
        avail, sold, total = get_stock_stats(product_id, variant_id)
    else:
        variant_id = None
        unit_price = int(p["price"])
        avail, sold, total = get_stock_stats(product_id, None)

    remaining = DAILY_LIMIT
    if not avail and user_id is not None:
        with get_db() as conn:
            remaining = remaining_quota(conn, user_id, datetime.now(WIB))
    qty = min(max(1, qty), avail or remaining)
    total_price = unit_price * qty
    desc_text = p["description"].strip() if p["description"] else "Akun digital otomatis + garansi sesuai deskripsi"

    text = (
        "╔══════════════════════════════\n"
        f"• Produk : <b>{p['name']}{var_label}</b>\n"
        f"• Kode : <code>{p['code']}</code>\n"
        f"• Sisa Stok : {avail}\n"
        f"• Stok Terjual : {sold}\n"
        f"• Total Stok : {total}\n"
        f"• Desk : {desc_text}\n"
        "╚══════════════════════════════\n\n"
        "╔══════════════════════════════\n"
        f"• Jumlah : {qty}\n"
        f"• Harga : Rp. {unit_price:,}\n"
        f"• Total Harga : Rp. {total_price:,}\n"
        "╚══════════════════════════════\n\n"
        f"Current Date: {now_clock_str()}"
    )

    if avail == 0 and unit_price > 0:
        text += "\n\nSaldo dipotong saat PO. Pesanan dikirim saat seluruh unit tersedia, sesuai antrean."
        text += f"\nSisa kuota PO: {remaining}/{DAILY_LIMIT} unit. Reset pukul 12.00 siang WIB."
    var_id_cb = variant_id or 0
    rows: list[list[InlineKeyboardButton]] = []

    if len(variants) > 1:
        v_btns = [
            InlineKeyboardButton(
                text=("✅ " if v["id"] == variant_id else "") + v["name"],
                callback_data=f"pview:{product_id}:{v['id']}:{qty}",
            )
            for v in variants
        ]
        for i in range(0, len(v_btns), 2):
            rows.append(v_btns[i : i + 2])

    rows.append([
        InlineKeyboardButton(text="➖", callback_data=f"pqty:{product_id}:{var_id_cb}:{qty}:dec"),
        InlineKeyboardButton(text=f"✏️ Ketik jumlah ({qty})", callback_data=f"qtyinput:{product_id}:{var_id_cb}"),
        InlineKeyboardButton(text="🔄", callback_data=f"pview:{product_id}:{var_id_cb}:{qty}"),
        InlineKeyboardButton(text="➕", callback_data=f"pqty:{product_id}:{var_id_cb}:{qty}:inc"),
    ])

    if not avail and remaining > 1:
        rows.append([InlineKeyboardButton(text=f"Maks · {remaining} unit", callback_data=f"pview:{product_id}:{var_id_cb}:{remaining}")])

    if avail > 0:
        rows.append([
            InlineKeyboardButton(text="Buy ( Saldo )", callback_data=f"obuy:bal:{product_id}:{var_id_cb}:{qty}"),
            InlineKeyboardButton(text="Buy ( Now )", callback_data=f"obuy:qris:{product_id}:{var_id_cb}:{qty}"),
        ])
    else:
        if unit_price > 0 and qty > 0:
            rows.append([InlineKeyboardButton(
                text=f"PO {qty} unit · Bayar Rp {total_price:,} (Saldo)",
                callback_data=f"po:{product_id}:{var_id_cb}:{unit_price}:{qty}:{uuid.uuid4().hex[:12]}",
            )])
        rows.append([
            InlineKeyboardButton(text="🔔 Notif Restok", callback_data=f"restock:{product_id}:{var_id_cb}"),
        ])

    rows.append([InlineKeyboardButton(text="« Kembali", callback_data="cat:all:1")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_deposit_view(amount: int = 5000, user_id: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    amount = max(1, int(amount))
    text = f"Isi saldo belanja: Rp {amount:,}. Nominal isi saldo dikreditkan penuh."
    with get_db() as conn:
        access = checkout_access(conn, user_id)
    if access == "pending":
        text += "\n\nBayar akses Rp50.000 sekali untuk beli dan PO tanpa persetujuan admin. Biaya akses tidak menambah saldo."
    elif access == "revoked":
        text += "\n\nAkses dicabut. Hubungi admin untuk persetujuan ulang."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕", callback_data=f"dep:adj:{amount}:inc"),
                InlineKeyboardButton(text="✏️", callback_data="dep:custom"),
                InlineKeyboardButton(text="➖", callback_data=f"dep:adj:{amount}:dec"),
            ],
            [
                InlineKeyboardButton(text="Isi saldo (QRIS)", callback_data=f"dep:qris:{amount}"),
                InlineKeyboardButton(text="Isi saldo (manual)", callback_data=f"dep:manual:{amount}"),
            ],
        ]
    )
    if access == "pending":
        kb.inline_keyboard.append([InlineKeyboardButton(text="Bayar akses Rp50.000", callback_data="fee:create")])
    return text, kb


def admin_menu_keyboard() -> InlineKeyboardMarkup:
    any_on = RESTOCK_NOTIFY_LOG or RESTOCK_NOTIFY_USERS
    notif_label = f"🔔 Notif Stok: {'ON' if any_on else 'OFF'}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Persetujuan beli", callback_data="approval:list"),
                InlineKeyboardButton(text="Konfirmasi deposit manual", callback_data="adm:manual_deposit"),
            ],
            [
                InlineKeyboardButton(text="Pembeli disetujui", callback_data="buyers:list:0"),
                InlineKeyboardButton(text="Pembeli dicabut", callback_data="buyers:revoked:0"),
            ],
            [
                InlineKeyboardButton(text="📋 Daftar PO", callback_data="po_list:0"),
                InlineKeyboardButton(text="🔔 Kebutuhan Restok", callback_data="report:restock:0"),
            ],
            [
                InlineKeyboardButton(text="💵 Add Saldo User", callback_data="adm:add_saldo"),
                InlineKeyboardButton(text="📢 Kirim Pengumuman", callback_data="adm:announce"),
            ],
            [
                InlineKeyboardButton(text="👥 List ID & USN", callback_data="adm:users:1"),
                InlineKeyboardButton(text="🔎 Cari ID / USN", callback_data="adm:search_user"),
            ],
            [
                InlineKeyboardButton(text="➕ Tambah Produk", callback_data="adm:add_prod"),
                InlineKeyboardButton(text="📦 Kelola Produk", callback_data="adm:list_prod"),
            ],
            [
                InlineKeyboardButton(text="📥 Tambah Stok", callback_data="adm:pick_stock_prod"),
                InlineKeyboardButton(text="✏️ Edit / Hapus Stok", callback_data="adm:pick_edit_stock"),
            ],
            [
                InlineKeyboardButton(text=notif_label, callback_data="adm:restock_cfg"),
                InlineKeyboardButton(text="🖼️ Atur QRIS Manual", callback_data="adm:set_qris"),
            ],
            [
                InlineKeyboardButton(text="💾 Backup Sekarang", callback_data="adm:backup_now"),
                InlineKeyboardButton(text="♻️ Restore Backup", callback_data="adm:restore_ask"),
            ],
            [
                InlineKeyboardButton(text="📊 Statistik Ringkas", callback_data="adm:stats"),
                InlineKeyboardButton(text="🧾 Rekap Harian", callback_data="adm:rekap_now"),
            ],
        ]
    )


def build_stock_format_picker_text(step_label: str = "FORMAT STOK") -> str:
    return (
        f"🧩 <b>{step_label}</b>\n\n"
        "Pilih varian format stok atau ketik format <b>custom</b> sendiri:\n"
        "• <code>1</code> → <code>Email|Password</code>\n"
        "• <code>2</code> → <code>Email|Password|Akses</code>\n"
        "• <code>3</code> → <code>Email|Password|Refresh-token|Client-id</code>\n"
        "• <code>4</code> → <code>Email|Password|Refresh-token|Client-id|Akses</code>\n"
        "• <b>Custom</b> → ketik sendiri pakai <code>|</code> (contoh: <code>Email|Password|Pin</code>)\n"
        "• Mode umum → <code>auto</code>, <code>pipe_only</code>, atau <code>key_value</code>"
    )


def build_restock_notify_view() -> tuple[str, InlineKeyboardMarkup]:
    log_status = "🟢 ON" if RESTOCK_NOTIFY_LOG else "🔴 OFF"
    usr_status = "🟢 ON" if RESTOCK_NOTIFY_USERS else "🔴 OFF"
    text = (
        "🔔 <b>PENGATURAN NOTIFIKASI TAMBAH STOK</b>\n\n"
        "Atur apakah bot perlu mengirim notifikasi otomatis setiap admin/owner menambahkan stok baru:\n\n"
        f"• Channel Log (<code>{LOG_CHANNEL or '-'}</code>) : <b>{log_status}</b>\n"
        f"• Broadcast Semua User / Buyer : <b>{usr_status}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"CH Log: {'🟢 ON' if RESTOCK_NOTIFY_LOG else '🔴 OFF'} (Klik Toggle)",
                    callback_data="adm:rtoggle:log",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"Semua User: {'🟢 ON' if RESTOCK_NOTIFY_USERS else '🔴 OFF'} (Klik Toggle)",
                    callback_data="adm:rtoggle:users",
                )
            ],
            [
                InlineKeyboardButton(text="🟢 Aktifkan Semua", callback_data="adm:rset:all_on"),
                InlineKeyboardButton(text="🔴 Matikan Semua", callback_data="adm:rset:all_off"),
            ],
            [InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")],
        ]
    )
    return text, kb


async def notify_stock_added(prod_id: int, var_id: int | None, added_count: int):
    if added_count <= 0:
        return
    if not RESTOCK_NOTIFY_LOG and not RESTOCK_NOTIFY_USERS:
        return

    with get_db() as conn:
        p = conn.execute("SELECT name, code, price FROM products WHERE id = ?", (prod_id,)).fetchone()
        if not p:
            return
        v = (
            conn.execute("SELECT name, price FROM product_variants WHERE id = ?", (var_id,)).fetchone()
            if var_id
            else None
        )

    avail_now, _, _ = get_stock_stats(prod_id, var_id)
    title = f"{p['name']} - {v['name']}" if v else p["name"]
    price_val = int(v["price"]) if v else int(p["price"])
    price_line = f"• Harga : Rp {price_val:,}\n" if price_val > 0 else ""

    notif_msg = (
        "📥 <b>RESTOCK / TAMBAH STOK BARU!!</b>\n\n"
        f"• Produk : <b>{title}</b>\n"
        f"• Kode : <code>{p['code']}</code>\n"
        f"{price_line}"
        f"• Stok Masuk : <b>+{added_count}</b>\n"
        f"• Stok Tersedia : <b>{avail_now}</b>\n"
        f"• Waktu : {now_wib_str()} WIB\n\n"
        f"Ketik /katalog atau cek menu Katalog untuk order!"
    )

    if RESTOCK_NOTIFY_LOG:
        await send_log(notif_msg)

    if RESTOCK_NOTIFY_USERS:
        with get_db() as conn:
            users = conn.execute("SELECT user_id FROM users").fetchall()
        for u in users:
            uid = int(u["user_id"])
            if uid == ADMIN_ID:
                continue
            try:
                await bot.send_message(chat_id=uid, text=notif_msg, parse_mode="HTML")
                await asyncio.sleep(0.05)
            except Exception:
                pass


def _users_order_expr(conn) -> str:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "id" in cols:
        return "id DESC"
    if "created_at" in cols:
        return "created_at DESC, user_id DESC"
    return "user_id DESC"


def build_users_list_view(page: int = 1) -> tuple[str, InlineKeyboardMarkup]:
    with get_db() as conn:
        order_by = _users_order_expr(conn)
        total_users = int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] or 0)
        total_pages = max(1, (total_users + USER_LIST_PAGE_SIZE - 1) // USER_LIST_PAGE_SIZE)
        page = max(1, min(page, total_pages))
        offset = (page - 1) * USER_LIST_PAGE_SIZE
        rows = conn.execute(
            f"SELECT user_id, username, full_name, balance FROM users ORDER BY {order_by} LIMIT ? OFFSET ?",
            (USER_LIST_PAGE_SIZE, offset),
        ).fetchall()

    lines = [
        f"👥 <b>LIST ID &amp; USN USER ({total_users} User)</b>",
        f"📄 Halaman {page} / {total_pages}\n",
    ]
    if not rows:
        lines.append("Belum ada user terdaftar.")
    else:
        for idx, u in enumerate(rows, start=offset + 1):
            usn_str = f"@{u['username']}" if u["username"] else "-"
            name_str = html.escape(u["full_name"] or "-")
            bal_i = int(u["balance"] or 0)
            lines.append(
                f"{idx}. <code>{u['user_id']}</code> | {usn_str} | {name_str} | Rp {bal_i:,}"
            )

    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="<", callback_data=f"adm:users:{page - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data=f"adm:users:{page}"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton(text=">", callback_data=f"adm:users:{page + 1}"))

    kb_rows: list[list[InlineKeyboardButton]] = [
        nav_row,
        [
            InlineKeyboardButton(text="🔎 Cari ID / USN", callback_data="adm:search_user"),
            InlineKeyboardButton(text="« Kembali", callback_data="adm:menu"),
        ],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


def search_users_db(query: str) -> list:
    q_clean = query.strip().lstrip("@")
    if not q_clean:
        return []
    like_pat = f"%{q_clean.lower()}%"
    with get_db() as conn:
        order_by = _users_order_expr(conn)
        if q_clean.isdigit():
            return conn.execute(
                f"""
                SELECT user_id, username, full_name, balance
                FROM users
                WHERE CAST(user_id AS TEXT) LIKE ? OR LOWER(COALESCE(username, '')) LIKE ? OR LOWER(COALESCE(full_name, '')) LIKE ?
                ORDER BY {order_by} LIMIT 15
                """,
                (f"%{q_clean}%", like_pat, like_pat),
            ).fetchall()
        return conn.execute(
            f"""
            SELECT user_id, username, full_name, balance
            FROM users
            WHERE LOWER(COALESCE(username, '')) LIKE ? OR LOWER(COALESCE(full_name, '')) LIKE ?
            ORDER BY {order_by} LIMIT 15
            """,
            (like_pat, like_pat),
        ).fetchall()


async def send_log(text: str):
    target = LOG_CHANNEL.strip() if LOG_CHANNEL else ""
    if target and target.lstrip("-").isdigit():
        chat_target: int | str = int(target)
    else:
        chat_target = target

    last_err = ""
    if chat_target:
        try:
            await bot.send_message(chat_id=chat_target, text=text, parse_mode="HTML")
            return
        except Exception as e:
            last_err = str(e)
            logger.warning("Gagal kirim log ke %s: %s", chat_target, e)

    if ADMIN_ID:
        err_note = f" ({last_err})" if last_err else ""
        try:
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"⚠️ <i>Gagal kirim ke LOG_CHANNEL ({target or 'kosong'}){err_note}, "
                    f"diteruskan ke Admin:</i>\n\n{text}"
                ),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning("Gagal kirim fallback log ke ADMIN_ID %s: %s", ADMIN_ID, e)


async def send_order_success_receipt(
    user_id: int,
    username: str | None,
    order_id: str,
    prod_name: str,
    unit_price: int,
    qty: int,
    total_amount: int,
    bal_before: int | None,
    bal_after: int | None,
    desc_text: str,
    joined_items: str,
    raw_items: list[str],
    payment_method: str,
    delivery_label: str = "",
):
    bal_before_str = f"{bal_before:,}" if bal_before is not None else "-"
    bal_after_str = f"{bal_after:,}" if bal_after is not None else "-"
    waktu_str = now_wib_str()
    safe_prod = html.escape(prod_name)
    safe_desc = html.escape(desc_text or "-")

    receipt_buyer = (
        "╔══════════════════════════════\n"
        "       〔 TRANSAKSI SUKSES 〕 —\n"
        f"• Order ID : <code>{order_id}</code>\n"
        f"• Service : <b>{safe_prod}</b>\n"
        f"• Harga : {unit_price:,}\n"
        f"• Jumlah Beli : {qty}\n"
        f"• Jumlah Akun didapat : {qty}\n"
        f"• Total Dibayar : {total_amount:,}\n"
        f"• Saldo Awal : {bal_before_str}\n"
        f"• Sisa Saldo : {bal_after_str}\n"
        f"• Desc : {safe_desc}\n"
        f"• Waktu Transaksi : {waktu_str}\n"
        "╚══════════════════════════════\n\n"
        f"<b>Detail Akun Anda:</b>\n{joined_items}"
    )
    await bot.send_message(chat_id=user_id, text=receipt_buyer, parse_mode="HTML")

    txt_lines = [
        "========================================",
        "INVOICE & DATA STOK TRANSAKSI",
        "========================================",
        f"Order ID        : {order_id}",
        f"Produk          : {prod_name}",
        f"Harga Satuan    : Rp {unit_price:,}",
        f"Jumlah Beli     : {qty}",
        f"Total Dibayar   : Rp {total_amount:,}",
        f"Saldo Awal      : {bal_before_str}",
        f"Sisa Saldo      : {bal_after_str}",
        f"Waktu Transaksi : {waktu_str} WIB",
        "========================================",
        "DAFTAR STOK / AKUN:",
    ]
    for idx, r_item in enumerate(raw_items, start=1):
        txt_lines.append(f"{idx}. {normalize_stock_line(r_item, delivery_label)}")
    txt_bytes = ("\n".join(txt_lines) + "\n").encode("utf-8")

    await bot.send_document(
        chat_id=user_id,
        document=BufferedInputFile(txt_bytes, filename=f"{order_id}_stok.txt"),
        caption=f"📄 Invoice & stok <code>{order_id}</code> (<code>.txt</code>)",
        parse_mode="HTML",
    )

    sender_masked = f"{mask_username(username)} ({mask_user_id(user_id)})"
    log_msg = (
        "🔔 <b>TRANSAKSI BARU!!</b> 🔔\n"
        f"{'BUY SALDO' if payment_method == 'balance' else 'BUY QRIS'} (TELEGRAM)\n\n"
        f"• Order ID: <code>{order_id}</code>\n"
        f"• Platform: telegram\n"
        f"• Sender: {html.escape(sender_masked)}\n"
        f"• Produk: <b>{safe_prod}</b>\n\n"
        "╔══════════════════════════════\n"
        f"Qty Beli: {qty}\n"
        f"Akun didapat: {qty}\n"
        f"Total Bayar: Rp {total_amount:,}\n"
        "╚══════════════════════════════\n\n"
        f"• Harga/Unit: {unit_price:,}\n"
        f"• Qty: {qty}\n"
        f"• Harga: Rp {total_amount:,}\n"
        f"• Waktu: {waktu_str}"
    )
    await send_log(log_msg)


async def fulfill_paid_order(order_id: str, bal_before: int | None = None, bal_after: int | None = None) -> bool:
    await delete_qr_message(order_id)

    with get_db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            return False
        if order["status"] == "delivered":
            return True
        if order["status"] not in {"pending", "paid"}:
            return False

        prod = conn.execute("SELECT * FROM products WHERE id = ?", (order["product_id"],)).fetchone()
        var = (
            conn.execute("SELECT * FROM product_variants WHERE id = ?", (order["variant_id"],)).fetchone()
            if order["variant_id"]
            else None
        )

        conn.execute(
            "UPDATE orders SET status = 'paid', paid_at = CURRENT_TIMESTAMP WHERE order_id = ? AND status = 'pending'",
            (order_id,),
        )

    claimed = claim_stock_for_bot(
        product_id=order["product_id"],
        order_id=order_id,
        qty=order["qty"],
        variant_id=order["variant_id"],
    )

    prod_name = prod["name"] if prod else f"Produk #{order['product_id']}"
    if var:
        prod_name = f"{prod_name} - {var['name']}"
    delivery_label = prod["delivery_label"] if prod else ""
    stock_format = prod["stock_format"] if prod else "auto"
    desc_text = prod["description"] if prod else ""

    if not claimed:
        if order["payment_method"] == "balance":
            add_user_balance(order["user_id"], int(order["amount"]))
        with get_db() as conn:
            conn.execute("UPDATE orders SET status = 'no_stock' WHERE order_id = ?", (order_id,))
        await bot.send_message(
            chat_id=order["user_id"],
            text=(
                f"⚠️ Order <code>{order_id}</code> untuk <b>{html.escape(prod_name)}</b> gagal karena stok baru saja habis. "
                f"{'Saldo Anda sudah dikembalikan otomatis.' if order['payment_method'] == 'balance' else 'Silakan hubungi admin.'}"
            ),
            parse_mode="HTML",
        )
        await send_log(
            f"🚨 <b>STOK HABIS</b>\nOrder ID: <code>{order_id}</code>\nUser: <code>{mask_user_id(order['user_id'])}</code>\nProduk: <b>{html.escape(prod_name)}</b>"
        )
        return False

    raw_items = [str(c.get("data") or "").strip() for c in claimed if str(c.get("data") or "").strip()]
    formatted_items = [format_stock_delivery(raw_val, delivery_label, stock_format) for raw_val in raw_items]
    joined_items = "\n\n".join(formatted_items) if formatted_items else "• Data Akun : -"

    with get_db() as conn:
        conn.execute(
            "UPDATE orders SET status = 'delivered', delivered_data = ? WHERE order_id = ?",
            (joined_items, order_id),
        )

    unit_p = int(order["unit_price"] or (order["amount"] // max(1, order["qty"])))
    await send_order_success_receipt(
        user_id=order["user_id"],
        username=order["username"],
        order_id=order_id,
        prod_name=prod_name,
        unit_price=unit_p,
        qty=int(order["qty"]),
        total_amount=int(order["amount"]),
        bal_before=bal_before,
        bal_after=bal_after,
        desc_text=desc_text,
        joined_items=joined_items,
        raw_items=raw_items or ["-"],
        payment_method=order["payment_method"] or "qris",
        delivery_label=delivery_label,
    )
    return True


async def poll_payment_task(order_id: str, trx_id: str, chat_id: int, is_deposit: bool = False, deposit_amount: int = 0):
    deadline = datetime.utcnow() + timedelta(minutes=ORDER_TIMEOUT_MINUTES)
    try:
        while datetime.utcnow() < deadline:
            await asyncio.sleep(6)
            with get_db() as conn:
                row = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if not row or row["status"] != "pending":
                    return

            res = await payinaja.get_transaction(trx_id)
            data = res.get("data") or {}
            payload = data.get("data") if isinstance(data.get("data"), dict) else data
            status = str(payload.get("status", "")).lower()

            if status == "success":
                await delete_qr_message(order_id, fallback_chat_id=chat_id)
                if is_deposit:
                    before_b, after_b = add_user_balance(chat_id, deposit_amount)
                    with get_db() as conn:
                        conn.execute(
                            "UPDATE orders SET status = 'delivered', paid_at = CURRENT_TIMESTAMP WHERE order_id = ?",
                            (order_id,),
                        )
                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"✅ <b>DEPOSIT SALDO BERHASIL</b>\n\n"
                            f"• Order ID : <code>{order_id}</code>\n"
                            f"• Nominal : Rp {deposit_amount:,}\n"
                            f"• Saldo Awal : Rp {before_b:,}\n"
                            f"• Saldo Akhir : Rp {after_b:,}"
                        ),
                        parse_mode="HTML",
                    )
                    await send_log(
                        f"💰 <b>DEPOSIT QRIS SUKSES</b>\nOrder ID: <code>{order_id}</code>\nUser: <code>{mask_user_id(chat_id)}</code>\nNominal: Rp {deposit_amount:,}"
                    )
                else:
                    await fulfill_paid_order(order_id)
                return

            if status in {"failed", "expired", "cancelled"}:
                await delete_qr_message(order_id, fallback_chat_id=chat_id)
                with get_db() as conn:
                    conn.execute("UPDATE orders SET status = 'expired' WHERE order_id = ?", (order_id,))
                await bot.send_message(chat_id, f"❌ Pembayaran <code>{order_id}</code> gagal atau kedaluwarsa.", parse_mode="HTML")
                return

        with get_db() as conn:
            row = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if row and row["status"] == "pending":
                conn.execute("UPDATE orders SET status = 'expired' WHERE order_id = ?", (order_id,))
                if trx_id:
                    await payinaja.cancel_transaction(trx_id)
                await delete_qr_message(order_id, fallback_chat_id=chat_id)
                await bot.send_message(
                    chat_id,
                    f"⌛ Waktu pembayaran <code>{order_id}</code> ({ORDER_TIMEOUT_MINUTES} menit) telah habis.",
                    parse_mode="HTML",
                )
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error("Error polling order %s: %s", order_id, e)
    finally:
        active_pollers.pop(order_id, None)


async def send_catalog_message(chat_id: int, user_id: int, page: int = 1, mode: str = "all", edit_msg=None, sync_reply_kb: bool = False):
    products = fetch_catalog_products(mode)
    total_pages = max(1, (len(products) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    user_catalog_state[user_id] = (mode, page)

    text, kb = build_catalog_view(page=page, mode=mode)
    if edit_msg is not None:
        try:
            await edit_msg.edit_text(text, reply_markup=kb)
            if sync_reply_kb:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"🔢 Tombol disesuaikan ke halaman {page} / {total_pages}.",
                    reply_markup=bottom_reply_keyboard(user_id, page=page, mode=mode),
                )
            return
        except Exception:
            pass

    if BANNER_URL and page == 1 and mode == "all":
        try:
            await bot.send_photo(chat_id=chat_id, photo=BANNER_URL, caption=text, reply_markup=kb)
            return
        except Exception:
            pass

    await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)


@router.message(Command("webadmin"))
async def cmd_web_admin(message: Message):
    if not is_admin(message.from_user.id) or message.chat.id != message.from_user.id:
        return
    from admin_web import BASE
    await message.answer(f"Dashboard admin: {BASE}/login\nMasuk dengan password admin di komputer bot.")



@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)

    user_catalog_state[message.from_user.id] = ("all", 1)
    await message.answer(
        f"🛒 <b>{html.escape(STORE_NAME)}</b>\nSelamat datang! Pilih produk dari katalog di bawah. Untuk isi saldo, ketuk Deposit.",
        reply_markup=bottom_reply_keyboard(message.from_user.id, page=1, mode="all"),
        parse_mode="HTML",
    )
    await send_catalog_message(message.from_user.id, message.from_user.id, page=1, mode="all")


@router.callback_query(F.data == "check_join")
async def cb_check_join(callback: CallbackQuery):
    user = callback.from_user
    upsert_user(user.id, user.username, user.full_name)
    await callback.answer("Keanggotaan terverifikasi.")
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    user_catalog_state[user.id] = ("all", 1)
    await callback.message.answer(
        f"🛒 <b>{html.escape(STORE_NAME)}</b>",
        reply_markup=bottom_reply_keyboard(user.id, page=1, mode="all"),
        parse_mode="HTML",
    )
    await send_catalog_message(user.id, user.id, page=1, mode="all")


@router.message(F.text.in_({"🛒 Katalog", "/katalog", "/list", "🔄 Refresh"}))
async def msg_catalog(message: Message, state: FSMContext):
    await state.clear()
    mode, page = user_catalog_state.get(message.from_user.id, ("all", 1))
    await message.answer(
        "🔄 Menu diperbarui.",
        reply_markup=bottom_reply_keyboard(message.from_user.id, page=page, mode=mode),
    )
    await send_catalog_message(message.from_user.id, message.from_user.id, page=page, mode=mode)


@router.message(F.text.in_({"💰 Deposit", "💵 Deposit", "/deposit"}))
async def msg_deposit(message: Message, state: FSMContext):
    await state.clear()
    upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    text, kb = build_deposit_view(5000, message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.message(F.text.in_({"👤 Akun & Saldo", "/saldo"}))
async def msg_account(message: Message, state: FSMContext):
    await state.clear()
    upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    bal = get_user_balance(message.from_user.id)
    with get_db() as conn:
        deposited = confirmed_deposits(conn,message.from_user.id)
        access = checkout_access(conn, message.from_user.id)
    access = {
        "approved": "Disetujui admin · langsung checkout",
        "revoked": "Perlu persetujuan ulang dari admin",
        "paid_access": "Biaya akses lunas · langsung checkout",
        "legacy": "Akses sebelumnya aktif · langsung checkout",
        "pending": "Perlu persetujuan admin atau pembayaran akses Rp50.000",
    }[access]
    await message.answer(
        f"👤 <b>PROFIL & SALDO</b>\n\n"
        f"• Nama : {html.escape(message.from_user.full_name or '-')}\n"
        f"• ID : <code>{message.from_user.id}</code>\n"
        f"• Saldo : <b>Rp {bal:,}</b>\n• Total deposit terkonfirmasi: Rp {deposited:,}\n• Pembelian: {access}",
        parse_mode="HTML",
    )


def report_view(kind, uid, page):
    buttons = []
    if kind == "restock":
        text, more = restock_page(page)
    elif kind == "payments":
        text, more = payments_page(uid, page)
    else:
        text, more, rows = orders_page(uid, page)
        for order in rows:
            buttons.append([InlineKeyboardButton(text=f"Ada kendala? · {order['order_id']}", callback_data=f"issue:{order['id']}")])
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="Sebelumnya", callback_data=f"report:{kind}:{page-1}"))
    nav.append(InlineKeyboardButton(text="Perbarui", callback_data=f"report:{kind}:{page}"))
    if more:
        nav.append(InlineKeyboardButton(text="Berikutnya", callback_data=f"report:{kind}:{page+1}"))
    buttons.append(nav)
    if kind == "restock":
        buttons.append([InlineKeyboardButton(text="Panel Admin",callback_data="adm:menu")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(F.text.in_({"📦 Pesanan Saya", "/pesanan", "🧾 Riwayat Pembayaran", "/pembayaran"}))
async def msg_buyer_report(message: Message, state: FSMContext):
    if message.chat.id != message.from_user.id:
        await message.answer("Buka menu ini di chat pribadi bot.")
        return
    await state.clear()
    kind = "orders" if message.text in {"📦 Pesanan Saya","/pesanan"} else "payments"
    text,kb = report_view(kind,message.from_user.id,0)
    await message.answer(text,reply_markup=kb,parse_mode=None)


@router.callback_query(F.data.startswith("report:"))
async def cb_store_report(callback: CallbackQuery):
    _, kind, number = callback.data.split(":")
    uid = callback.from_user.id
    if (callback.message.chat.id != uid or kind not in {"payments","orders","restock"}
            or (kind == "restock" and not is_admin(uid))):
        await callback.answer("Menu ini tidak tersedia.",show_alert=True)
        return
    text,kb = report_view(kind,uid,max(0,int(number)))
    try:
        await callback.message.edit_text(text,reply_markup=kb,parse_mode=None)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await callback.answer()


@router.message(F.text.in_({"📜 Riwayat", "/riwayat"}))
async def msg_history(message: Message, state: FSMContext):
    await state.clear()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT order_id, amount, status, payment_method, created_at FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (message.from_user.id,),
        ).fetchall()
    if not rows:
        await message.answer("📜 Belum ada riwayat transaksi.")
        return
    lines = ["📜 <b>10 RIWAYAT TRANSAKSI TERAKHIR</b>\n"]
    for r in rows:
        status = {"po_wait": "PO LUNAS · MENUNGGU STOK", "po_ready": "PO LUNAS · MENUNGGU PENGIRIMAN"}.get(r["status"], str(r["status"]).upper())
        lines.append(f"• <code>{r['order_id']}</code> | Rp {int(r['amount']):,} | {str(r['payment_method']).upper()} | <b>{status}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(F.text.in_({"⚙️ Panel Admin", "/admin"}))
async def cmd_admin(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "⚙️ <b>PANEL ADMIN AUTOSTORE</b>\n\nPilih menu pengelolaan di bawah:",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )


@router.message(Command("batal"))
async def cmd_cancel_fsm(message: Message, state: FSMContext):
    await state.clear()
    mode, page = user_catalog_state.get(message.from_user.id, ("all", 1))
    await message.answer("✅ Aksi dibatalkan.", reply_markup=bottom_reply_keyboard(message.from_user.id, page=page, mode=mode))


# --- FSM ADMIN & USER ---

@router.message(UserStates.deposit_custom_amount)
async def fsm_dep_custom(message: Message, state: FSMContext):
    digits = "".join(ch for ch in (message.text or "") if ch.isdigit())
    if not digits or int(digits) <= 0:
        await message.answer("⚠️ Masukkan nominal angka yang valid:", parse_mode="HTML")
        return
    await state.clear()
    txt, kb = build_deposit_view(int(digits), message.from_user.id)
    await message.answer(txt, reply_markup=kb)


@router.message(AdminStates.set_manual_qris, F.photo)
async def fsm_set_manual_qris_photo(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    file_id = message.photo[-1].file_id
    set_manual_qris_source(file_id)
    await state.clear()
    await message.answer(
        "✅ Foto <b>QRIS Manual Owner</b> berhasil disimpan!",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )


@router.message(AdminStates.set_manual_qris)
async def fsm_set_manual_qris_text(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("⚠️ Kirimkan foto QRIS, URL gambar, atau nama file lokal (contoh: <code>qris_owner.png</code>).", parse_mode="HTML")
        return
    set_manual_qris_source(val)
    await state.clear()
    await message.answer(
        f"✅ Konfigurasi QRIS Manual diupdate ke:\n<code>{html.escape(val)}</code>",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )


@router.message(AdminStates.add_saldo_user)
async def fsm_add_saldo_user(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    target_uid: int | None = None
    target_label = raw

    if raw.isdigit():
        target_uid = int(raw)
    else:
        uname = raw.lstrip("@").lower()
        with get_db() as conn:
            row = conn.execute("SELECT user_id, username FROM users WHERE LOWER(username) = ?", (uname,)).fetchone()
        if row:
            target_uid = int(row["user_id"])
            target_label = f"@{row['username']} ({target_uid})"

    if not target_uid:
        await message.answer("⚠️ User tidak ditemukan di database. Masukkan angka User ID Telegram (contoh: <code>123456789</code>):", parse_mode="HTML")
        return

    upsert_user(target_uid)
    await state.update_data(target_uid=target_uid, target_label=target_label)
    await state.set_state(AdminStates.add_saldo_amount)
    cur_bal = get_user_balance(target_uid)
    if (await state.get_data()).get("manual_deposit"):
        await message.answer(f"Deposit manual untuk {target_uid}. Masukkan nominal transfer yang sudah kamu terima. "
                             "Nominal ini menambah saldo dan total deposit pembeli.")
        return
    await message.answer(
        f"💵 <b>ADD SALDO USER (2/2)</b>\n\n"
        f"• Target : {html.escape(target_label)}\n"
        f"• Saldo Saat Ini : <b>Rp {cur_bal:,}</b>\n\n"
        f"Masukkan nominal saldo yang ingin ditambah (contoh: <code>50000</code>, atau pakai minus seperti <code>-10000</code> untuk potong saldo):",
        parse_mode="HTML",
    )


@router.message(AdminStates.add_saldo_amount)
async def fsm_add_saldo_amount(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip().replace(".", "").replace(",", "").replace(" ", "")
    try:
        delta = int(raw)
    except ValueError:
        await message.answer("⚠️ Masukkan angka nominal yang valid (contoh: <code>25000</code>):", parse_mode="HTML")
        return

    if delta == 0:
        await message.answer("⚠️ Nominal tidak boleh 0.")
        return

    data = await state.get_data()
    target_uid = int(data["target_uid"])
    if data.get("manual_deposit"):
        if delta <= 0:
            await message.answer("Masukkan nominal positif yang sudah diterima.")
            return
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            receipt = f"{message.chat.id}:{message.message_id}"
            inserted = conn.execute("INSERT OR IGNORE INTO manual_deposits(receipt,user_id,amount,created_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",
                                    (receipt,target_uid,delta)).rowcount
            if inserted:
                before_b = conn.execute("SELECT balance FROM users WHERE user_id=?",(target_uid,)).fetchone()[0]
                after_b = before_b + delta
                conn.execute("UPDATE users SET balance=? WHERE user_id=?",(after_b,target_uid))
        if not inserted:
            await message.answer("Deposit sudah tercatat.")
            return
    else:
        before_b, after_b = add_user_balance(target_uid, delta)
    await state.clear()

    aksi_label = f"+Rp {delta:,}" if delta > 0 else f"-Rp {abs(delta):,}"
    await message.answer(
        f"✅ <b>SALDO BERHASIL DIUPDATE</b>\n\n"
        f"• User ID : <code>{target_uid}</code>\n"
        f"• Perubahan : <b>{aksi_label}</b>\n"
        f"• Saldo Awal : Rp {before_b:,}\n"
        f"• Saldo Akhir : <b>Rp {after_b:,}</b>",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )

    try:
        await bot.send_message(
            chat_id=target_uid,
            text=(
                f"💵 <b>UPDATE SALDO AKUN</b>\n\n"
                f"• Perubahan : <b>{aksi_label}</b>\n"
                f"• Saldo Anda Sekarang : <b>Rp {after_b:,}</b>"
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.message(AdminStates.search_user_query)
async def fsm_search_user_query(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    q = (message.text or "").strip()
    if not q:
        await message.answer("⚠️ Masukkan ID atau @username yang ingin dicari:")
        return

    matches = search_users_db(q)
    await state.clear()

    if not matches:
        await message.answer(
            f"❌ Tidak ada user yang cocok dengan <code>{html.escape(q)}</code>.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔎 Cari Lagi", callback_data="adm:search_user")],
                    [InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")],
                ]
            ),
            parse_mode="HTML",
        )
        return

    lines = [f"🔎 <b>HASIL CARI USER ({len(matches)})</b> — <code>{html.escape(q)}</code>\n"]
    btn_rows: list[list[InlineKeyboardButton]] = []
    for u in matches:
        uid = int(u["user_id"])
        usn = f"@{u['username']}" if u["username"] else "-"
        nama = html.escape(u["full_name"] or "-")
        bal = int(u["balance"] or 0)
        lines.append(f"• ID: <code>{uid}</code> | USN: {html.escape(usn)} | {nama} | Saldo: <b>Rp {bal:,}</b>")
        btn_rows.append([
            InlineKeyboardButton(text=f"💵 Add Saldo ({uid})", callback_data=f"adm:quick_add_saldo:{uid}")
        ])

    btn_rows.append([
        InlineKeyboardButton(text="🔎 Cari Lagi", callback_data="adm:search_user"),
        InlineKeyboardButton(text="« Kembali", callback_data="adm:menu"),
    ])
    await message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=btn_rows),
        parse_mode="HTML",
    )


@router.message(AdminStates.add_prod_code)
async def fsm_add_prod_code(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    code = (message.text or "").strip()
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM products WHERE code = ?", (code,)).fetchone():
            await message.answer("⚠️ Kode produk sudah ada. Masukkan kode lain:")
            return
    await state.update_data(code=code)
    await state.set_state(AdminStates.add_prod_name)
    await message.answer("➕ <b>TAMBAH PRODUK (2/5)</b>\n\nMasukkan <b>Nama Produk</b> (contoh: <code>Apple Tv+</code>):", parse_mode="HTML")


@router.message(AdminStates.add_prod_name)
async def fsm_add_prod_name(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(name=(message.text or "").strip())
    await state.set_state(AdminStates.add_prod_desc)
    await message.answer("➕ <b>TAMBAH PRODUK (3/5)</b>\n\nMasukkan <b>Deskripsi Produk</b> (atau ketik <code>-</code>):", parse_mode="HTML")


@router.message(AdminStates.add_prod_desc)
async def fsm_add_prod_desc(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    desc = "" if raw == "-" else raw
    await state.update_data(description=desc)
    await state.set_state(AdminStates.add_prod_price)
    await message.answer("➕ <b>TAMBAH PRODUK (4/5)</b>\n\nMasukkan <b>Harga Dasar (angka Rp)</b> (isi <code>0</code> jika pakai variasi):", parse_mode="HTML")


@router.message(AdminStates.add_prod_price)
async def fsm_add_prod_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    digits = "".join(ch for ch in (message.text or "") if ch.isdigit())
    if not digits:
        await message.answer("⚠️ Masukkan angka harga yang valid:")
        return
    await state.update_data(price=int(digits))
    await state.set_state(AdminStates.add_prod_format)
    await message.answer(
        build_stock_format_picker_text("TAMBAH PRODUK (5/5) — PILIH FORMAT STOK"),
        parse_mode="HTML",
    )


@router.message(AdminStates.add_prod_format)
async def fsm_add_prod_format(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ Pilih nomor 1-4 atau ketik format stok / custom:")
        return
    stock_fmt, auto_label = resolve_stock_format_choice(raw)
    await state.update_data(stock_format=stock_fmt, stock_label=auto_label)
    await state.set_state(AdminStates.add_prod_label)
    hint = f" (otomatis: <code>{html.escape(auto_label)}</code>)" if auto_label else ""
    await message.answer(
        f"🏷️ <b>LABEL FIELD STOK</b>{hint}\n\n"
        f"Ketik <code>ok</code> untuk pakai label di atas, masukkan label custom (contoh: <code>Email|Password|Pin</code>), atau ketik <code>-</code>:",
        parse_mode="HTML",
    )


@router.message(AdminStates.add_prod_label)
async def fsm_add_prod_label(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    data = await state.get_data()
    if raw == "-":
        label = ""
    elif raw.lower() in {"ok", "ya", "pakai", ""}:
        label = data.get("stock_label", "")
    else:
        label = "|".join(p.strip() for p in raw.split("|") if p.strip())

    has_var = 1 if data["price"] == 0 else 0

    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO products (code, name, description, price, has_variants, stock_format, delivery_label)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (data["code"], data["name"], data["description"], data["price"], has_var, data["stock_format"], label),
        )
        prod_id = cur.lastrowid

    await state.clear()
    await message.answer(
        f"✅ Produk <b>{html.escape(data['name'])}</b> ditambahkan!\n• Format : <code>{html.escape(data['stock_format'])}</code>\n• Label : <code>{html.escape(label or '-')}</code>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✏️ Kelola Produk", callback_data=f"adm:prod:{prod_id}")],
                [InlineKeyboardButton(text="⚙️ Panel Admin", callback_data="adm:menu")],
            ]
        ),
        parse_mode="HTML",
    )


@router.message(AdminStates.edit_prod_field)
async def fsm_edit_prod_field(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    prod_id = data["edit_prod_id"]
    field = data["edit_field"]
    raw = (message.text or "").strip()
    val = int("".join(ch for ch in raw if ch.isdigit()) or "0") if field == "price" else raw
    with get_db() as conn:
        conn.execute(f"UPDATE products SET {field} = ? WHERE id = ?", (val, prod_id))
    await state.clear()
    await message.answer(
        "✅ Berhasil diupdate!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data=f"adm:prod:{prod_id}")]]),
    )


@router.message(AdminStates.edit_prod_format_preset)
async def fsm_edit_prod_format_preset(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ Pilih nomor 1-4 atau ketik format stok / custom:")
        return
    data = await state.get_data()
    prod_id = int(data["edit_prod_id"])
    stock_fmt, auto_label = resolve_stock_format_choice(raw)
    with get_db() as conn:
        if auto_label:
            conn.execute(
                "UPDATE products SET stock_format = ?, delivery_label = ? WHERE id = ?",
                (stock_fmt, auto_label, prod_id),
            )
        else:
            conn.execute(
                "UPDATE products SET stock_format = ? WHERE id = ?",
                (stock_fmt, prod_id),
            )
    await state.clear()
    await message.answer(
        f"✅ Format stok diupdate ke <code>{html.escape(stock_fmt)}</code>" + (f" (<code>{html.escape(auto_label)}</code>)" if auto_label else ""),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali ke Produk", callback_data=f"adm:prod:{prod_id}")]]),
        parse_mode="HTML",
    )


@router.message(AdminStates.add_var_name)
async def fsm_add_var_name(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(var_name=(message.text or "").strip())
    await state.set_state(AdminStates.add_var_price)
    await message.answer("➕ Masukkan harga variasi (angka Rp):")


@router.message(AdminStates.add_var_price)
async def fsm_add_var_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    digits = "".join(ch for ch in (message.text or "") if ch.isdigit())
    data = await state.get_data()
    prod_id = data["var_prod_id"]
    with get_db() as conn:
        conn.execute("INSERT INTO product_variants (product_id, name, price) VALUES (?, ?, ?)", (prod_id, data["var_name"], int(digits or "0")))
        conn.execute("UPDATE products SET has_variants = 1 WHERE id = ?", (prod_id,))
    await state.clear()
    await message.answer(
        "✅ Variasi ditambahkan!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data=f"adm:prod:{prod_id}")]]),
    )


@router.message(AdminStates.add_stock_data, F.document)
async def fsm_add_stock_file(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    doc = message.document
    fname = (doc.file_name or "").lower()
    if not fname.endswith(".txt"):
        await message.answer("⚠️ Kirimkan file <code>.txt</code> atau ketik data stok langsung.", parse_mode="HTML")
        return

    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    raw_text = buf.getvalue().decode("utf-8", errors="ignore")

    data = await state.get_data()
    prod_id = data["stock_prod_id"]
    var_id = data["stock_var_id"]
    items, errors = parse_stock_flexible(raw_text, stock_format=data["stock_format"])

    inserted = 0
    dups = 0
    with get_db() as conn:
        for item in items:
            if conn.execute("SELECT 1 FROM stock_items WHERE product_id = ? AND raw_data = ? LIMIT 1", (prod_id, item["raw_data"])).fetchone():
                dups += 1
                continue
            conn.execute(
                "INSERT INTO stock_items (product_id, variant_id, raw_data, parsed_json, status) VALUES (?, ?, ?, ?, 'available')",
                (prod_id, var_id, item["raw_data"], json.dumps(item["parsed"], ensure_ascii=False)),
            )
            inserted += 1
        allocate_preorders(conn, prod_id, var_id)
    po_wakeup.set()

    await state.clear()
    await message.answer(
        f"✅ Stok dari <code>{html.escape(doc.file_name or 'file.txt')}</code> masuk: <b>{inserted}</b> | Duplikat: {dups} | Error: {len(errors)}",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )
    if inserted > 0:
        await notify_stock_added(prod_id, var_id, inserted)


@router.message(AdminStates.add_stock_data)
async def fsm_add_stock_data(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    prod_id = data["stock_prod_id"]
    var_id = data["stock_var_id"]
    items, errors = parse_stock_flexible(message.text or "", stock_format=data["stock_format"])
    inserted = 0
    dups = 0
    with get_db() as conn:
        for item in items:
            if conn.execute("SELECT 1 FROM stock_items WHERE product_id = ? AND raw_data = ? LIMIT 1", (prod_id, item["raw_data"])).fetchone():
                dups += 1
                continue
            conn.execute(
                "INSERT INTO stock_items (product_id, variant_id, raw_data, parsed_json, status) VALUES (?, ?, ?, ?, 'available')",
                (prod_id, var_id, item["raw_data"], json.dumps(item["parsed"], ensure_ascii=False)),
            )
            inserted += 1
        allocate_preorders(conn, prod_id, var_id)
    po_wakeup.set()
    await state.clear()
    await message.answer(
        f"✅ Stok masuk: <b>{inserted}</b> | Duplikat: {dups} | Error: {len(errors)}",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )
    if inserted > 0:
        await notify_stock_added(prod_id, var_id, inserted)


@router.message(AdminStates.edit_stock_item)
async def fsm_edit_stock_item(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    stock_id = data["edit_stock_id"]
    prod_id = data["edit_stock_prod_id"]
    with get_db() as conn:
        p = conn.execute("SELECT stock_format FROM products WHERE id = ?", (prod_id,)).fetchone()
    items, _ = parse_stock_flexible(message.text or "", stock_format=p["stock_format"] if p else "auto")
    if not items:
        await message.answer("⚠️ Format tidak valid, coba lagi:")
        return
    it = items[0]
    with get_db() as conn:
        conn.execute("UPDATE stock_items SET raw_data = ?, parsed_json = ? WHERE id = ?", (it["raw_data"], json.dumps(it["parsed"], ensure_ascii=False), stock_id))
    await state.clear()
    await message.answer("✅ Stok diupdate!", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data=f"adm:slist:{prod_id}")]]))


@router.message(AdminStates.announce_text)
async def fsm_announce_text(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    target = data.get("ann_target", "info")
    text = (message.text or "").strip()
    if not text:
        await message.answer("⚠️ Teks kosong.")
        return
    await state.clear()
    msg = f"📢 <b>PENGUMUMAN</b>\n\n{text}"
    sent_ch = []
    sent_u = 0
    fail_u = 0

    if target in {"info", "both"} and FORCE_JOIN_CHANNEL:
        try:
            await bot.send_message(chat_id=FORCE_JOIN_CHANNEL, text=msg, parse_mode="HTML")
            sent_ch.append(FORCE_JOIN_CHANNEL)
        except Exception as e:
            sent_ch.append(f"{FORCE_JOIN_CHANNEL} ({e})")

    if target == "log" and LOG_CHANNEL:
        try:
            await bot.send_message(chat_id=LOG_CHANNEL, text=msg, parse_mode="HTML")
            sent_ch.append(LOG_CHANNEL)
        except Exception as e:
            sent_ch.append(f"{LOG_CHANNEL} ({e})")

    if target in {"users", "both"}:
        with get_db() as conn:
            users = conn.execute("SELECT user_id FROM users").fetchall()
        for u in users:
            try:
                await bot.send_message(chat_id=u["user_id"], text=msg, parse_mode="HTML")
                sent_u += 1
                await asyncio.sleep(0.05)
            except Exception:
                fail_u += 1

    await message.answer(
        f"✅ Pengumuman terkirim!\n• Channel: {', '.join(sent_ch) or '-'}\n• User sukses: {sent_u} | Gagal: {fail_u}",
        reply_markup=admin_menu_keyboard(),
    )


@router.message(AdminStates.restore_waiting_file, F.document)
async def fsm_restore_file(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    doc = message.document
    fname = (doc.file_name or "").lower()
    if not fname.endswith(".zip"):
        await message.answer("⚠️ Kirimkan file <code>.zip</code> hasil backup project.", parse_mode="HTML")
        return

    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    raw_bytes = buf.getvalue()

    try:
        res = restore_full_project_zip(raw_bytes)
    except zipfile.BadZipFile:
        await message.answer("⚠️ File ZIP rusak atau tidak valid.")
        return
    except Exception as e:
        await message.answer(f"⚠️ Gagal restore file backup: {e}")
        return

    await state.clear()
    await message.answer(
        f"✅ <b>FULL RESTORE BERHASIL</b>\n\n"
        f"• File Dipulihkan : <b>{res['restored']}</b>\n"
        f"• Dilewati : {res['skipped']}\n\n"
        f"<i>Disarankan restart proses bot agar perubahan <code>bot.py</code> &amp; <code>.env</code> langsung aktif.</i>",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )


def quantity_input_limit(product_id, variant_id, user_id):
    available, _, _ = get_stock_stats(product_id, variant_id)
    if available:
        return available
    with get_db() as conn:
        return remaining_quota(conn, user_id, datetime.now(WIB))


@router.callback_query(F.data.startswith("qtyinput:"))
async def cb_quantity_input(callback: CallbackQuery, state: FSMContext):
    _, product, variant = callback.data.split(":")
    pid, vid = int(product), int(variant) or None
    limit = quantity_input_limit(pid, vid, callback.from_user.id)
    if limit == 0:
        await callback.answer("Kuota PO habis. Coba lagi setelah pukul 12.00 WIB.", show_alert=True)
        return
    await state.set_state(UserStates.product_quantity)
    await state.update_data(quantity_product=pid, quantity_variant=vid, quantity_message=callback.message.message_id)
    await callback.answer()
    await callback.message.answer(f"Ketik jumlah unit (1–{limit}), lalu kirim. Gunakan /batal untuk kembali.")


def issue_order(row_id, uid):
    with get_db() as conn:
        return conn.execute("""
            SELECT o.order_id,o.status,o.paid_at,o.amount,o.qty,p.name,v.name AS variant
            FROM orders o JOIN products p ON p.id=o.product_id LEFT JOIN product_variants v ON v.id=o.variant_id
            WHERE o.id=? AND o.user_id=? AND o.payment_method!='deposit_qris'
        """,(row_id,uid)).fetchone()


@router.callback_query(F.data.startswith("issue:"))
async def cb_order_issue(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id
    key = callback.data.partition(":")[2]
    if callback.message.chat.id != uid or not re.fullmatch(r"[0-9]{1,18}",key):
        await callback.answer("Buka Pesanan Saya di chat pribadi bot.",show_alert=True)
        return
    row = issue_order(int(key),uid)
    if not row:
        await callback.answer("Pesanan tidak ditemukan.",show_alert=True)
        return
    await state.set_state(UserStates.issue_description)
    await state.update_data(issue_row=int(key))
    await callback.answer()
    await callback.message.answer(f"Tulis kendala untuk {row['order_id']} dalam satu pesan. "
                                 "Nomor pesanan dan statusnya otomatis disertakan. "
                                 "Jangan sertakan data kartu, sandi, atau OTP. Ketik /batal untuk membatalkan.")


@router.message(UserStates.issue_description)
async def msg_order_issue(message: Message, state: FSMContext):
    uid = message.from_user.id
    if message.chat.id != uid:
        return
    body = (message.text or "").strip()
    if not 1 <= len(body) <= 1200:
        await message.answer("Tulis kendala dalam 1–1.200 karakter, atau ketik /batal.")
        return
    data = await state.get_data()
    row = issue_order(data.get("issue_row"),uid)
    if not row:
        await state.clear()
        await message.answer("Pesanan tidak tersedia. Buka Pesanan Saya lagi.")
        return
    name = row["name"][:100] + (f" / {row['variant'][:80]}" if row["variant"] else "")
    buyer = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    payment = "Lunas" if row["paid_at"] or row["status"] in {"paid","delivered","po_wait","po_ready"} else "Belum terkonfirmasi"
    try:
        await bot.send_message(ADMIN_ID, f"Kendala pesanan · {row['order_id']}\nPembeli: {buyer} ({uid})"
                               f"\n{name} × {row['qty']} · Rp {row['amount']:,}\nPembayaran: {payment}"
                               f"\nStatus pesanan: {row['status']}\n\nKeluhan pembeli:\n{body}", parse_mode=None)
    except TelegramAPIError:
        await message.answer("Laporan belum berhasil dikirim. Kirim ulang teks kendala atau ketik /batal.")
        return
    await state.clear()
    await message.answer(f"Laporan untuk {row['order_id']} sudah dikirim ke admin.")


@router.message(UserStates.product_quantity)
async def msg_quantity_input(message: Message, state: FSMContext):
    data = await state.get_data()
    pid, vid = data["quantity_product"], data["quantity_variant"]
    limit = quantity_input_limit(pid, vid, message.from_user.id)
    if not limit:
        await state.clear()
        await message.answer("Kuota PO habis. Coba lagi setelah pukul 12.00 WIB.")
        return
    value = (message.text or "").strip()
    if not re.fullmatch(r"[0-9]+", value) or len(value) > len(str(limit)) or not 1 <= int(value) <= limit:
        await message.answer(f"Masukkan angka dari 1 sampai {limit}, atau ketik /batal.")
        return
    view = build_product_detail_view(pid, variant_id=vid, qty=int(value), user_id=message.from_user.id)
    await state.clear()
    if not view:
        await message.answer("Produk sudah tidak tersedia. Buka katalog lagi.")
        return
    text, keyboard = view
    try:
        await bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=data["quantity_message"], reply_markup=None)
    except TelegramBadRequest:
        pass
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


# --- HANDLER NOMOR PRODUK (HANYA JALAN JIKA TIDAK SEDANG DI FSM STATE) ---

@router.message(F.text.regexp(r"^[1-9][0-9]{0,2}$"))
async def msg_pick_number(message: Message, state: FSMContext):
    if await state.get_state() is not None:
        return
    num = int(message.text.strip())
    mode, _ = user_catalog_state.get(message.from_user.id, ("all", 1))
    products = fetch_catalog_products(mode)
    if 1 <= num <= len(products):
        prod = products[num - 1]
        view = build_product_detail_view(prod["id"], variant_id=None, qty=1, user_id=message.from_user.id)
        if view:
            txt, kb = view
            await message.answer(txt, reply_markup=kb, parse_mode="HTML")
    else:
        await message.answer(f"⚠️ Nomor [{num}] tidak ada di daftar produk.")


# --- CALLBACKS ---

@router.callback_query(F.data.startswith("cat:"))
async def cb_catalog_nav(callback: CallbackQuery):
    _, mode, page_str = callback.data.split(":", 2)
    page = int(page_str)
    await send_catalog_message(
        chat_id=callback.message.chat.id,
        user_id=callback.from_user.id,
        page=page,
        mode=mode,
        edit_msg=callback.message,
        sync_reply_kb=True,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pview:"))
async def cb_product_view(callback: CallbackQuery):
    _, prod_s, var_s, qty_s = callback.data.split(":", 3)
    prod_id = int(prod_s)
    var_id = int(var_s) if int(var_s) > 0 else None
    qty = int(qty_s)
    view = build_product_detail_view(prod_id, variant_id=var_id, qty=qty, user_id=callback.from_user.id)
    if not view:
        await callback.answer("Produk tidak tersedia.", show_alert=True)
        return
    txt, kb = view
    try:
        await callback.message.edit_text(txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(txt, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("pqty:"))
async def cb_product_qty(callback: CallbackQuery):
    _, prod_s, var_s, qty_s, action = callback.data.split(":", 4)
    prod_id = int(prod_s)
    var_id = int(var_s) if int(var_s) > 0 else None
    qty = int(qty_s)
    avail, _, _ = get_stock_stats(prod_id, var_id)
    max_q = avail or DAILY_LIMIT

    if action == "inc":
        qty = min(max_q, qty + 1)
    elif action == "dec":
        qty = max(1, qty - 1)

    view = build_product_detail_view(prod_id, variant_id=var_id, qty=qty, user_id=callback.from_user.id)
    if view:
        txt, kb = view
        try:
            await callback.message.edit_text(txt, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass
    await callback.answer()


@router.callback_query(F.data.startswith("restock:"))
async def cb_restock_alert(callback: CallbackQuery):
    _, prod_s, var_s = callback.data.split(":", 2)
    prod_id = int(prod_s)
    var_id = int(var_s) if int(var_s) > 0 else None
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM restock_alerts WHERE user_id = ? AND product_id = ? AND COALESCE(variant_id, 0) = ? AND notified = 0",
            (callback.from_user.id, prod_id, var_id or 0),
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO restock_alerts (user_id, product_id, variant_id, notified) VALUES (?, ?, ?, 0)",
                (callback.from_user.id, prod_id, var_id),
            )
    await callback.answer("🔔 Kamu akan diberitahu saat stok restok!", show_alert=True)


po_wakeup = asyncio.Event()


ACCESS_FEE = 50_000


def confirmed_deposits(conn, uid):
    return conn.execute("""
        SELECT COALESCE((SELECT SUM(unit_price) FROM orders WHERE user_id=?
               AND payment_method='deposit_qris' AND status='delivered' AND paid_at IS NOT NULL),0)
             + COALESCE((SELECT SUM(amount) FROM manual_deposits WHERE user_id=?),0)
    """, (uid, uid)).fetchone()[0]


def checkout_access(conn, uid):
    decision = conn.execute("""
        SELECT status FROM purchase_approvals
        WHERE user_id=? AND status IN ('approved','used','revoked')
        ORDER BY id DESC LIMIT 1
    """, (uid,)).fetchone()
    if decision:
        return "revoked" if decision["status"] == "revoked" else "approved"
    if conn.execute("SELECT 1 FROM access_invoices WHERE user_id=? AND status='paid'", (uid,)).fetchone():
        return "paid_access"
    if conn.execute("SELECT 1 FROM legacy_deposit_access WHERE user_id=?", (uid,)).fetchone():
        return "legacy"
    return "pending"


def restore_unused_approval(approval_id):
    if approval_id is not None:
        with get_db() as conn:
            conn.execute("UPDATE purchase_approvals SET status='approved' WHERE id=? AND status='used'", (approval_id,))


def decision_buttons(rid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Setujui pembeli seterusnya", callback_data=f"approval:yes:{rid}"),
        InlineKeyboardButton(text="Tolak", callback_data=f"approval:no:{rid}"),
    ]])


def continue_buttons(rid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Lanjutkan pembelian", callback_data=f"approval:buy:{rid}")
    ]])


async def purchase_allowed(cb, price, summary, approval_id=None):
    uid = cb.from_user.id
    if cb.message.chat.id != uid:
        await cb.answer("Gunakan chat pribadi bot untuk membeli.", show_alert=True)
        return False
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if approval_id is not None:
            used = conn.execute("""UPDATE purchase_approvals SET status='used' WHERE id=? AND user_id=?
                                AND action=? AND unit_price=? AND status='approved'""",
                                (approval_id, uid, cb.data, price)).rowcount
            if used:
                return True
            feedback = "Persetujuan sudah digunakan atau harga berubah. Buka produk lagi."
            row = None
        elif checkout_access(conn, uid) in {"approved", "paid_access", "legacy"}:
            conn.execute("""UPDATE purchase_approvals SET status='used' WHERE user_id=? AND action=?
                            AND unit_price=? AND status='approved'""", (uid, cb.data, price))
            return True
        else:
            row = conn.execute("""SELECT id,status FROM purchase_approvals WHERE user_id=? AND action=?
                               AND unit_price=? AND status='pending' ORDER BY id DESC LIMIT 1""",
                               (uid, cb.data, price)).fetchone()
            if row is None:
                rid = conn.execute("""INSERT INTO purchase_approvals(user_id,action,unit_price,summary)
                                   VALUES (?,?,?,?)""",(uid, cb.data, price, summary)).lastrowid
            feedback = "Permintaan disimpan. Cek menu Deposit untuk melihat pilihan akses akunmu."
    if approval_id is not None:
        await cb.answer(feedback, show_alert=True)
    else:
        await cb.answer(feedback, show_alert=True)
        if not row:
            try:
                await bot.send_message(ADMIN_ID, f"Permintaan #{rid} dari {cb.from_user.full_name} ({uid})\n{summary}",
                                       reply_markup=decision_buttons(rid), parse_mode=None)
            except Exception:
                logger.warning("Notifikasi admin untuk permintaan %s tertunda; tersedia di panel", rid)
    return False


def approved_buyers_view(page, revoked=False):
    size = 8
    menu = "revoked" if revoked else "list"
    action = "restore" if revoked else "confirm"
    label = "Setujui lagi" if revoked else "Cabut"
    title = "Pembeli dicabut" if revoked else "Pembeli disetujui"
    statuses = ("revoked", "revoked") if revoked else ("approved", "used")
    latest = """
        WITH latest AS (
            SELECT user_id, MAX(id) AS grant_id FROM purchase_approvals
            WHERE status IN ('approved','used','revoked') GROUP BY user_id
        )
        SELECT a.user_id, a.id AS grant_id, u.full_name, u.username
        FROM latest JOIN purchase_approvals a ON a.id=latest.grant_id
        LEFT JOIN users u ON u.user_id=a.user_id WHERE a.status IN (?,?)
    """
    with get_db() as conn:
        count = conn.execute(f"SELECT COUNT(*) FROM ({latest})", statuses).fetchone()[0]
        pages = max(1, (count + size - 1) // size)
        page = min(max(0, page), pages - 1)
        rows = conn.execute(latest + " ORDER BY grant_id DESC LIMIT ? OFFSET ?",
                            (*statuses, size, page * size)).fetchall()
    lines = [f"{title} · {count} akun"]
    buttons = []
    for buyer in rows:
        uid = buyer["user_id"]
        name = buyer["full_name"] or "Pembeli"
        handle = f" (@{buyer['username']})" if buyer["username"] else ""
        lines.append(f"{name}{handle} · ID {uid}")
        buttons.append([InlineKeyboardButton(text=f"{label} · {name[:28]} · {uid}",
                        callback_data=f"buyers:{action}:{page}:{buyer['grant_id']}")])
    if not rows:
        lines.append("Belum ada pembeli yang dicabut." if revoked else "Belum ada pembeli dengan persetujuan aktif.")
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="Sebelumnya", callback_data=f"buyers:{menu}:{page-1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Berikutnya", callback_data=f"buyers:{menu}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="Panel Admin", callback_data="adm:menu")])
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(F.data.startswith("buyers:"))
async def cb_approved_buyers(callback: CallbackQuery):
    if not is_admin(callback.from_user.id) or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Khusus chat pribadi admin.", show_alert=True)
        return
    _, action, page_text, *rest = callback.data.split(":")
    page = int(page_text)
    notice = None
    if action == "restore":
        grant_id = int(rest[0])
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            grant = conn.execute("""
                SELECT a.user_id FROM purchase_approvals a WHERE a.id=? AND a.status='revoked'
                AND NOT EXISTS (SELECT 1 FROM purchase_approvals newer WHERE newer.user_id=a.user_id
                    AND newer.id>a.id AND newer.status IN ('approved','used','revoked'))
            """, (grant_id,)).fetchone()
            if grant:
                uid = grant["user_id"]
                conn.execute("""INSERT INTO purchase_approvals(user_id,action,summary,unit_price,status)
                                VALUES (?, 'account_restore', 'Persetujuan ulang dari panel admin', 0, 'used')""", (uid,))
                conn.execute("""UPDATE purchase_approvals SET status='superseded'
                                WHERE user_id=? AND status='pending'""", (uid,))
        if not grant:
            await callback.answer("Status akun sudah berubah. Buka lagi daftar terbaru.", show_alert=True)
            return
        notice = "Pembeli disetujui kembali."
    if action in {"confirm", "revoke"}:
        grant_id = int(rest[0])
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            grant = conn.execute("""SELECT user_id FROM purchase_approvals
                                  WHERE id=? AND status IN ('approved','used')""", (grant_id,)).fetchone()
            if grant and action == "revoke":
                conn.execute("""UPDATE purchase_approvals SET status='revoked'
                             WHERE user_id=? AND status IN ('approved','used')""", (grant["user_id"],))
                notice = "Persetujuan pembeli dicabut."
        if grant and action == "confirm":
            text = (f"Cabut persetujuan untuk ID {grant['user_id']}?\n\n"
                    "Pembelian dan PO berikutnya wajib kamu setujui lagi, berapa pun total deposit pembeli.")
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Ya, cabut", callback_data=f"buyers:revoke:{page}:{grant_id}"),
                InlineKeyboardButton(text="Batal", callback_data=f"buyers:list:{page}"),
            ]])
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=None)
            await callback.answer()
            return
        if not grant:
            await callback.answer("Persetujuan ini sudah tidak aktif.", show_alert=True)
            return
    text, keyboard = approved_buyers_view(page, revoked=action in {"restore", "revoked"})
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=None)
    await callback.answer(notice)


@router.callback_query(F.data.startswith("approval:"))
async def cb_purchase_approval(callback: CallbackQuery):
    parts = callback.data.split(":")
    action = parts[1]
    uid = callback.from_user.id
    if callback.message.chat.id != uid or (action != "buy" and not is_admin(uid)):
        await callback.answer("Akses ditolak.", show_alert=True)
        return
    if action == "list":
        page = max(0, int(parts[2])) if len(parts)>2 else 0
        with get_db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM purchase_approvals WHERE status='pending'").fetchone()[0]
            page = min(page, max(0,count-1))
            row = conn.execute("SELECT * FROM purchase_approvals WHERE status='pending' ORDER BY id LIMIT 1 OFFSET ?",(page,)).fetchone()
        text = "Belum ada permintaan pembelian."
        buttons = []
        if row:
            text = f"Permintaan {page+1}/{count} · #{row['id']}\nPembeli {row['user_id']}\n{row['summary']}"
            buttons.extend(decision_buttons(row["id"]).inline_keyboard)
            nav = []
            if page:
                nav.append(InlineKeyboardButton(text="Sebelumnya",callback_data=f"approval:list:{page-1}"))
            if page+1<count:
                nav.append(InlineKeyboardButton(text="Berikutnya",callback_data=f"approval:list:{page+1}"))
            if nav:
                buttons.append(nav)
        buttons.append([InlineKeyboardButton(text="Panel Admin",callback_data="adm:menu")])
        await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode=None)
        await callback.answer()
        return
    rid = int(parts[2])
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM purchase_approvals WHERE id=?", (rid,)).fetchone()
        if row and action in ("yes","no"):
            changed = conn.execute("UPDATE purchase_approvals SET status=? WHERE id=? AND status='pending'",
                                   ("approved" if action=="yes" else "rejected",rid)).rowcount
            if changed and action == "yes":
                conn.execute("UPDATE purchase_approvals SET status='superseded' WHERE user_id=? AND status='pending'",
                             (row["user_id"],))
    if action == "buy":
        if not row or uid != row["user_id"] or row["status"]!="approved":
            await callback.answer("Persetujuan ini tidak tersedia.", show_alert=True)
            return
        original = callback.model_copy(update={"data":row["action"]})
        if row["action"].startswith("po:"):
            await cb_buy_preorder(original, approval_id=rid)
        else:
            await cb_order_buy(original, approval_id=rid)
        return
    if not row or action not in ("yes","no") or not changed:
        await callback.answer("Permintaan ini sudah diproses atau tidak tersedia.", show_alert=True)
        return
    label = "Pembeli disetujui untuk pembelian ini dan berikutnya" if action=="yes" else "Ditolak"
    await callback.answer(label)
    await callback.message.edit_text(f"{label} · #{rid}\n{row['summary']}", parse_mode=None,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Daftar permintaan",callback_data="approval:list")]]))
    try:
        await bot.send_message(row["user_id"],f"Pembelian #{rid}: {label.lower()}.\n{row['summary']}",
                               reply_markup=continue_buttons(rid) if action=="yes" else None, parse_mode=None)
    except Exception:
        await callback.message.answer("Keputusan tersimpan. Notifikasi pembeli gagal dikirim.")


def pending_purchase(conn, uid):
    return conn.execute("""SELECT order_id,amount FROM orders WHERE user_id=?
                        AND payment_method='qris' AND status='pending' ORDER BY id LIMIT 1""",(uid,)).fetchone()


def remaining_bill_hint(uid):
    with get_db() as conn:
        next_bill = pending_purchase(conn, uid)
    if next_bill:
        return f"Masih ada tagihan {next_bill['order_id']}. Buka /tagihan untuk melihatnya."
    return "Tidak ada tagihan pembelian aktif."


@router.message(Command("tagihan"))
async def cmd_open_purchase(message: Message):
    if message.chat.id != message.from_user.id:
        return
    with get_db() as conn:
        order = pending_purchase(conn,message.from_user.id)
    if order is None:
        await message.answer("Tidak ada tagihan pembelian yang menunggu pembayaran.")
        return
    oid = order["order_id"]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Cek pembayaran",callback_data=f"chk:{oid}")],
        [InlineKeyboardButton(text="Batalkan pesanan",callback_data=f"cnl:{oid}")],
    ])
    await message.answer(f"Tagihan aktif {oid} · Rp {order['amount']:,}. Bayar lewat QR pada pesan tagihan awal, "
                         "cek statusnya, atau batalkan sebelum memesan lagi.",reply_markup=kb)


def one_purchase_at_a_time(handler):
    @wraps(handler)
    async def guarded(callback, approval_id=None):
        uid = callback.from_user.id
        if callback.message.chat.id != uid:
            await callback.answer("Gunakan chat pribadi bot.",show_alert=True)
            return
        token = uuid.uuid4().hex
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            order = pending_purchase(conn,uid)
            if not order:
                conn.execute("DELETE FROM checkout_leases WHERE user_id=? AND expires<=strftime('%s','now')",(uid,))
                acquired = conn.execute("""INSERT OR IGNORE INTO checkout_leases VALUES(?,?,strftime('%s','now')+180)""",
                                        (uid,token)).rowcount
        if order:
            await callback.answer(f"Tagihan {order['order_id']} masih aktif. Buka /tagihan untuk cek atau batalkan.",show_alert=True)
            return
        if not acquired:
            await callback.answer("Permintaan pembelianmu sedang diproses.",show_alert=True)
            return
        try:
            return await handler(callback,approval_id=approval_id)
        finally:
            with get_db() as conn:
                conn.execute("DELETE FROM checkout_leases WHERE user_id=? AND token=?",(uid,token))
    return guarded


@router.callback_query(F.data.startswith("po:"))
@one_purchase_at_a_time
async def cb_buy_preorder(callback: CallbackQuery, approval_id: int | None = None):
    parts = callback.data.split(":")
    if len(parts) == 5:  # Tombol lama untuk satu unit
        parts.insert(4, "1")
    _, pid, vid, price, qty_text, token = parts
    qty = int(qty_text)
    user = callback.from_user
    if user.id != callback.message.chat.id:
        await callback.answer("Buka produk lewat chat pribadi bot.", show_alert=True)
        return
    order_id = f"PO-{user.id}-{token}"
    with get_db() as conn:
        product = conn.execute("SELECT name,price FROM products WHERE id=? AND is_active=1",(int(pid),)).fetchone()
        variant = conn.execute("SELECT name,price FROM product_variants WHERE product_id=? AND id=?",(int(pid),int(vid))).fetchone() if int(vid) else None
        prior = conn.execute("SELECT 1 FROM orders WHERE order_id=?",(order_id,)).fetchone()
    if prior or not product or (int(vid) and not variant) or int(price)!=(variant or product)["price"] or not 1<=qty<=DAILY_LIMIT:
        await callback.answer("PO sudah tercatat atau pilihan berubah. Buka katalog lagi.", show_alert=True)
        return
    title = product["name"] + (f" / {variant['name']}" if variant else "")
    summary = f"Pre-order saldo · {title} × {qty} · Rp {qty*int(price):,}"
    if not await purchase_allowed(callback,int(price),summary,approval_id):
        return
    error = buy_preorder(order_id, user.id, user.username, user.full_name, int(pid), int(vid) or None, int(price), qty)
    if error:
        restore_unused_approval(approval_id)
        await callback.answer(error, show_alert=True)
        return
    try:
        shortage = next((r for r in restock_needs() if r["product_id"]==int(pid) and r["variant_id"]==(int(vid) or None)), None)
        if shortage:
            await bot.send_message(ADMIN_ID, f"🔔 PO lunas baru · {title}\nTotal kekurangan stok: {shortage['missing']} unit.",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                       InlineKeyboardButton(text="Lihat kebutuhan restok",callback_data="report:restock:0")]]),
                                   parse_mode=None)
    except TelegramAPIError as exc:
        logger.warning("Pengingat restok untuk %s gagal (%s)", order_id, type(exc).__name__)
    await callback.answer("PO lunas dan sudah masuk antrean.")
    await callback.message.answer(f"PO lunas · {order_id}\nSaldo terpotong Rp {int(price)*qty:,}. "
                                  f"{qty} unit akan dikirim ke chat ini saat pesanan lengkap.")


@router.callback_query(F.data.startswith("po_list:"))
async def cb_preorder_list(callback: CallbackQuery):
    if not is_admin(callback.from_user.id) or callback.message.chat.id != ADMIN_ID:
        await callback.answer("Khusus chat pribadi admin.", show_alert=True)
        return
    page = max(0, int(callback.data.split(":")[1]))
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM orders WHERE status IN ('po_wait','po_ready')").fetchone()[0]
        page = min(page, max(0, (total-1)//10))
        rows = conn.execute("""
            SELECT o.*, p.name AS product_name, v.name AS variant_name FROM orders o
            JOIN products p ON p.id=o.product_id LEFT JOIN product_variants v ON v.id=o.variant_id
            WHERE o.status IN ('po_wait','po_ready') ORDER BY o.id LIMIT 10 OFFSET ?
        """, (page*10,)).fetchall()
    lines = [f"Daftar PO lunas · {total} pesanan"]
    for r in rows:
        name = r["product_name"] + (f" / {r['variant_name']}" if r["variant_name"] else "")
        status = "menunggu stok" if r["status"] == "po_wait" else "menunggu pengiriman"
        lines.append(f"{r['order_id']} · {name} × {r['qty']} · Rp {r['amount']:,}\nPembeli {r['user_id']} · {status}")
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="Sebelumnya", callback_data=f"po_list:{page-1}"))
    if (page+1)*10 < total:
        nav.append(InlineKeyboardButton(text="Berikutnya", callback_data=f"po_list:{page+1}"))
    buttons = ([nav] if nav else []) + [[InlineKeyboardButton(text="Kembali", callback_data="adm:menu")]]
    await callback.message.edit_text("\n\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode=None)
    await callback.answer()


async def deliver_next_preorder():
    order = next_delivery()
    if not order:
        return False
    oid = order["order_id"]
    name = order["product_name"] + (f" / {order['variant_name']}" if order["variant_name"] else "")
    try:
        doc = BufferedInputFile(order["delivered_data"].encode(), filename=f"{oid}.txt")
        await bot.send_document(chat_id=order["user_id"], document=doc, parse_mode=None,
                                caption=f"Pre-order {oid} · {name[:180]}\nProdukmu sudah tersedia. Data pesanan ada di file ini.")
    except Exception as exc:
        logger.warning("Pengiriman PO %s tertunda (%s)", oid, type(exc).__name__)
        return True
    with get_db() as conn:
        conn.execute("UPDATE orders SET status='delivered', po_retry_at=NULL WHERE order_id=? AND status='po_ready'", (oid,))
    return True


async def preorder_delivery_loop():
    while True:
        po_wakeup.clear()
        try:
            while await deliver_next_preorder():
                pass
        except Exception:
            logger.exception("Pemrosesan antrean PO tertunda")
        try:
            await asyncio.wait_for(po_wakeup.wait(), timeout=30)
        except asyncio.TimeoutError:
            pass


@router.callback_query(F.data.startswith("obuy:"))
@one_purchase_at_a_time
async def cb_order_buy(callback: CallbackQuery, approval_id: int | None = None):
    _, method, prod_s, var_s, qty_s = callback.data.split(":", 4)
    prod_id = int(prod_s)
    var_id = int(var_s) if int(var_s) > 0 else None
    qty = max(1, int(qty_s))

    upsert_user(callback.from_user.id, callback.from_user.username, callback.from_user.full_name)

    with get_db() as conn:
        prod = conn.execute("SELECT * FROM products WHERE id = ? AND is_active = 1", (prod_id,)).fetchone()
        if not prod:
            await callback.answer("Produk tidak ditemukan.", show_alert=True)
            return
        if var_id is not None:
            var = conn.execute("SELECT * FROM product_variants WHERE id = ? AND product_id = ?", (var_id, prod_id)).fetchone()
            if not var:
                await callback.answer("Variasi tidak ditemukan.", show_alert=True)
                return
            unit_price = int(var["price"])
            item_title = f"{prod['name']} - {var['name']}"
        else:
            unit_price = int(prod["price"])
            item_title = prod["name"]

    avail, _, _ = get_stock_stats(prod_id, var_id)
    if avail < qty:
        await callback.answer(f"Stok tidak cukup (tersedia: {avail}).", show_alert=True)
        return
    if unit_price <= 0:
        await callback.answer("Harga belum diatur.", show_alert=True)
        return

    base_amount = unit_price * qty
    if method not in ("bal","qris"):
        await callback.answer("Metode pembayaran tidak tersedia.")
        return
    summary = f"{'Saldo' if method=='bal' else 'QRIS'} · {item_title} × {qty} · Rp {base_amount:,}"
    if not await purchase_allowed(callback,unit_price,summary,approval_id):
        return
    order_id = f"INV-{uuid.uuid4().hex[:10].upper()}"
    customer_name = callback.from_user.full_name or f"User-{callback.from_user.id}"

    if method == "bal":
        ok, bal_before, bal_after = deduct_user_balance(callback.from_user.id, base_amount)
        if not ok:
            restore_unused_approval(approval_id)
            await callback.answer(
                f"Saldo tidak cukup! Saldo kamu Rp {bal_before:,}, butuh Rp {base_amount:,}.",
                show_alert=True,
            )
            return

        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, trx_id, user_id, username, full_name,
                    product_id, variant_id, qty, unit_price, amount, unique_code, payment_method, status
                )
                VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'balance', 'pending')
                """,
                (
                    order_id,
                    callback.from_user.id,
                    callback.from_user.username,
                    customer_name,
                    prod_id,
                    var_id,
                    qty,
                    unit_price,
                    base_amount,
                ),
            )

        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.answer("Pembayaran saldo berhasil, memproses akun...")
        await fulfill_paid_order(order_id, bal_before=bal_before, bal_after=bal_after)
        return

    uniq_code = generate_unique_code_1_100()
    total_amount = base_amount + uniq_code

    await callback.answer("Membuat QRIS...")
    res = await payinaja.create_qris(amount=total_amount, reference_id=order_id, customer_name=customer_name)
    if not res.get("ok"):
        restore_unused_approval(approval_id)
        logger.error("Payinaja create_qris gagal: %s", res)
        detail = res.get("message") or res.get("error") or str(res)
        await callback.message.answer(
            f"❌ Gagal membuat tagihan QRIS Payinaja.\n<code>{html.escape(detail[:300])}</code>",
            parse_mode="HTML",
        )
        return

    info = extract_qris_info(res)
    trx_id = info["trx_id"]

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, trx_id, user_id, username, full_name,
                product_id, variant_id, qty, unit_price, amount, unique_code, payment_method, status, qr_string, qr_url
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'qris', 'pending', ?, ?)
            """,
            (
                order_id,
                trx_id,
                callback.from_user.id,
                callback.from_user.username,
                customer_name,
                prod_id,
                var_id,
                qty,
                unit_price,
                total_amount,
                uniq_code,
                info["qr_string"],
                info["qr_url"],
            ),
        )

    pay_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔍 Cek Pembayaran", callback_data=f"chk:{order_id}")],
            [InlineKeyboardButton(text="❌ Batalkan Order", callback_data=f"cnl:{order_id}")],
        ]
    )

    caption = (
        f"🧾 <b>TAGIHAN QRIS DIBUAT</b>\n\n"
        f"• Order ID : <code>{order_id}</code>\n"
        f"• Produk : <b>{html.escape(item_title)}</b>\n"
        f"• Jumlah : {qty}\n"
        f"• Harga Produk : Rp {base_amount:,}\n"
        f"• Kode Unik : <b>+{uniq_code}</b>\n"
        f"• Total Bayar : <b>Rp {total_amount:,}</b>\n"
        f"• Batas Waktu : {ORDER_TIMEOUT_MINUTES} menit"
    )

    sent_qr = None
    if info["qr_url"]:
        try:
            sent_qr = await callback.message.answer_photo(photo=info["qr_url"], caption=caption, reply_markup=pay_kb, parse_mode="HTML")
        except Exception:
            info["qr_url"] = ""

    if not info["qr_url"] and info["qr_string"]:
        qr_bytes = make_qr_bytes(info["qr_string"])
        sent_qr = await callback.message.answer_photo(
            photo=BufferedInputFile(qr_bytes, filename=f"{order_id}.png"),
            caption=caption,
            reply_markup=pay_kb,
            parse_mode="HTML",
        )
    elif not info["qr_url"]:
        sent_qr = await callback.message.answer(caption, reply_markup=pay_kb, parse_mode="HTML")

    if sent_qr:
        qr_messages[order_id] = (sent_qr.chat.id, sent_qr.message_id)

    if trx_id and order_id not in active_pollers:
        active_pollers[order_id] = asyncio.create_task(
            poll_payment_task(order_id, trx_id, callback.message.chat.id, is_deposit=False)
        )


@router.callback_query(F.data.startswith("dep:adj:"))
async def cb_dep_adj(callback: CallbackQuery):
    _, _, amt_s, action = callback.data.split(":", 3)
    amt = int(amt_s)
    step = 5000
    if action == "inc":
        amt += step
    elif action == "dec":
        amt = max(1, amt - step)
    txt, kb = build_deposit_view(amt, callback.from_user.id)
    try:
        await callback.message.edit_text(txt, reply_markup=kb)
    except Exception:
        pass
    await callback.answer()


async def create_fixed_access_qr(ref, customer_name):
    # The gateway adds its fee on top of the submitted merchant amount.
    net = ACCESS_FEE
    for attempt in range(3):
        merchant_ref = ref if attempt == 0 else f"{ref}-{attempt+1}"
        response = await payinaja.create_qris(amount=net, reference_id=merchant_ref, customer_name=customer_name)
        info = extract_qris_info(response)
        if not response.get("ok") or not info["trx_id"]:
            logger.warning("QR akses ditolak gateway: HTTP %s", response.get("http_status"))
            raise ValueError("Gateway gagal membuat tagihan")
        total = int(info["total_amount"])
        if total == ACCESS_FEE and (info["qr_string"] or info["qr_url"]):
            return info
        # This quote has never been shown to the customer.
        try:
            await payinaja.cancel_transaction(info["trx_id"])
        except Exception as exc:
            logger.warning("Pembatalan penawaran QR akses tertunda (%s)", type(exc).__name__)
        if total <= 0 or total == ACCESS_FEE:
            break
        if attempt == 0:
            net = (net * ACCESS_FEE + total // 2) // total
        else:
            net += ACCESS_FEE - total
        if not 0 < net <= ACCESS_FEE:
            break
    raise ValueError("Gateway belum menyediakan QR tepat Rp50.000")


@router.callback_query(F.data == "fee:create")
async def cb_access_invoice(callback: CallbackQuery):
    uid = callback.from_user.id
    if callback.message.chat.id != uid:
        await callback.answer("Gunakan chat pribadi bot.", show_alert=True)
        return
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        access = checkout_access(conn, uid)
        invoice = conn.execute("SELECT * FROM access_invoices WHERE user_id=? AND status IN ('creating','pending')",
                               (uid,)).fetchone()
        if access == "pending" and invoice is None:
            ref = f"ACCESS-{uuid.uuid4().hex}"
            conn.execute("INSERT INTO access_invoices(reference,user_id,amount,status) VALUES(?,?,?,'creating')",
                         (ref, uid, ACCESS_FEE))
    if access != "pending":
        reason = "Perlu persetujuan ulang dari admin." if access == "revoked" else "Akses belanja kamu sudah aktif."
        await callback.answer(reason, show_alert=True)
        return
    await callback.answer()
    if invoice is None:
        try:
            info = await create_fixed_access_qr(ref, callback.from_user.full_name)
            with get_db() as conn:
                conn.execute("""UPDATE access_invoices SET status='pending',trx_id=?,qr_string=?,qr_url=?
                                WHERE reference=? AND status='creating'""",
                             (info["trx_id"], info["qr_string"], info["qr_url"], ref))
                invoice = conn.execute("SELECT * FROM access_invoices WHERE reference=?", (ref,)).fetchone()
        except Exception as exc:
            logger.warning("Pembuatan QR akses %s gagal (%s)", ref, type(exc).__name__)
            with get_db() as conn:
                conn.execute("UPDATE access_invoices SET status='failed' WHERE reference=? AND status='creating'", (ref,))
            await callback.message.answer("Tagihan akses belum tersedia. Silakan coba lagi.")
            return
    if invoice["status"] == "creating":
        await callback.message.answer("Tagihan akses sedang disiapkan. Coba lagi sebentar.")
        return
    ref = invoice["reference"]
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Cek pembayaran akses", callback_data=f"fee:check:{ref}")]])
    caption = f"Biaya akses belanja sekali bayar · Rp50.000\nPenambahan saldo: Rp0\nReferensi: {ref}"
    if invoice["qr_string"]:
        photo = BufferedInputFile(make_qr_bytes(invoice["qr_string"]), filename="akses.png")
    else:
        photo = invoice["qr_url"]
    try:
        await callback.message.answer_photo(photo=photo, caption=caption, reply_markup=kb)
    except TelegramBadRequest:
        if invoice["qr_string"]:
            doc = BufferedInputFile(make_qr_bytes(invoice["qr_string"]), filename="akses.png")
            await callback.message.answer_document(document=doc, caption=caption, reply_markup=kb)
        elif invoice["qr_url"].startswith("https://"):
            kb.inline_keyboard.insert(0, [InlineKeyboardButton(text="Buka QR pembayaran", url=invoice["qr_url"])])
            await callback.message.answer(caption, reply_markup=kb)
        else:
            await callback.message.answer("Gambar QR belum bisa ditampilkan. Hubungi admin dengan referensi " + ref)


async def reconcile_access_invoice(invoice):
    result = await payinaja.get_transaction(invoice["trx_id"])
    if result.get("http_status") != 200:
        return "pending"
    data = result.get("data") or {}
    if data.get("success") is False:
        return "pending"
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    status = str(payload.get("status", "")).lower()
    if status == "success":
        merchant_ref = payload.get("merchant_ref") or payload.get("reference_id")
        ref = invoice["reference"]
        if merchant_ref and merchant_ref not in {ref, f"{ref}-2", f"{ref}-3"}:
            return "pending"
        if payload.get("total_amount") is not None and int(payload["total_amount"]) != invoice["amount"]:
            return "pending"
        status = "paid"
    elif status not in {"expired", "failed", "cancelled"}:
        return "pending"
    with get_db() as conn:
        changed = conn.execute("""UPDATE access_invoices SET status=?,
                    paid_at=CASE WHEN ?='paid' THEN CURRENT_TIMESTAMP END
                    WHERE reference=? AND status='pending'""",(status,status,invoice["reference"])).rowcount
        access = checkout_access(conn, invoice["user_id"])
    if changed and status == "paid":
        message = "Biaya akses Rp50.000 lunas. Saldo belanja tidak berubah."
        message += " Hubungi admin untuk persetujuan ulang." if access=="revoked" else " Kamu bisa langsung beli dan PO."
        await bot.send_message(invoice["user_id"],message)
    return status


@router.callback_query(F.data.startswith("fee:check:"))
async def cb_check_access(callback: CallbackQuery):
    uid = callback.from_user.id
    ref = callback.data.split(":", 2)[2]
    with get_db() as conn:
        invoice = conn.execute("SELECT * FROM access_invoices WHERE reference=? AND user_id=?", (ref, uid)).fetchone()
    if not invoice or callback.message.chat.id != uid:
        await callback.answer("Tagihan tidak tersedia.", show_alert=True)
        return
    await callback.answer()
    status = invoice["status"]
    if status == "pending":
        status = await reconcile_access_invoice(invoice)
    label = {"paid":"Lunas","pending":"Menunggu pembayaran","expired":"Kedaluwarsa","cancelled":"Dibatalkan","failed":"Gagal"}
    await callback.message.answer("Status pembayaran akses: " + label.get(status,status))


async def access_payment_loop():
    while True:
        with get_db() as conn:
            conn.execute("""UPDATE access_invoices SET status='failed' WHERE status='creating'
                         AND created_at<datetime('now','-5 minutes')""")
            invoices = conn.execute("SELECT * FROM access_invoices WHERE status='pending'").fetchall()
        for invoice in invoices:
            try:
                await reconcile_access_invoice(invoice)
            except Exception as exc:
                logger.warning("Pengecekan akses %s tertunda (%s)", invoice["reference"], type(exc).__name__)
        await asyncio.sleep(10)


@router.callback_query(F.data == "dep:custom")
async def cb_dep_custom(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserStates.deposit_custom_amount)
    await callback.message.answer(
        "✏️ Masukkan nominal deposit (angka Rp, contoh: <code>25000</code>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("dep:qris:"))
async def cb_dep_qris(callback: CallbackQuery):
    base_amount = int(callback.data.split(":")[2])
    upsert_user(callback.from_user.id, callback.from_user.username, callback.from_user.full_name)
    order_id = f"DEP-{uuid.uuid4().hex[:10].upper()}"
    customer_name = callback.from_user.full_name or f"User-{callback.from_user.id}"
    uniq_code = generate_unique_code_1_100()
    total_amount = base_amount + uniq_code

    await callback.answer("Membuat QRIS deposit...")
    res = await payinaja.create_qris(amount=total_amount, reference_id=order_id, customer_name=customer_name)
    if not res.get("ok"):
        logger.error("Payinaja create_qris deposit gagal: %s", res)
        detail = res.get("message") or res.get("error") or str(res)
        await callback.message.answer(
            f"❌ Gagal membuat QRIS deposit Payinaja.\n<code>{html.escape(detail[:300])}</code>",
            parse_mode="HTML",
        )
        return

    info = extract_qris_info(res)
    trx_id = info["trx_id"]

    with get_db() as conn:
        first_prod = conn.execute("SELECT id FROM products LIMIT 1").fetchone()
        dummy_pid = first_prod["id"] if first_prod else 0
        if dummy_pid:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, trx_id, user_id, username, full_name,
                    product_id, variant_id, qty, unit_price, amount, unique_code, payment_method, status, qr_string, qr_url
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, ?, ?, 'deposit_qris', 'pending', ?, ?)
                """,
                (
                    order_id,
                    trx_id,
                    callback.from_user.id,
                    callback.from_user.username,
                    customer_name,
                    dummy_pid,
                    base_amount,
                    total_amount,
                    uniq_code,
                    info["qr_string"],
                    info["qr_url"],
                ),
            )

    dep_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Batalkan Deposit", callback_data=f"cnl:{order_id}")],
        ]
    )

    caption = (
        f"💰 <b>DEPOSIT SALDO QRIS</b>\n\n"
        f"• Order ID : <code>{order_id}</code>\n"
        f"• Nominal : Rp {base_amount:,}\n"
        f"• Kode Unik : <b>+{uniq_code}</b>\n"
        f"• Total Bayar : <b>Rp {total_amount:,}</b>\n"
        f"• Batas Waktu : {ORDER_TIMEOUT_MINUTES} menit"
    )
    sent_qr = None
    if info["qr_string"]:
        qr_bytes = make_qr_bytes(info["qr_string"])
        sent_qr = await callback.message.answer_photo(
            photo=BufferedInputFile(qr_bytes, filename=f"{order_id}.png"),
            caption=caption,
            reply_markup=dep_kb,
            parse_mode="HTML",
        )
    else:
        sent_qr = await callback.message.answer(caption, reply_markup=dep_kb, parse_mode="HTML")

    if sent_qr:
        qr_messages[order_id] = (sent_qr.chat.id, sent_qr.message_id)

    if trx_id and order_id not in active_pollers:
        active_pollers[order_id] = asyncio.create_task(
            poll_payment_task(order_id, trx_id, callback.message.chat.id, is_deposit=True, deposit_amount=base_amount)
        )


@router.callback_query(F.data.startswith("dep:manual:"))
async def cb_dep_manual(callback: CallbackQuery):
    amount = int(callback.data.split(":")[2])
    await callback.answer()

    caption = (
        f"🏦 <b>DEPOSIT MANUAL (QRIS OWNER)</b>\n\n"
        f"• Nominal : <b>Rp {amount:,}</b>\n"
        f"• User ID : <code>{callback.from_user.id}</code>\n"
        f"• Owner : {ADMIN_CONTACT_HTML}\n\n"
        f"Scan QRIS di atas sesuai nominal, lalu kirim bukti transfer/pembayaran ke admin beserta <b>User ID</b> Anda."
    )

    qris_src = get_manual_qris_source()
    if qris_src:
        try:
            if qris_src.startswith("http://") or qris_src.startswith("https://"):
                await callback.message.answer_photo(photo=qris_src, caption=caption, parse_mode="HTML")
                return
            local_path = qris_src if os.path.isabs(qris_src) else os.path.join(os.getcwd(), qris_src)
            if os.path.isfile(local_path):
                await callback.message.answer_photo(photo=FSInputFile(local_path), caption=caption, parse_mode="HTML")
                return
            await callback.message.answer_photo(photo=qris_src, caption=caption, parse_mode="HTML")
            return
        except Exception as e:
            logger.warning("Gagal kirim QRIS manual (%s): %s", qris_src, e)

    await callback.message.answer(
        f"🏦 <b>DEPOSIT MANUAL</b>\n\n"
        f"• Nominal : <b>Rp {amount:,}</b>\n"
        f"• User ID : <code>{callback.from_user.id}</code>\n"
        f"• Owner : {ADMIN_CONTACT_HTML}\n\n"
        f"<i>QRIS manual owner belum dipasang. Silakan hubungi admin toko beserta bukti transfer dan User ID di atas.</i>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm:restock_cfg")
async def cb_adm_restock_cfg(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    txt, kb = build_restock_notify_view()
    try:
        await callback.message.edit_text(txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(txt, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("adm:rtoggle:"))
async def cb_adm_rtoggle(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    target = callback.data.split(":")[2]
    if target == "log":
        set_restock_notify_flag("log", not RESTOCK_NOTIFY_LOG)
    elif target == "users":
        set_restock_notify_flag("users", not RESTOCK_NOTIFY_USERS)
    txt, kb = build_restock_notify_view()
    try:
        await callback.message.edit_text(txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await callback.answer("Pengaturan diupdate.")


@router.callback_query(F.data.startswith("adm:rset:"))
async def cb_adm_rset(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    mode = callback.data.split(":")[2]
    val = mode == "all_on"
    set_restock_notify_flag("log", val)
    set_restock_notify_flag("users", val)
    txt, kb = build_restock_notify_view()
    try:
        await callback.message.edit_text(txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await callback.answer("Semua notif stok diatur." if val else "Semua notif stok dimatikan.")


@router.callback_query(F.data == "adm:set_qris")
async def cb_adm_set_qris(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.set_manual_qris)
    cur_val = get_manual_qris_source() or "(belum diatur)"
    await callback.message.edit_text(
        f"🖼️ <b>ATUR QRIS MANUAL OWNER</b>\n\n"
        f"• Status Saat Ini : <code>{html.escape(cur_val)}</code>\n\n"
        f"Kirimkan <b>foto gambar QRIS</b> langsung, atau kirimkan <b>URL gambar / nama file lokal</b> (contoh: <code>qris_owner.png</code>).\n"
        f"Ketik /batal untuk batal.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("chk:"))
async def cb_check_payment(callback: CallbackQuery):
    order_id = callback.data.split(":", 1)[1]
    with get_db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order or order["user_id"] != callback.from_user.id or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Order tidak ditemukan.", show_alert=True)
        return
    if order["status"] == "delivered":
        await delete_qr_message(order_id, callback.message.chat.id, callback.message.message_id)
        await callback.answer("Order ini sudah selesai!", show_alert=True)
        return
    if not order["trx_id"]:
        await callback.answer("TRX ID belum tersedia.", show_alert=True)
        return

    res = await payinaja.get_transaction(order["trx_id"])
    data = res.get("data") or {}
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    status = str(payload.get("status", "pending")).lower()

    if status in {"failed","expired","cancelled"} and res.get("http_status")==200:
        with get_db() as conn:
            conn.execute("UPDATE orders SET status=? WHERE order_id=? AND status='pending'",(status,order_id))
        await callback.answer("Tagihan ini sudah ditutup. " + remaining_bill_hint(callback.from_user.id),show_alert=True)
        return
    if status == "success":
        await callback.answer("Pembayaran LUNAS!", show_alert=True)
        await fulfill_paid_order(order_id)
    else:
        await callback.answer(f"Status: {status.upper()}", show_alert=True)


@router.callback_query(F.data.startswith("cnl:"))
async def cb_cancel_order(callback: CallbackQuery):
    order_id = callback.data.split(":", 1)[1]
    with get_db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order or order["user_id"] != callback.from_user.id or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Order tidak ditemukan.", show_alert=True)
        return
    if order_id.startswith("PO-") or order["status"] != "pending":
        label = {"failed":"gagal","expired":"kedaluwarsa","cancelled":"dibatalkan","delivered":"selesai"}.get(order["status"],"diproses")
        await callback.answer(f"Pesanan {order_id} sudah {label}. " + remaining_bill_hint(callback.from_user.id), show_alert=True)
        return

    if order["trx_id"] and order["status"] == "pending":
        try:
            result = await payinaja.cancel_transaction(order["trx_id"])
            if result.get("http_status") != 200 or result.get("data",{}).get("success") is False:
                await callback.answer("Pembatalan belum dikonfirmasi. Cek pembayaran dulu.",show_alert=True)
                return
        except Exception:
            await callback.answer("Gateway belum bisa dihubungi. Tagihan tetap aktif.",show_alert=True)
            return

    with get_db() as conn:
        changed = conn.execute("UPDATE orders SET status='cancelled' WHERE order_id=? AND status='pending'",(order_id,)).rowcount
    if not changed:
        await callback.answer("Status pembayaran sudah berubah.",show_alert=True)
        return
    task = active_pollers.pop(order_id, None)
    if task:
        task.cancel()

    await delete_qr_message(order_id, callback.message.chat.id, callback.message.message_id)
    try:
        await callback.message.delete()
    except Exception:
        pass
    is_dep = order_id.startswith("DEP-") or str(order["payment_method"] or "").startswith("deposit")
    await callback.answer("Deposit dibatalkan." if is_dep else "Order dibatalkan.", show_alert=True)


@router.callback_query(F.data.in_({"adm:add_saldo","adm:manual_deposit"}))
async def cb_adm_add_saldo(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.update_data(manual_deposit=callback.data=="adm:manual_deposit")
    await state.set_state(AdminStates.add_saldo_user)
    await callback.message.edit_text(
        ("Setelah transfer deposit terverifikasi, masukkan ID Telegram pembeli." if callback.data=="adm:manual_deposit" else "💵 <b>ADD SALDO USER (1/2)</b>\n\nMasukkan <b>User ID Telegram</b> atau <code>@username</code> target.\nKetik /batal untuk batal."),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:quick_add_saldo:"))
async def cb_adm_quick_add_saldo(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    target_uid = int(callback.data.split(":")[2])
    upsert_user(target_uid)
    cur_bal = get_user_balance(target_uid)
    await state.update_data(target_uid=target_uid, target_label=str(target_uid), manual_deposit=False)
    await state.set_state(AdminStates.add_saldo_amount)
    await callback.message.answer(
        f"💵 <b>ADD SALDO USER (2/2)</b>\n\n"
        f"• Target ID : <code>{target_uid}</code>\n"
        f"• Saldo Saat Ini : <b>Rp {cur_bal:,}</b>\n\n"
        f"Masukkan nominal saldo yang ingin ditambah (contoh: <code>50000</code>, atau minus untuk potong saldo). Ketik /batal untuk batal:",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:users:"))
async def cb_adm_users_list(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    page = int(callback.data.split(":")[2])
    txt, kb = build_users_list_view(page=page)
    try:
        await callback.message.edit_text(txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await callback.message.answer(txt, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "adm:search_user")
async def cb_adm_search_user(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.search_user_query)
    await callback.message.edit_text(
        "🔎 <b>CARI ID / USN USER</b>\n\nMasukkan <b>User ID</b>, <code>@username</code>, atau potongan nama/username yang ingin dicari.\nKetik /batal untuk batal.",
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "adm:stats")
async def cb_adm_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    with get_db() as conn:
        p_cnt = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
        s_avail = conn.execute("SELECT COUNT(*) AS c FROM stock_items WHERE status = 'available'").fetchone()["c"]
        s_sold = conn.execute("SELECT COUNT(*) AS c FROM stock_items WHERE status = 'sold'").fetchone()["c"]
        o_paid = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(amount), 0) AS omzet FROM orders WHERE status IN ('paid', 'delivered')"
        ).fetchone()
        u_cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]

    await callback.message.edit_text(
        f"📊 <b>STATISTIK RINGKAS</b>\n\n"
        f"• Total Produk : {p_cnt}\n"
        f"• Stok Tersedia : {s_avail}\n"
        f"• Stok Terjual : {s_sold}\n"
        f"• Order Sukses : {o_paid['c']}\n"
        f"• Total Omzet : Rp {int(o_paid['omzet']):,}\n"
        f"• User Terdaftar : {u_cnt}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")]]),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm:menu")
async def cb_adm_menu_cb(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.message.edit_text(
        "⚙️ <b>PANEL ADMIN AUTOSTORE</b>\n\nPilih menu pengelolaan di bawah:",
        reply_markup=admin_menu_keyboard(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm:add_prod")
async def cb_adm_add_prod(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.add_prod_code)
    await callback.message.edit_text("➕ <b>TAMBAH PRODUK (1/5)</b>\n\nMasukkan <b>Kode Produk</b> unik (contoh: <code>Aptv+</code>):", parse_mode="HTML")


@router.callback_query(F.data == "adm:list_prod")
async def cb_adm_list_prod(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    with get_db() as conn:
        products = conn.execute("SELECT * FROM products ORDER BY name COLLATE NOCASE ASC").fetchall()
    if not products:
        await callback.message.edit_text(
            "Belum ada produk.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")]]),
        )
        return
    rows = []
    for p in products:
        avail, _, _ = get_stock_stats(p["id"], None)
        st_icon = "🟢" if p["is_active"] else "🔴"
        rows.append([InlineKeyboardButton(text=f"{st_icon} [{p['code']}] {p['name']} (Stok:{avail})", callback_data=f"adm:prod:{p['id']}")])
    rows.append([InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")])
    await callback.message.edit_text("📦 <b>KELOLA PRODUK</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


@router.callback_query(F.data.startswith("adm:prod:"))
async def cb_adm_prod_detail(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    prod_id = int(callback.data.split(":")[2])
    with get_db() as conn:
        p = conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,)).fetchone()
        if not p:
            await callback.answer("Produk tidak ada.", show_alert=True)
            return
        variants = conn.execute("SELECT * FROM product_variants WHERE product_id = ? ORDER BY id ASC", (prod_id,)).fetchall()

    avail, sold, total = get_stock_stats(prod_id, None)
    var_txt = "\n".join(f"• {html.escape(v['name'])} — Rp {v['price']:,}" for v in variants) or "• Tidak ada variasi"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✏️ Nama", callback_data=f"adm:pfield:{prod_id}:name"),
                InlineKeyboardButton(text="📝 Desk", callback_data=f"adm:pfield:{prod_id}:description"),
                InlineKeyboardButton(text="💰 Harga", callback_data=f"adm:pfield:{prod_id}:price"),
            ],
            [
                InlineKeyboardButton(text="🧩 Format Stok", callback_data=f"adm:pfmt:{prod_id}"),
                InlineKeyboardButton(text="🏷️ Label", callback_data=f"adm:pfield:{prod_id}:delivery_label"),
            ],
            [
                InlineKeyboardButton(text="🔥 Populer" + (" ✅" if p["is_popular"] else ""), callback_data=f"adm:pbadge:{prod_id}:pop"),
                InlineKeyboardButton(text="⚡ FS" + (" ✅" if p["is_flash_sale"] else ""), callback_data=f"adm:pbadge:{prod_id}:fs"),
                InlineKeyboardButton(text="📦 Grosir" + (" ✅" if p["is_grosir"] else ""), callback_data=f"adm:pbadge:{prod_id}:gr"),
            ],
            [
                InlineKeyboardButton(text="➕ Tambah Variasi", callback_data=f"adm:vadd:{prod_id}"),
                InlineKeyboardButton(text="🎛️ Daftar Variasi", callback_data=f"adm:vlist:{prod_id}"),
            ],
            [
                InlineKeyboardButton(text="🗑️ Hapus Produk", callback_data=f"adm:pdel_ask:{prod_id}"),
                InlineKeyboardButton(text="« Daftar Produk", callback_data="adm:list_prod"),
            ],
        ]
    )

    await callback.message.edit_text(
        f"📦 <b>{html.escape(p['name'])}</b> (<code>{html.escape(p['code'])}</code>)\n"
        f"• Harga : Rp {p['price']:,}\n"
        f"• Stok : {avail} (Terjual: {sold} / Total: {total})\n"
        f"• Format : <code>{html.escape(p['stock_format'])}</code> | Label : <code>{html.escape(p['delivery_label'] or '-')}</code>\n"
        f"• Desk : {html.escape(p['description'] or '-')}\n\n"
        f"<b>Variasi:</b>\n{var_txt}",
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:pfmt:"))
async def cb_adm_pfmt(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    prod_id = int(callback.data.split(":")[2])
    await state.update_data(edit_prod_id=prod_id)
    await state.set_state(AdminStates.edit_prod_format_preset)
    await callback.message.edit_text(
        build_stock_format_picker_text("UBAH FORMAT STOK PRODUK") + "\n\nKetik /batal untuk batal.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:pbadge:"))
async def cb_adm_pbadge(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    _, _, prod_s, kind = callback.data.split(":")
    prod_id = int(prod_s)
    col_map = {"pop": "is_popular", "fs": "is_flash_sale", "gr": "is_grosir"}
    col = col_map.get(kind)
    if col:
        with get_db() as conn:
            cur_v = conn.execute(f"SELECT {col} FROM products WHERE id = ?", (prod_id,)).fetchone()[col]
            conn.execute(f"UPDATE products SET {col} = ? WHERE id = ?", (0 if cur_v else 1, prod_id))
    await cb_adm_prod_detail(callback, state)


@router.callback_query(F.data.startswith("adm:pfield:"))
async def cb_adm_pfield(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    _, _, prod_s, field = callback.data.split(":")
    await state.update_data(edit_prod_id=int(prod_s), edit_field=field)
    await state.set_state(AdminStates.edit_prod_field)
    await callback.message.edit_text(f"✏️ Masukkan nilai baru untuk <b>{html.escape(field)}</b>:", parse_mode="HTML")


@router.callback_query(F.data.startswith("adm:vadd:"))
async def cb_adm_vadd(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.update_data(var_prod_id=int(callback.data.split(":")[2]))
    await state.set_state(AdminStates.add_var_name)
    await callback.message.edit_text("➕ Masukkan nama variasi (contoh: <code>30 Hari</code>):", parse_mode="HTML")


@router.callback_query(F.data.startswith("adm:vlist:"))
async def cb_adm_vlist(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    prod_id = int(callback.data.split(":")[2])
    with get_db() as conn:
        p = conn.execute("SELECT name FROM products WHERE id = ?", (prod_id,)).fetchone()
        variants = conn.execute("SELECT * FROM product_variants WHERE product_id = ? ORDER BY id ASC", (prod_id,)).fetchall()
    if not p:
        return
    rows = []
    for v in variants:
        av, _, _ = get_stock_stats(prod_id, v["id"])
        rows.append([
            InlineKeyboardButton(text=f"{v['name']} — Rp {v['price']:,} (Stok:{av})", callback_data=f"adm:vlist:{prod_id}"),
            InlineKeyboardButton(text="🗑️", callback_data=f"adm:vdel:{prod_id}:{v['id']}"),
        ])
    rows.append([InlineKeyboardButton(text="➕ Tambah Variasi", callback_data=f"adm:vadd:{prod_id}")])
    rows.append([InlineKeyboardButton(text="« Kembali ke Produk", callback_data=f"adm:prod:{prod_id}")])
    await callback.message.edit_text(
        f"🎛️ <b>KELOLA VARIASI — {html.escape(p['name'])}</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:vdel:"))
async def cb_adm_vdel(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    _, _, prod_s, var_s = callback.data.split(":")
    prod_id = int(prod_s)
    var_id = int(var_s)
    with get_db() as conn:
        conn.execute("DELETE FROM product_variants WHERE id = ? AND product_id = ?", (var_id, prod_id))
        rem = conn.execute("SELECT COUNT(*) AS c FROM product_variants WHERE product_id = ?", (prod_id,)).fetchone()["c"]
        if int(rem or 0) == 0:
            conn.execute("UPDATE products SET has_variants = 0 WHERE id = ?", (prod_id,))
    await callback.answer("Variasi dihapus.")
    callback.data = f"adm:vlist:{prod_id}"
    await cb_adm_vlist(callback)


@router.callback_query(F.data.startswith("adm:pdel_ask:"))
async def cb_adm_pdel_ask(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    prod_id = int(callback.data.split(":")[2])
    await callback.message.edit_text(
        "⚠️ Hapus produk ini beserta seluruh stoknya?",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Ya, Hapus", callback_data=f"adm:pdel_yes:{prod_id}"),
                    InlineKeyboardButton(text="❌ Batal", callback_data=f"adm:prod:{prod_id}"),
                ]
            ]
        ),
    )


@router.callback_query(F.data.startswith("adm:pdel_yes:"))
async def cb_adm_pdel_yes(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Akses ditolak.", show_alert=True)
        return
    prod_id = int(callback.data.split(":")[2])
    try:
        with get_db() as conn:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute("DELETE FROM restock_alerts WHERE product_id = ?;", (prod_id,))
            conn.execute("DELETE FROM orders WHERE product_id = ?;", (prod_id,))
            conn.execute("DELETE FROM stock_items WHERE product_id = ?;", (prod_id,))
            conn.execute("DELETE FROM product_variants WHERE product_id = ?;", (prod_id,))
            conn.execute("DELETE FROM products WHERE id = ?;", (prod_id,))
            conn.execute("PRAGMA foreign_keys = ON;")
    except Exception as e:
        logger.error("Gagal hapus produk %s: %s", prod_id, e)
        await callback.answer(f"Gagal hapus: {e}", show_alert=True)
        return

    await callback.answer("✅ Produk dihapus.")
    try:
        await callback.message.delete()
    except Exception:
        pass

    with get_db() as conn:
        products = conn.execute("SELECT * FROM products ORDER BY name COLLATE NOCASE ASC").fetchall()

    if not products:
        await callback.message.answer(
            "📦 Daftar produk sekarang kosong.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")]]
            ),
        )
        return

    rows = []
    for p in products:
        avail, _, _ = get_stock_stats(p["id"], None)
        st_icon = "🟢" if p["is_active"] else "🔴"
        rows.append([
            InlineKeyboardButton(
                text=f"{st_icon} [{p['code']}] {p['name']} (Stok:{avail})",
                callback_data=f"adm:prod:{p['id']}",
            )
        ])
    rows.append([InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")])
    await callback.message.answer(
        "📦 <b>KELOLA PRODUK</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm:pick_stock_prod")
async def cb_adm_pick_stock_prod(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    with get_db() as conn:
        products = conn.execute("SELECT * FROM products ORDER BY name COLLATE NOCASE ASC").fetchall()
        variants = conn.execute("SELECT * FROM product_variants ORDER BY id ASC").fetchall()
    var_map: dict[int, list] = {}
    for v in variants:
        var_map.setdefault(v["product_id"], []).append(v)

    rows = []
    for p in products:
        if p["id"] in var_map:
            for v in var_map[p["id"]]:
                av, _, _ = get_stock_stats(p["id"], v["id"])
                rows.append([InlineKeyboardButton(text=f"📥 {p['name']} - {v['name']} ({av})", callback_data=f"adm:sadd:{p['id']}:{v['id']}")])
        else:
            av, _, _ = get_stock_stats(p["id"], None)
            rows.append([InlineKeyboardButton(text=f"📥 {p['name']} ({av})", callback_data=f"adm:sadd:{p['id']}:0")])
    rows.append([InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")])
    await callback.message.edit_text("📥 <b>TAMBAH STOK</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


@router.callback_query(F.data.startswith("adm:sadd:"))
async def cb_adm_sadd(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    _, _, prod_s, var_s = callback.data.split(":")
    prod_id = int(prod_s)
    var_id = int(var_s) if int(var_s) > 0 else None
    with get_db() as conn:
        p = conn.execute("SELECT name, stock_format FROM products WHERE id = ?", (prod_id,)).fetchone()
    if not p:
        return
    await state.update_data(stock_prod_id=prod_id, stock_var_id=var_id, stock_format=p["stock_format"])
    await state.set_state(AdminStates.add_stock_data)
    await callback.message.edit_text(
        f"📥 Kirim stok untuk <b>{html.escape(p['name'])}</b>:\n\n"
        f"• Bisa kirim teks langsung atau upload file <code>.txt</code>\n"
        f"• Gunakan pemisah <code>|</code> antar field (contoh: <code>email@mail.com|pass|akses</code>)\n"
        f"• Ketik /batal untuk batal.",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm:pick_edit_stock")
async def cb_adm_pick_edit_stock(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    with get_db() as conn:
        products = conn.execute("SELECT * FROM products ORDER BY name COLLATE NOCASE ASC").fetchall()
    rows = [
        [InlineKeyboardButton(text=f"✏️ {p['name']}", callback_data=f"adm:slist:{p['id']}")]
        for p in products
    ]
    rows.append([InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")])
    await callback.message.edit_text("Pilih produk untuk edit/hapus stok:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("adm:slist:"))
async def cb_adm_slist(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    prod_id = int(callback.data.split(":")[2])
    with get_db() as conn:
        stocks = conn.execute(
            "SELECT * FROM stock_items WHERE product_id = ? AND status = 'available' ORDER BY id ASC LIMIT 15",
            (prod_id,),
        ).fetchall()
    if not stocks:
        await callback.message.edit_text(
            "Tidak ada stok tersedia.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Kembali", callback_data="adm:pick_edit_stock")]]),
        )
        return
    rows = []
    for s in stocks:
        prev = normalize_stock_line(s["raw_data"]).replace("\n", " / ")[:30]
        rows.append([
            InlineKeyboardButton(text=f"✏️ #{s['id']} {prev}", callback_data=f"adm:sedit:{s['id']}"),
            InlineKeyboardButton(text="🗑️", callback_data=f"adm:sdel:{s['id']}:{prod_id}"),
        ])
    rows.append([InlineKeyboardButton(text="« Kembali", callback_data="adm:pick_edit_stock")])
    await callback.message.edit_text("Pilih stok untuk edit atau hapus:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("adm:sdel:"))
async def cb_adm_sdel(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    _, _, stock_s, prod_s = callback.data.split(":")
    with get_db() as conn:
        conn.execute("DELETE FROM stock_items WHERE id = ? AND status = 'available'", (int(stock_s),))
    await callback.answer("Stok dihapus.")
    callback.data = f"adm:slist:{prod_s}"
    await cb_adm_slist(callback, state)


@router.callback_query(F.data.startswith("adm:sedit:"))
async def cb_adm_sedit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    stock_id = int(callback.data.split(":")[2])
    with get_db() as conn:
        s = conn.execute("SELECT * FROM stock_items WHERE id = ?", (stock_id,)).fetchone()
    if not s:
        return
    clean_raw = normalize_stock_line(s["raw_data"])
    await state.update_data(edit_stock_id=stock_id, edit_stock_prod_id=s["product_id"])
    await state.set_state(AdminStates.edit_stock_item)
    await callback.message.edit_text(f"✏️ Data saat ini:\n<code>{html.escape(clean_raw)}</code>\n\nKirim data stok baru:", parse_mode="HTML")


@router.callback_query(F.data == "adm:announce")
async def cb_adm_announce(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(
        "📢 <b>KIRIM PENGUMUMAN LANGSUNG</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"📣 Channel Info ({FORCE_JOIN_CHANNEL})", callback_data="adm:ann_to:info")],
                [InlineKeyboardButton(text=f"🧾 Channel Log ({LOG_CHANNEL})", callback_data="adm:ann_to:log")],
                [InlineKeyboardButton(text="👥 Broadcast Semua User", callback_data="adm:ann_to:users")],
                [InlineKeyboardButton(text="🌐 Info + Broadcast User", callback_data="adm:ann_to:both")],
                [InlineKeyboardButton(text="« Kembali", callback_data="adm:menu")],
            ]
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:ann_to:"))
async def cb_adm_ann_to(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.update_data(ann_target=callback.data.split(":")[2])
    await state.set_state(AdminStates.announce_text)
    await callback.message.edit_text("📢 Kirimkan isi pengumuman (HTML didukung). Ketik /batal untuk batal.", parse_mode="HTML")


async def dispatch_backup_to_telegram(is_auto: bool = False):
    zip_bytes, zip_name, stats = create_full_project_backup_zip()
    mode_label = "AUTO FULL BACKUP" if is_auto else "FULL BACKUP"
    sample_txt = ", ".join(f"<code>{html.escape(s)}</code>" for s in stats["sample"]) or "-"
    caption = (
        f"💾 <b>{mode_label} AUTOSTORE</b>\n"
        f"• Waktu : {now_wib_str()} WIB\n"
        f"• Total File : <b>{stats['files']}</b> file (~{stats['size_kb']} KB)\n"
        f"• Termasuk : {sample_txt}\n\n"
        f"<i>Berisi seluruh file project (termasuk bot.py, .env, database, dll.) untuk backup &amp; restore penuh.</i>"
    )
    doc = BufferedInputFile(zip_bytes, filename=zip_name)
    destinations = []
    if BACKUP_TARGET in {"admin", "both"} and ADMIN_ID:
        destinations.append(ADMIN_ID)
    if BACKUP_TARGET in {"log", "both"} and LOG_CHANNEL:
        destinations.append(LOG_CHANNEL)
    if not destinations and ADMIN_ID:
        destinations.append(ADMIN_ID)
    for dest in destinations:
        try:
            await bot.send_document(chat_id=dest, document=doc, caption=caption, parse_mode="HTML")
        except Exception as e:
            logger.warning("Gagal kirim backup ke %s: %s", dest, e)


async def auto_backup_loop():
    if AUTO_BACKUP_HOURS <= 0:
        return
    interval_sec = AUTO_BACKUP_HOURS * 3600
    while True:
        try:
            await asyncio.sleep(interval_sec)
            await dispatch_backup_to_telegram(is_auto=True)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Error loop auto backup: %s", e)


@router.message(Command("backup"))
async def cmd_backup_shortcut(message: Message):
    if not is_admin(message.from_user.id):
        return
    await dispatch_backup_to_telegram(is_auto=False)
    await message.answer("✅ Full backup project dikirim ke Telegram.")


@router.callback_query(F.data == "adm:backup_now")
async def cb_adm_backup_now(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.answer("Mengemas seluruh file project...")
    await dispatch_backup_to_telegram(is_auto=False)


@router.callback_query(F.data == "adm:restore_ask")
async def cb_adm_restore_ask(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.restore_waiting_file)
    await callback.message.edit_text(
        "♻️ <b>FULL RESTORE PROJECT</b>\n\n"
        "Kirimkan file <code>.zip</code> hasil backup bot untuk memulihkan seluruh file project (termasuk <code>bot.py</code>, <code>.env</code>, database, dll.).\n"
        "Ketik /batal untuk membatalkan.",
        parse_mode="HTML",
    )


def _parse_hhmm(raw: str) -> tuple[int, int]:
    try:
        parts = raw.split(":", 1)
        hh = max(0, min(23, int(parts[0])))
        mm = max(0, min(59, int(parts[1])))
        return hh, mm
    except Exception:
        return 0, 0


def seconds_until_next_wib(hh: int, mm: int) -> float:
    now = datetime.now(WIB)
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


def build_daily_recap_text() -> str:
    now = datetime.now(WIB)
    start_of_day_wib = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc_str = start_of_day_wib.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S")
    tgl_label = now.strftime("%d %B %Y")

    with get_db() as conn:
        order_stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_trx,
                COALESCE(SUM(CASE WHEN status IN ('paid', 'delivered') AND payment_method != 'deposit_qris' THEN 1 ELSE 0 END), 0) AS sukses_order,
                COALESCE(SUM(CASE WHEN status IN ('paid', 'delivered') AND payment_method != 'deposit_qris' THEN amount ELSE 0 END), 0) AS omzet_order,
                COALESCE(SUM(CASE WHEN status IN ('paid', 'delivered') AND payment_method = 'deposit_qris' THEN 1 ELSE 0 END), 0) AS sukses_depo,
                COALESCE(SUM(CASE WHEN status IN ('paid', 'delivered') AND payment_method = 'deposit_qris' THEN amount ELSE 0 END), 0) AS total_depo,
                COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) AS batal_order,
                COALESCE(SUM(CASE WHEN status = 'expired' THEN 1 ELSE 0 END), 0) AS exp_order
            FROM orders
            WHERE datetime(created_at) >= datetime(?)
            """,
            (start_utc_str,),
        ).fetchone()

        new_users = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE datetime(created_at) >= datetime(?)",
            (start_utc_str,),
        ).fetchone()["c"]

        total_users = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        avail_stock = conn.execute("SELECT COUNT(*) AS c FROM stock_items WHERE status = 'available'").fetchone()["c"]

        top_prods = conn.execute(
            """
            SELECT p.name, COALESCE(SUM(o.qty), 0) AS qty_sold, COALESCE(SUM(o.amount), 0) AS rev
            FROM orders o
            JOIN products p ON p.id = o.product_id
            WHERE o.status IN ('paid', 'delivered')
              AND o.payment_method != 'deposit_qris'
              AND datetime(o.created_at) >= datetime(?)
            GROUP BY p.id
            ORDER BY qty_sold DESC, rev DESC
            LIMIT 5
            """,
            (start_utc_str,),
        ).fetchall()

    top_lines = []
    if top_prods:
        for idx, tp in enumerate(top_prods, start=1):
            top_lines.append(f"  {idx}. {html.escape(tp['name'])} — {int(tp['qty_sold'])}x (Rp {int(tp['rev']):,})")
    else:
        top_lines.append("  - Belum ada penjualan produk hari ini")

    return (
        f"📊 <b>REKAP HARIAN AUTOSTORE ({tgl_label})</b>\n"
        f"🕒 Dicetak: {now_clock_str()} WIB\n\n"
        f"╔══════════════════════════════\n"
        f"• Order Sukses : <b>{int(order_stats['sukses_order'])}</b> trx\n"
        f"• Omzet Produk : <b>Rp {int(order_stats['omzet_order']):,}</b>\n"
        f"• Deposit Sukses : <b>{int(order_stats['sukses_depo'])}</b> trx (Rp {int(order_stats['total_depo']):,})\n"
        f"• Batal / Expired : {int(order_stats['batal_order'])} / {int(order_stats['exp_order'])}\n"
        f"• User Baru Hari Ini : +{int(new_users)} (Total: {int(total_users)})\n"
        f"• Sisa Stok Aktif : {int(avail_stock)} item\n"
        f"╚══════════════════════════════\n\n"
        f"<b>Terlaris Hari Ini:</b>\n" + "\n".join(top_lines)
    )


async def dispatch_daily_recap_to_telegram():
    recap_text = build_daily_recap_text()
    if not LOG_CHANNEL:
        logger.warning("LOG_CHANNEL belum diatur, rekap harian tidak dikirim ke bot.")
        return
    try:
        await bot.send_message(chat_id=LOG_CHANNEL, text=recap_text, parse_mode="HTML")
    except Exception as e:
        logger.warning("Gagal kirim rekap harian ke channel log %s: %s", LOG_CHANNEL, e)


async def daily_midnight_backup_and_recap_loop():
    hh, mm = _parse_hhmm(DAILY_SCHEDULE_TIME)
    logger.info("Jadwal harian backup & rekap aktif setiap %02d:%02d WIB.", hh, mm)
    while True:
        try:
            wait_sec = seconds_until_next_wib(hh, mm)
            await asyncio.sleep(wait_sec)
            await dispatch_daily_recap_to_telegram()
            await dispatch_backup_to_telegram(is_auto=True)
            await asyncio.sleep(65)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Error loop jadwal harian 00.00 WIB: %s", e)
            await asyncio.sleep(30)


@router.message(Command("rekap"))
async def cmd_rekap_shortcut(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(build_daily_recap_text(), parse_mode="HTML")


@router.callback_query(F.data == "adm:rekap_now")
async def cb_adm_rekap_now(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.answer("Menyiapkan rekap harian...")
    await callback.message.answer(build_daily_recap_text(), parse_mode="HTML")


async def main():
    logger.info("Menjalankan AutoStore v5 Telegram Bot...")
    fee_task = asyncio.create_task(access_payment_loop())
    po_task = asyncio.create_task(preorder_delivery_loop())
    backup_task = asyncio.create_task(auto_backup_loop())
    daily_task = asyncio.create_task(daily_midnight_backup_and_recap_loop())
    try:
        await dp.start_polling(bot)
    finally:
        fee_task.cancel()
        po_task.cancel()
        backup_task.cancel()
        daily_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
