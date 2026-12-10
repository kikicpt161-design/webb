"""Antrean pre-order dibayar dengan saldo toko."""
from datetime import datetime, timedelta, timezone
from database import WIB, get_db

DAILY_LIMIT = 100


def remaining_quota(conn, user_id, now):
    local = now.astimezone(WIB)
    noon = local.replace(hour=12, minute=0, second=0, microsecond=0)
    if local < noon:
        noon -= timedelta(days=1)
    start = noon.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    used = conn.execute(
        "SELECT COALESCE(SUM(qty),0) FROM orders WHERE user_id=? AND order_id LIKE 'PO-%' AND paid_at>=?",
        (user_id, start),
    ).fetchone()[0]
    return max(0, DAILY_LIMIT - used)



def buy_preorder(order_id, user_id, username, full_name, product_id, variant_id, price, qty=1):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM orders WHERE order_id=? AND user_id=?", (order_id, user_id)).fetchone():
            return "PO ini sudah tercatat. Cek Riwayat."
        product = conn.execute("SELECT price FROM products WHERE id=? AND is_active=1", (product_id,)).fetchone()
        variants = conn.execute("SELECT id, price FROM product_variants WHERE product_id=?", (product_id,)).fetchall()
        current = next((v for v in variants if v["id"] == variant_id), None) if variants or variant_id else product
        if not product or not current or current["price"] != price or price <= 0:
            return "Produk atau harga berubah. Buka katalog lagi."
        if conn.execute("SELECT 1 FROM stock_items WHERE product_id=? AND variant_id IS ? AND status='available'",
                        (product_id, variant_id)).fetchone():
            return "Produk sudah tersedia. Buka katalog untuk beli langsung."
        now = datetime.now(timezone.utc)
        remaining = remaining_quota(conn, user_id, now)
        if not 1 <= qty <= remaining:
            return f"Sisa kuota PO kamu {remaining} unit. Kuota kembali 100 pukul 12.00 WIB."
        total = price * qty
        debit = conn.execute("UPDATE users SET balance=balance-? WHERE user_id=? AND balance>=?", (total, user_id, total))
        if not debit.rowcount:
            return "Saldo kurang. Isi lewat menu Deposit, lalu buka produk lagi."
        conn.execute("""
            INSERT INTO orders(order_id,user_id,username,full_name,product_id,variant_id,qty,unit_price,
                               amount,payment_method,status,paid_at)
            VALUES(?,?,?,?,?,?,?,?,?,'balance','po_wait',?)
        """, (order_id,user_id,username,full_name,product_id,variant_id,qty,price,total,now.strftime('%Y-%m-%d %H:%M:%S')))
    return None


def allocate_preorders(conn, product_id, variant_id):
    """Called inside the stock import transaction before units become visible.

    Unit yang sedang 'reserved' milik tagihan QRIS aktif dilewati; begitu
    reservasi kedaluwarsa unit kembali 'available' dan menyusul di siklus
    restok berikutnya (po_wait tetap menunggu sampai kuota lengkap).
    """
    orders = conn.execute("""
        SELECT order_id, qty FROM orders WHERE product_id=? AND variant_id IS ?
        AND status='po_wait' ORDER BY id
    """, (product_id, variant_id)).fetchall()
    for order in orders:
        oid = order["order_id"]
        assigned = conn.execute("SELECT COUNT(*) FROM stock_items WHERE order_id=?", (oid,)).fetchone()[0]
        needed = order["qty"] - assigned
        stock = conn.execute("""
            SELECT id FROM stock_items WHERE product_id=? AND variant_id IS ?
            AND status='available' ORDER BY id LIMIT ?
        """, (product_id, variant_id, needed)).fetchall()
        conn.executemany("UPDATE stock_items SET status='sold', order_id=?, sold_at=CURRENT_TIMESTAMP WHERE id=?",
                         [(oid, item["id"]) for item in stock])
        if stock:
            conn.execute("UPDATE products SET sold_count=COALESCE(sold_count,0)+? WHERE id=?", (len(stock), product_id))
        if len(stock) < needed:
            break
        items = conn.execute("SELECT raw_data FROM stock_items WHERE order_id=? ORDER BY id", (oid,))
        payload = "\n".join(item["raw_data"] for item in items)
        conn.execute("UPDATE orders SET status='po_ready', delivered_data=? WHERE order_id=?", (payload, oid))



def next_delivery():
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("""
            SELECT o.*, p.name AS product_name, v.name AS variant_name FROM orders o
            JOIN products p ON p.id=o.product_id LEFT JOIN product_variants v ON v.id=o.variant_id
            WHERE o.status='po_ready' AND (o.po_retry_at IS NULL OR o.po_retry_at<=CURRENT_TIMESTAMP)
            ORDER BY o.id LIMIT 1
        """).fetchone()
        if order:
            conn.execute("UPDATE orders SET po_retry_at=datetime('now','+5 minutes') WHERE id=?", (order["id"],))
        return order


def preorder_activity_since(since_utc_str):
    """Ringkasan aktivitas PO sejak waktu UTC (dipakai audit & laporan)."""
    with get_db() as conn:
        created = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(qty),0) q, COALESCE(SUM(amount),0) a "
            "FROM orders WHERE order_id LIKE 'PO-%' AND created_at>=?",
            (since_utc_str,),
        ).fetchone()
        delivered = conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE order_id LIKE 'PO-%' "
            "AND status='delivered' AND paid_at>=?",
            (since_utc_str,),
        ).fetchone()
    return {
        "created": int(created["c"] or 0),
        "units": int(created["q"] or 0),
        "amount": int(created["a"] or 0),
        "delivered": int(delivered["c"] or 0),
    }
