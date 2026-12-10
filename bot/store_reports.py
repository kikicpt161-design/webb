from database import get_db


PAGE_SIZE = 6
STATUS = {
    "pending": "Menunggu pembayaran", "creating": "Menyiapkan tagihan",
    "paid": "Lunas", "delivered": "Terkirim", "expired": "Kedaluwarsa",
    "cancelled": "Dibatalkan", "failed": "Gagal", "no_stock": "Stok habis",
    "po_ready": "Lunas · menunggu pengiriman",
}


def rupiah(amount):
    return "Rp" + f"{amount:,}".replace(",", ".")


def product_name(row):
    return row["name"][:100] + (f" / {row['variant'][:80]}" if row["variant"] else "")


def orders_page(uid, page):
    with get_db() as conn:
        rows = conn.execute("""
            SELECT o.id, o.order_id, o.status, o.qty, o.amount, p.name, v.name AS variant,
                (SELECT COUNT(*) FROM stock_items s WHERE s.order_id=o.order_id) AS assigned
            FROM orders o JOIN products p ON p.id=o.product_id
            LEFT JOIN product_variants v ON v.id=o.variant_id
            WHERE o.user_id=? AND o.payment_method!='deposit_qris'
            ORDER BY o.id DESC LIMIT ? OFFSET ?
        """, (uid, PAGE_SIZE+1, page*PAGE_SIZE)).fetchall()
    blocks = []
    for r in rows[:PAGE_SIZE]:
        status = STATUS.get(r["status"], r["status"])
        if r["status"] == "po_wait":
            missing = max(0, r["qty"]-r["assigned"])
            status = (f"Lunas · {r['assigned']}/{r['qty']} unit disiapkan. "
                      f"Menunggu {missing} unit lagi sebelum dikirim.")
        elif r["status"] == "po_ready":
            status += f" · {r['qty']}/{r['qty']} unit siap"
        blocks.append(f"{product_name(r)} × {r['qty']} · {rupiah(r['amount'])}\n{status}\n{r['order_id']}")
    return "\n\n".join(["📦 Pesanan Saya", *(blocks or ["Belum ada pesanan di halaman ini."])]), len(rows)>PAGE_SIZE, rows[:PAGE_SIZE]


def restock_needs():
    with get_db() as conn:
        return conn.execute("""
            WITH waiting AS (
                SELECT o.product_id, o.variant_id, o.qty,
                    (SELECT COUNT(*) FROM stock_items s WHERE s.order_id=o.order_id) AS assigned
                FROM orders o WHERE o.status='po_wait'
            )
            SELECT w.product_id, w.variant_id, p.name, v.name AS variant, SUM(w.qty) AS ordered,
                SUM(w.assigned) AS assigned, SUM(MAX(0,w.qty-w.assigned)) AS missing
            FROM waiting w JOIN products p ON p.id=w.product_id LEFT JOIN product_variants v ON v.id=w.variant_id
            GROUP BY w.product_id,w.variant_id HAVING missing>0
            ORDER BY missing DESC, w.product_id,w.variant_id
        """).fetchall()


def restock_page(page):
    rows = restock_needs()
    blocks = [f"{product_name(r)} · kurang {r['missing']} unit\n"
              f"{r['ordered']} unit dipesan · {r['assigned']} sudah disiapkan"
              for r in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
    return "\n\n".join(["🔔 Kebutuhan Restok", *(blocks or ["Tidak ada kekurangan stok di halaman ini."])]), len(rows)>(page+1)*PAGE_SIZE


def payments_page(uid, page):
    with get_db() as conn:
        rows = conn.execute("""
            SELECT kind,ref,amount,status,datetime(stamp,'+7 hours') AS wib FROM (
                SELECT 'Biaya akses' AS kind,reference AS ref,amount,status,
                    COALESCE(paid_at,created_at) AS stamp FROM access_invoices WHERE user_id=:uid
                UNION ALL
                SELECT 'Isi saldo QRIS',order_id,unit_price,status,COALESCE(paid_at,created_at)
                    FROM orders WHERE user_id=:uid AND payment_method='deposit_qris'
                UNION ALL
                SELECT 'Isi saldo manual',receipt,amount,'paid',created_at
                    FROM manual_deposits WHERE user_id=:uid
            ) ORDER BY stamp DESC,kind,ref DESC LIMIT :lim OFFSET :off
        """, {"uid":uid,"lim":PAGE_SIZE+1,"off":page*PAGE_SIZE}).fetchall()
    blocks = []
    for r in rows[:PAGE_SIZE]:
        paid = r["status"] in {"paid","delivered"}
        status = "Lunas" if paid else STATUS.get(r["status"],r["status"])
        credit = r["amount"] if paid and r["kind"]!="Biaya akses" else 0
        date = f"{r['wib']} WIB" if r["wib"] else "Tanggal belum tercatat"
        blocks.append(f"{r['kind']} · {rupiah(r['amount'])} · {status}\n"
                      f"Saldo bertambah {rupiah(credit)}\n{date} · {r['ref']}")
    return "\n\n".join(["🧾 Riwayat Pembayaran", *(blocks or ["Belum ada pembayaran di halaman ini."])]), len(rows)>PAGE_SIZE
