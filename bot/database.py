import os
import io
import json
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from contextlib import contextmanager
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(PROJECT_DIR / ".env")
DB_PATH = str((PROJECT_DIR / os.getenv("DB_PATH", "store.db")).resolve())
WIB = ZoneInfo("Asia/Jakarta")


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _column_exists(conn: sqlite3.Connection, table: str, col: str) -> bool:
    cols = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(c["name"] == col for c in cols)


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT NULL,
                full_name TEXT NULL,
                balance INTEGER DEFAULT 0,
                is_popular_buyer INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                price INTEGER DEFAULT 0,
                has_variants INTEGER DEFAULT 0,
                is_flash_sale INTEGER DEFAULT 0,
                is_grosir INTEGER DEFAULT 0,
                is_popular INTEGER DEFAULT 0,
                sold_count INTEGER DEFAULT 0,
                stock_format TEXT DEFAULT 'auto',
                delivery_label TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS product_variants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                price INTEGER NOT NULL,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS stock_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                variant_id INTEGER NULL,
                raw_data TEXT NOT NULL,
                parsed_json TEXT NOT NULL,
                status TEXT DEFAULT 'available',
                order_id TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                sold_at TIMESTAMP NULL,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                FOREIGN KEY (variant_id) REFERENCES product_variants(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT UNIQUE NOT NULL,
                trx_id TEXT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NULL,
                full_name TEXT NULL,
                product_id INTEGER NOT NULL,
                variant_id INTEGER NULL,
                qty INTEGER DEFAULT 1,
                unit_price INTEGER DEFAULT 0,
                amount INTEGER NOT NULL,
                payment_method TEXT DEFAULT 'qris',
                status TEXT DEFAULT 'pending',
                qr_string TEXT NULL,
                qr_url TEXT NULL,
                delivered_data TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                paid_at TIMESTAMP NULL,
                FOREIGN KEY (product_id) REFERENCES products(id),
                FOREIGN KEY (variant_id) REFERENCES product_variants(id)
            );

            CREATE TABLE IF NOT EXISTS checkout_leases (
                user_id INTEGER PRIMARY KEY, token TEXT NOT NULL, expires INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_orders_buyer_payment ON orders(user_id,payment_method,status);
            CREATE TABLE IF NOT EXISTS purchase_approvals (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                summary TEXT NOT NULL,
                unit_price INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE INDEX IF NOT EXISTS idx_approval_user ON purchase_approvals(user_id,action,status);
            UPDATE purchase_approvals SET status='superseded'
            WHERE status='pending' AND user_id IN
                (SELECT user_id FROM purchase_approvals WHERE status IN ('approved','used'));
            CREATE TABLE IF NOT EXISTS access_invoices (
                reference TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount=50000),
                status TEXT NOT NULL,
                trx_id TEXT UNIQUE,
                qr_string TEXT,
                qr_url TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                paid_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_open_access_invoice
            ON access_invoices(user_id) WHERE status IN ('creating','pending');
            CREATE TABLE IF NOT EXISTS manual_deposits (
                receipt TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount>0)
            );

            CREATE TABLE IF NOT EXISTS restock_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                variant_id INTEGER NULL,
                notified INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- #7 Audit log: jejak tindakan admin/dashboard untuk penelusuran.
            CREATE TABLE IF NOT EXISTS admin_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_audit_created ON admin_audit_log(created_at);

            CREATE INDEX IF NOT EXISTS idx_stock_order ON stock_items(order_id);
            CREATE INDEX IF NOT EXISTS idx_stock_avail
            ON stock_items (product_id, variant_id, status);
            """
        )

        migrations = [
            ("manual_deposits", "created_at", "TEXT"),
            ("products", "description", "TEXT DEFAULT ''"),
            ("products", "is_popular", "INTEGER DEFAULT 0"),
            ("products", "sold_count", "INTEGER DEFAULT 0"),
            ("orders", "po_retry_at", "TEXT DEFAULT NULL"),
            ("orders", "unit_price", "INTEGER DEFAULT 0"),
            ("orders", "payment_method", "TEXT DEFAULT 'qris'"),
            # #4 Reservasi stok QRIS: unit ditahan sejak QR dibuat.
            ("orders", "expires_at", "TEXT DEFAULT NULL"),
        ]
        for tbl, col, typedef in migrations:
            if not _column_exists(conn, tbl, col):
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {typedef};")

        # Sekali saja saat upgrade: anggap unit 'reserved' lama sebagai 'sold'
        # (bot versi sebelumnya tidak pernah menulis status reserved).
        conn.execute("UPDATE stock_items SET status='sold' WHERE status='reserved';")

        # Snapshot eligibility once at upgrade. Later top-ups only credit the wallet.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_deposit_access'").fetchone() is None:
            conn.execute("CREATE TABLE legacy_deposit_access(user_id INTEGER PRIMARY KEY)")
            conn.execute("""
                INSERT INTO legacy_deposit_access(user_id)
                SELECT user_id FROM (
                    SELECT user_id, unit_price AS amount FROM orders
                    WHERE payment_method='deposit_qris' AND status='delivered' AND paid_at IS NOT NULL
                    UNION ALL SELECT user_id, amount FROM manual_deposits
                ) GROUP BY user_id HAVING SUM(amount)>=50000
            """)


DEFAULT_PRODUCTS = (
    ("VCC-AWS", "Vcc aws", 6000),
    ("VCC-LINODE", "Vcc linode", 3000),
    ("VCC-DO", "Vcc Digital ocean", 8000),
    ("VCC-GPT", "Vcc Chat Gpt", 15000),
    ("VCC-VPN", "Vcc Vpn", 2000),
    ("VCC-APK", "Vcc apk prem", 3000),
    ("VCC-SPOTIFY", "Vcc Spotify", 2000),
    ("VCC-CLOUD", "Vcc cloud lainnya", 3000),
)


def seed_default_products_if_empty():
    """Mengisi katalog awal jika database belum memiliki produk."""
    init_db()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM products LIMIT 1").fetchone():
            return 0
        conn.executemany(
            "INSERT INTO products (code, name, price, description) VALUES (?, ?, ?, ?)",
            [(code, name, price, f"{name} - Bank Jeeves, region US.")
             for code, name, price in DEFAULT_PRODUCTS],
        )
    return len(DEFAULT_PRODUCTS)


def upsert_user(user_id: int, username: str | None = None, full_name: str | None = None):
    with get_db() as conn:
        existing = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE users
                SET username = COALESCE(?, username),
                    full_name = COALESCE(?, full_name),
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?
                """,
                (username, full_name, user_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, balance)
                VALUES (?, ?, ?, 0)
                """,
                (user_id, username, full_name),
            )


def get_user_balance(user_id: int) -> int:
    upsert_user(user_id)
    with get_db() as conn:
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return int(row["balance"] if row else 0)


def add_user_balance(user_id: int, delta: int) -> tuple[int, int]:
    upsert_user(user_id)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        before_bal = int(row["balance"] if row else 0)
        after_bal = max(0, before_bal + int(delta))
        conn.execute(
            "UPDATE users SET balance = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (after_bal, user_id),
        )
        conn.commit()
        return before_bal, after_bal
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def deduct_user_balance(user_id: int, amount: int) -> tuple[bool, int, int]:
    upsert_user(user_id)
    amount = int(amount)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        before_bal = int(row["balance"] if row else 0)
        if before_bal < amount:
            conn.rollback()
            return False, before_bal, before_bal
        after_bal = before_bal - amount
        conn.execute(
            "UPDATE users SET balance = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (after_bal, user_id),
        )
        conn.commit()
        return True, before_bal, after_bal
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_stock_for_bot(product_id: int, order_id: str, qty: int = 1, variant_id: int | None = None,
                        from_reserved: bool = False) -> list[dict]:
    """Alokasikan unit stok untuk pesanan.

    from_reserved=True dipakai jalur QRIS: unit sudah ditahan ('reserved')
    atas nama order_id sejak QR dibuat, tinggal diubah menjadi 'sold'.
    Jika reservasi tidak lengkap (mis. bot sempat mati), sisa unit diambil
    dari stok 'available' secara atomik.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE;")
        rows = []
        if from_reserved:
            rows = conn.execute(
                """
                SELECT id, raw_data, parsed_json FROM stock_items
                WHERE order_id = ? AND product_id = ? AND status = 'reserved'
                ORDER BY id ASC LIMIT ?
                """,
                (order_id, product_id, qty),
            ).fetchall()
        if len(rows) < qty:
            need = qty - len(rows)
            have = [r["id"] for r in rows]
            if variant_id is None:
                extra = conn.execute(
                    """
                    SELECT id, raw_data, parsed_json FROM stock_items
                    WHERE product_id = ? AND variant_id IS NULL AND status = 'available'
                    ORDER BY id ASC LIMIT ?
                    """,
                    (product_id, need),
                ).fetchall()
            else:
                extra = conn.execute(
                    """
                    SELECT id, raw_data, parsed_json FROM stock_items
                    WHERE product_id = ? AND variant_id = ? AND status = 'available'
                    ORDER BY id ASC LIMIT ?
                    """,
                    (product_id, variant_id, need),
                ).fetchall()
            if len(extra) < need:
                conn.rollback()
                return []
            rows = list(rows) + list(extra)

        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"""
            UPDATE stock_items
            SET status = 'sold', order_id = ?, sold_at = CURRENT_TIMESTAMP
            WHERE id IN ({placeholders})
            """,
            [order_id, *ids],
        )
        conn.execute(
            "UPDATE products SET sold_count = COALESCE(sold_count, 0) + ? WHERE id = ?",
            (len(rows), product_id),
        )
        conn.commit()
        return [{"id": r["id"], "raw": r["raw_data"], "data": json.loads(r["parsed_json"])} for r in rows]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# =============================================================================
# #4 Reservasi stok untuk tagihan QRIS
# =============================================================================

def reserve_stock_for_order(product_id: int, order_id: str, qty: int = 1,
                            variant_id: int | None = None) -> bool:
    """Tahan `qty` unit 'available' menjadi 'reserved' milik order_id (atomik).

    Mengembalikan True jika seluruh unit berhasil ditahan, False jika stok
    tidak cukup (tidak ada sebagian yang tertahan).
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE;")
        if variant_id is None:
            rows = conn.execute(
                """
                SELECT id FROM stock_items
                WHERE product_id = ? AND variant_id IS NULL AND status = 'available'
                ORDER BY id ASC LIMIT ?
                """,
                (product_id, qty),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id FROM stock_items
                WHERE product_id = ? AND variant_id = ? AND status = 'available'
                ORDER BY id ASC LIMIT ?
                """,
                (product_id, variant_id, qty),
            ).fetchall()
        if len(rows) < qty:
            conn.rollback()
            return False
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE stock_items SET status='reserved', order_id=? WHERE id IN ({placeholders})",
            [order_id, *ids],
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def release_reserved_stock(order_id: str) -> int:
    """Kembalikan semua unit 'reserved' milik order_id ke 'available'."""
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE stock_items SET status='available', order_id=NULL WHERE order_id=? AND status='reserved'",
            (order_id,),
        )
        return cur.rowcount


def expire_stale_reservations(ttl_minutes: int = 15) -> list[str]:
    """Tugas rekonsiliasi (#4 + #5): tutup tagihan QRIS purchase yang lewat batas waktu.

    - Unit 'reserved' dikembalikan ke 'available'.
    - Order 'pending'/'creating' ditandai 'expired' dan daftar ID-nya
      dikembalikan supaya caller bisa membatalkan trx di gateway & memberi tahu pembeli.
    Batas waktu dibaca dari kolom orders.expires_at bila ada, jika tidak dari
    created_at + ttl_minutes.
    """
    expired_ids: list[str] = []
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE;")
        rows = conn.execute(
            """
            SELECT order_id FROM orders
            WHERE payment_method = 'qris' AND status IN ('pending', 'creating')
              AND COALESCE(expires_at, datetime(created_at, ?)) <= strftime('%Y-%m-%d %H:%M:%S','now')
            """,
            (f"+{int(ttl_minutes)} minutes",),
        ).fetchall()
        for row in rows:
            oid = row["order_id"]
            conn.execute(
                "UPDATE stock_items SET status='available', order_id=NULL WHERE order_id=? AND status='reserved'",
                (oid,),
            )
            changed = conn.execute(
                "UPDATE orders SET status='expired' WHERE order_id=? AND status IN ('pending','creating')",
                (oid,),
            ).rowcount
            if changed:
                expired_ids.append(oid)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return expired_ids


# =============================================================================
# #7 Audit log admin
# =============================================================================

def audit(actor: str, action: str, detail: str = "") -> None:
    """Catat tindakan admin/dashboard. Tidak boleh menggangu alur utama."""
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO admin_audit_log (actor, action, detail) VALUES (?, ?, ?)",
                (str(actor)[:64], str(action)[:120], str(detail)[:500]),
            )
    except Exception:
        pass


def recent_audit(limit: int = 20) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT actor, action, detail, datetime(created_at, '+7 hours') AS wib
            FROM admin_audit_log ORDER BY id DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def build_backup_zip_and_json() -> tuple[bytes, str, dict]:
    init_db()
    ts = datetime.now(WIB).strftime("%Y%m%d_%H%M%S")
    zip_filename = f"autostore_backup_{ts}.zip"

    snap_path = f"{DB_PATH}.backup_snap"
    src_conn = sqlite3.connect(DB_PATH, timeout=30)
    dst_conn = sqlite3.connect(snap_path)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    with get_db() as conn:
        users_rows = [dict(r) for r in conn.execute("SELECT * FROM users ORDER BY user_id ASC").fetchall()]
        products_rows = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()]
        variants_rows = [dict(r) for r in conn.execute("SELECT * FROM product_variants ORDER BY id ASC").fetchall()]
        stocks_rows = [dict(r) for r in conn.execute("SELECT * FROM stock_items ORDER BY id ASC").fetchall()]
        orders_rows = [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY id ASC").fetchall()]
        alerts_rows = [dict(r) for r in conn.execute("SELECT * FROM restock_alerts ORDER BY id ASC").fetchall()]

    dump_payload = {
        "exported_at_wib": datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB"),
        "counts": {
            "users": len(users_rows),
            "products": len(products_rows),
            "variants": len(variants_rows),
            "stock_items": len(stocks_rows),
            "orders": len(orders_rows),
            "restock_alerts": len(alerts_rows),
        },
        "users": users_rows,
        "products": products_rows,
        "product_variants": variants_rows,
        "stock_items": stocks_rows,
        "orders": orders_rows,
        "restock_alerts": alerts_rows,
    }

    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(snap_path, arcname=os.path.basename(DB_PATH))
        zf.writestr("database_dump.json", json.dumps(dump_payload, ensure_ascii=False, indent=2))
        if os.path.exists(".env"):
            zf.write(".env", arcname=".env.backup")

    if os.path.exists(snap_path):
        os.remove(snap_path)

    mem.seek(0)
    return mem.getvalue(), zip_filename, dump_payload["counts"]


def restore_backup_json(payload: dict) -> dict:
    init_db()
    restored = {"users": 0, "products": 0, "variants": 0, "stock_items": 0, "orders": 0}

    with get_db() as conn:
        for u in payload.get("users", []):
            conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, balance, is_popular_buyer, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    balance = excluded.balance,
                    is_popular_buyer = excluded.is_popular_buyer,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    u.get("user_id"),
                    u.get("username"),
                    u.get("full_name"),
                    int(u.get("balance", 0)),
                    int(u.get("is_popular_buyer", 0)),
                    u.get("created_at"),
                    u.get("updated_at"),
                ),
            )
            restored["users"] += 1

        for p in payload.get("products", []):
            conn.execute(
                """
                INSERT INTO products (id, code, name, description, price, has_variants, is_flash_sale, is_grosir, is_popular, sold_count, stock_format, delivery_label, is_active, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    price = excluded.price,
                    has_variants = excluded.has_variants,
                    is_flash_sale = excluded.is_flash_sale,
                    is_grosir = excluded.is_grosir,
                    is_popular = excluded.is_popular,
                    sold_count = excluded.sold_count,
                    stock_format = excluded.stock_format,
                    delivery_label = excluded.delivery_label,
                    is_active = excluded.is_active
                """,
                (
                    p.get("id"),
                    p.get("code"),
                    p.get("name"),
                    p.get("description", ""),
                    int(p.get("price", 0)),
                    int(p.get("has_variants", 0)),
                    int(p.get("is_flash_sale", 0)),
                    int(p.get("is_grosir", 0)),
                    int(p.get("is_popular", 0)),
                    int(p.get("sold_count", 0)),
                    p.get("stock_format", "auto"),
                    p.get("delivery_label", ""),
                    int(p.get("is_active", 1)),
                    p.get("created_at"),
                ),
            )
            restored["products"] += 1

        for v in payload.get("product_variants", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO product_variants (id, product_id, name, price)
                VALUES (?, ?, ?, ?)
                """,
                (v.get("id"), v.get("product_id"), v.get("name"), int(v.get("price", 0))),
            )
            restored["variants"] += 1

        for s in payload.get("stock_items", []):
            conn.execute(
                """
                INSERT OR REPLACE INTO stock_items (id, product_id, variant_id, raw_data, parsed_json, status, order_id, created_at, sold_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s.get("id"),
                    s.get("product_id"),
                    s.get("variant_id"),
                    s.get("raw_data"),
                    s.get("parsed_json"),
                    s.get("status", "available"),
                    s.get("order_id"),
                    s.get("created_at"),
                    s.get("sold_at"),
                ),
            )
            restored["stock_items"] += 1

        for o in payload.get("orders", []):
            conn.execute(
                """
                INSERT INTO orders (id, order_id, trx_id, user_id, username, full_name, product_id, variant_id, qty, unit_price, amount, payment_method, status, qr_string, qr_url, delivered_data, created_at, paid_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO NOTHING
                """,
                (
                    o.get("id"),
                    o.get("order_id"),
                    o.get("trx_id"),
                    o.get("user_id"),
                    o.get("username"),
                    o.get("full_name"),
                    o.get("product_id"),
                    o.get("variant_id"),
                    int(o.get("qty", 1)),
                    int(o.get("unit_price", 0)),
                    int(o.get("amount", 0)),
                    o.get("payment_method", "qris"),
                    o.get("status", "pending"),
                    o.get("qr_string"),
                    o.get("qr_url"),
                    o.get("delivered_data"),
                    o.get("created_at"),
                    o.get("paid_at"),
                ),
            )
            restored["orders"] += 1

    return restored
