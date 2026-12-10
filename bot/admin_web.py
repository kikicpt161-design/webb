"""Dashboard privat untuk database bot di komputer ini."""
import getpass
import sys
import hashlib
import json
import os
import re
import secrets
import time
from html import escape
from pathlib import Path

from aiohttp import web
from parser import parse_stock_flexible
from database import get_db, audit
from preorder import allocate_preorders
from store_reports import restock_needs, product_name, rupiah, STATUS

PORT = int(os.getenv("RAFKY_ADMIN_PORT", "8766"))
BASE = f"http://127.0.0.1:{PORT}"
STYLE = Path(__file__).with_name("admin_web.css")

# Status order yang masih "hidup" untuk perhitungan stok cadangan (reserved).
LIVE_PURCHASE_STATUSES = ("pending", "creating")


def credential():
    with get_db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS web_admin_password(slot INTEGER PRIMARY KEY, salt BLOB NOT NULL, digest BLOB NOT NULL)")
        return c.execute("SELECT salt,digest FROM web_admin_password WHERE slot=1").fetchone()


def password_digest(password,salt):
    return hashlib.pbkdf2_hmac("sha256",password.encode(),salt,600_000)


def set_password():
    if not sys.stdin.isatty():
        raise SystemExit("Buka pengaturan password di terminal lokal.")
    while True:
        value=getpass.getpass("Password admin baru (minimal 12 karakter): ")
        if not 12 <= len(value) <= 256:
            print("Gunakan 12 sampai 256 karakter.")
            continue
        if value != getpass.getpass("Ulangi password: "):
            print("Kedua password belum sama.")
            continue
        break
    salt=secrets.token_bytes(24)
    digest=password_digest(value,salt)
    credential()
    with get_db() as c:
        c.execute("INSERT OR REPLACE INTO web_admin_password VALUES(1,?,?)",(salt,digest))
    audit("web-admin", "set_password", "Password dashboard diganti")
    print("Password admin tersimpan. Buka dashboard untuk masuk.")


def h(value):
    return escape(str(value), quote=True)


def page(title, body, active="", csrf=""):
    nav = ""
    if active:
        links = "".join(f'<a class="{("current" if url==active else "")}" href="{url}">{label}</a>'
                        for url,label in [("/", "Ringkasan"),("/products","Produk &amp; Stok"),("/orders","Pesanan &amp; PO")])
        nav = f'<nav>{links}</nav><form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}"><button class="quiet">Keluar</button></form>'
    name = h(os.getenv("STORE_NAME","RAFKY STORE"))
    markup = f'''<!doctype html><html lang="id"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{h(title)} · {name}</title><link rel="stylesheet" href="/style.css"></head><body>
    <header><div class="brand"><i>R</i>{name}</div>{nav}</header><main><h1>{h(title)}</h1>{body}</main></body></html>'''
    return web.Response(text=markup,content_type="text/html")


def table(headers, rows, empty):
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        body = f'<tr><td colspan="{len(headers)}">{h(empty)}</td></tr>'
    return '<div class="table"><table><thead><tr>'+ "".join(f"<th>{h(t)}</th>" for t in headers) + "</tr></thead><tbody>"+body+"</tbody></table></div>"


def create_app():
    sessions = {}
    login_forms = {}
    failed_attempts = []

    @web.middleware
    async def guard(request, handler):
        if request.host.lower() not in {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}:
            raise web.HTTPForbidden()
        origin = "http://" + request.host.lower()
        if request.method == "POST" and request.headers.get("Origin",origin) not in {origin, "null"}:
            raise web.HTTPForbidden()
        if request.path not in {"/login","/style.css"}:
            token = request.cookies.get("rafky_admin","")
            session = sessions.get(token)
            cred = credential() if session else None
            if not session or session[0] <= time.time() or cred is None or session[2] != cred["salt"]:
                sessions.pop(token,None)
                if request.path == "/session-check":
                    return page("Cookie sesi belum diterima", '<section class="login"><p>Password sudah benar, tetapi browser belum mengirim cookie sesi. Buka dashboard di jendela Chrome atau Edge biasa pada komputer bot dan izinkan cookie untuk situs lokal ini.</p><a href="/login">Kembali ke login</a></section>')
                raise web.HTTPSeeOther("/login")
            request["csrf"] = session[1]
            if request.method == "POST" and (await request.post()).get("csrf") != session[1]:
                raise web.HTTPForbidden()
        return await handler(request)

    app = web.Application(middlewares=[guard],client_max_size=256*1024)
    async def headers(request,response):
        response.headers.update({"Cache-Control":"no-store","Referrer-Policy":"same-origin",
                                 "X-Content-Type-Options":"nosniff","Content-Security-Policy":"default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
    app.on_response_prepare.append(headers)
    routes = web.RouteTableDef()

    @routes.get("/style.css")
    async def css(request):
        return web.Response(text=STYLE.read_text(encoding="utf8"),content_type="text/css")

    @routes.route("*","/login")
    async def login(request):
        error = ""
        cred = credential()
        if request.method == "POST":
            form = await request.post()
            origin = request.headers.get("Origin")
            if request.headers.get("Sec-Fetch-Site") == "cross-site" or (origin == "null" and request.headers.get("Sec-Fetch-Site") != "same-origin"):
                raise web.HTTPForbidden(text="Buka dashboard langsung di browser komputer bot.")
            valid_form = login_forms.pop(str(form.get("form_id","")),0) > time.monotonic()
            password = str(form.get("password",""))
            now = time.monotonic()
            failed_attempts[:] = [stamp for stamp in failed_attempts if now-stamp < 60]
            if valid_form and len(failed_attempts) >= 5:
                raise web.HTTPTooManyRequests(text="Terlalu banyak percobaan. Tunggu satu menit sebelum mencoba lagi.")
            if (valid_form and cred and 0 < len(password) <= 256 and
                    secrets.compare_digest(password_digest(password,cred["salt"]),cred["digest"])):
                failed_attempts.clear()
                token = secrets.token_urlsafe(32)
                sessions.clear()
                sessions[token] = (time.time()+8*3600,secrets.token_urlsafe(24),cred["salt"])
                audit("web-admin", "login", "Login dashboard berhasil")
                response = web.HTTPSeeOther("/session-check")
                response.set_cookie("rafky_admin",token,httponly=True,samesite="Strict",max_age=28800,path="/")
                raise response
            if valid_form and cred:
                failed_attempts.append(now)
                audit("web-admin", "login_failed", f"Percobaan login gagal #{len(failed_attempts)}")
            reason = "Password belum cocok." if valid_form else "Formulir lama telah berakhir. Gunakan formulir baru di bawah."
            error = f'<p role="alert">{reason}</p>'
        challenge = secrets.token_urlsafe(24)
        now = time.monotonic()
        for key in tuple(login_forms):
            if login_forms[key] <= now:
                del login_forms[key]
        if len(login_forms) >= 1024:
            login_forms.pop(next(iter(login_forms)))
        login_forms[challenge] = now + 900
        if cred is None:
            return page("Atur password admin", '<section class="login"><p>Buka <b>Atur Password Admin.cmd</b> di folder bot pada komputer ini untuk membuat password. Setelah selesai, muat ulang halaman.</p></section>')
        response = page("Masuk ke panel admin", f'<section class="login">{error}<form method="post"><input type="hidden" name="form_id" value="{challenge}"><label>Password admin<input name="password" type="password" autocomplete="current-password" required></label><button>Masuk</button></form></section>')
        return response

    @routes.get("/session-check")
    async def session_check(request):
        raise web.HTTPSeeOther("/")

    @routes.post("/logout")
    async def logout(request):
        sessions.pop(request.cookies["rafky_admin"],None)
        audit("web-admin", "logout", "Sesi dashboard ditutup")
        response=web.HTTPSeeOther("/login")
        response.del_cookie("rafky_admin")
        raise response

    @routes.get("/")
    async def home(request):
        with get_db() as c:
            active=c.execute("SELECT COUNT(*) FROM products WHERE is_active=1").fetchone()[0]
            available=c.execute("SELECT COUNT(*) FROM stock_items s JOIN products p ON p.id=s.product_id WHERE p.is_active=1 AND s.status='available'").fetchone()[0]
            reserved=c.execute("SELECT COUNT(*) FROM stock_items WHERE status='reserved'").fetchone()[0]
            waiting=c.execute("SELECT COUNT(*) FROM orders WHERE status IN ('po_wait','po_ready')").fetchone()[0]
        metrics="".join(f"<article><span>{label}</span><strong>{n}</strong></article>" for label,n in
                        [("Produk aktif",active),("Unit tersedia",available),
                         ("Unit dipesan QRIS",f"{reserved} ditahan"),("PO dalam proses",waiting)])
        shortages=[(h(product_name(r)),r["ordered"],r["assigned"],f'<b>{r["missing"]} unit</b>') for r in restock_needs()]
        body=f'<div class="metrics">{metrics}</div><div class="bar"><h2>Kebutuhan restok</h2><a href="/products">Kelola stok</a></div>'+table(["Produk","Dipesan","Disiapkan","Kekurangan"],shortages,"Semua kebutuhan stok PO terpenuhi.")
        return page("Ringkasan toko",body,"/",request["csrf"])

    @routes.get("/products")
    async def products(request):
        with get_db() as c:
            items=c.execute("""SELECT p.id,p.code,p.name,v.id AS vid,v.name AS variant,COALESCE(v.price,p.price) price,
                (SELECT COUNT(*) FROM stock_items s WHERE s.product_id=p.id AND s.variant_id IS v.id AND s.status='available') stock
                FROM products p LEFT JOIN product_variants v ON v.product_id=p.id WHERE p.is_active=1 ORDER BY p.id,v.id""").fetchall()
        query = request.query.get("q", "").strip()
        hide_empty = request.query.get("available") == "1"
        counts = [("Total produk", len({r["id"] for r in items})),
                  ("Stok tersedia", sum(r["stock"] for r in items)),
                  ("Produk bervariasi", len({r["id"] for r in items if r["vid"]}))]
        cards = "".join(f"<article><span>{label}</span><strong>{count}</strong></article>" for label,count in counts)
        rows = [(h(r["code"]), h(product_name(r)), rupiah(r["price"]),
                 f'<span class="stock-count {"empty" if not r["stock"] else ""}">{r["stock"]} unit</span>',
                 f'<a href="/products/{r["id"]}/{r["vid"] or 0}">Edit</a>') for r in items
                if (not hide_empty or r["stock"]) and query.casefold() in (r["code"]+" "+product_name(r)).casefold()]
        filters = f'''<form class="catalog-tools"><label>Cari produk<input type="search" name="q" value="{h(query)}" placeholder="Nama atau kode produk"></label>
            <label class="check"><input type="checkbox" name="available" value="1" {"checked" if hide_empty else ""}> Sembunyikan stok kosong</label>
            <button>Tampilkan</button><a href="/voucher-demo">Voucher dummy</a></form>'''
        return page("Daftar produk", f'<div class="metrics">{cards}</div>' + filters +
                    table(["Kode", "Nama produk", "Harga", "Stok", "Aksi"],rows,"Tidak ada produk yang cocok."),"/products",request["csrf"])

    @routes.get("/voucher-demo")
    @routes.post("/voucher-demo")
    async def manage_demo(request):
        form = await request.post() if request.method == "POST" else None
        notice = "Jumlah stok tersimpan." if request.query.get("saved") == "1" else ""
        with get_db() as conn:
            if form is not None:
                conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_demo_units (
                id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'available'
            )""")
            totals = dict(conn.execute("SELECT status, COUNT(*) FROM dashboard_demo_units GROUP BY status"))
            available = totals.get("available", 0)
            if form is not None:
                quantity = str(form.get("quantity", ""))
                if not re.fullmatch(r"[0-9]{1,4}", quantity):
                    notice = "Masukkan angka 0 sampai 9999."
                elif form.get("previous") != str(available):
                    notice = "Jumlah berubah di tab lain. Periksa jumlah terbaru sebelum menyimpan."
                else:
                    difference = int(quantity) - available
                    if difference > 0:
                        conn.executemany("INSERT INTO dashboard_demo_units(status) VALUES ('available')",
                                         [()] * difference)
                    elif difference < 0:
                        conn.execute("""DELETE FROM dashboard_demo_units WHERE id IN (
                            SELECT id FROM dashboard_demo_units WHERE status='available' ORDER BY id DESC LIMIT ?
                        )""", (-difference,))
                    conn.commit()
                    raise web.HTTPSeeOther("/voucher-demo?saved=1")
        body = f'''<a href="/products">Kembali ke Produk &amp; Stok</a>
            <p>Inventaris uji coba ini tersimpan di dashboard dan terpisah dari pesanan Telegram.</p>
            <p role="status">{h(notice)}</p><section><form method="post">
            <input type="hidden" name="csrf" value="{request['csrf']}">
            <input type="hidden" name="previous" value="{available}">
            <label>Jumlah voucher dummy tersedia<input type="number" min="0" max="9999"
                step="1" required name="quantity" value="{available}"></label>
            <button>Simpan jumlah</button></form></section>'''
        return page("Kelola stok voucher dummy", body, "/products", request["csrf"])

    @routes.route("*","/products/{pid:\\d+}/{vid:\\d+}")
    async def manage(request):
        pid=int(request.match_info["pid"]); vid=int(request.match_info["vid"]) or None
        error=""
        with get_db() as c:
            if request.method=="POST":
                c.execute("BEGIN IMMEDIATE")
            item=c.execute("""SELECT p.name,p.stock_format,v.name AS variant,COALESCE(v.price,p.price) AS price
                FROM products p LEFT JOIN product_variants v ON v.product_id=p.id
                WHERE p.id=? AND p.is_active=1 AND v.id IS ?""",(pid,vid)).fetchone()
            if not item:
                raise web.HTTPNotFound()
            units = c.execute("""SELECT id FROM stock_items WHERE product_id=? AND variant_id IS ?
                AND status='available' AND order_id IS NULL ORDER BY id""",(pid,vid)).fetchall()
            reserved_now = c.execute("""SELECT COUNT(*) FROM stock_items s
                WHERE s.product_id=? AND s.variant_id IS ? AND s.status='reserved'
                AND EXISTS (SELECT 1 FROM orders o WHERE o.order_id=s.order_id
                            AND o.payment_method='qris' AND o.status IN ('pending','creating'))""",
                (pid,vid)).fetchone()[0]
            labels = {f"Unit #{r['id']}": r["id"] for r in units}
            preview = "\n".join(labels)
            version = hashlib.sha256(preview.encode()).hexdigest()
            if request.method=="POST":
                form=await request.post()
                if form.get("action")=="price":
                    price=str(form.get("price",""))
                    if not re.fullmatch(r"[1-9][0-9]{0,8}",price):
                        error="Masukkan harga rupiah bulat lebih dari nol."
                    else:
                        if vid:
                            c.execute("UPDATE product_variants SET price=? WHERE id=?",(int(price),vid))
                        else:
                            c.execute("UPDATE products SET price=? WHERE id=?",(int(price),pid))
                elif form.get("action")=="stock":
                    lines=str(form.get("stock","")).strip()
                    items,_=parse_stock_flexible(lines,item["stock_format"])
                    if not items or len(items)>500:
                        error="Periksa format stok. Masukkan 1–500 baris sesuai format produk."
                    elif re.search(r"(?<!\d)(?:\d[ -]?){13,19}(?=[|:;\s]|$)",lines):
                        error="Gunakan kode penukaran atau data demo tanpa nomor kartu pembayaran."
                    else:
                        inserted=0
                        for entry in items:
                            inserted+=c.execute("""INSERT INTO stock_items(product_id,variant_id,raw_data,parsed_json)
                                SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM stock_items WHERE product_id=? AND variant_id IS ? AND raw_data=?)""",
                                (pid,vid,entry["raw_data"],json.dumps(entry["parsed"]),pid,vid,entry["raw_data"])).rowcount
                        allocate_preorders(c,pid,vid)
                elif form.get("action") == "edit-stock":
                    keep = {line.strip() for line in str(form.get("units", "")).splitlines() if line.strip()}
                    if "units" not in form or form.get("version") != version:
                        error = "Daftar stok berubah. Periksa daftar terbaru sebelum menyimpan lagi."
                    elif keep.difference(labels):
                        error = "Untuk menghapus, hapus seluruh baris unit. Untuk menambah, gunakan kotak Tambah stok."
                    else:
                        removed = [labels[label] for label in labels if label not in keep]
                        c.executemany("DELETE FROM stock_items WHERE id=?", [(uid,) for uid in removed])
                elif form.get("action") == "delete":
                    stock_id = str(form.get("stock_id", ""))
                    if not re.fullmatch(r"[1-9][0-9]{0,17}", stock_id):
                        raise web.HTTPBadRequest()
                    deleted = c.execute("""DELETE FROM stock_items WHERE id=? AND product_id=?
                        AND variant_id IS ? AND status='available' AND order_id IS NULL""",
                        (int(stock_id), pid, vid)).rowcount
                    if not deleted:
                        error = "Unit ini sudah dihapus atau tidak tersedia untuk dihapus."
                else:
                    raise web.HTTPBadRequest()
                if not error:
                    result=f"stock={inserted}" if form["action"]=="stock" else "price=ok"
                    if form["action"] == "delete":
                        result = "deleted=1"
                    if form["action"] == "edit-stock":
                        result = f"removed={len(removed)}"
                    # #7 Audit: catat perubahan penting dashboard.
                    if form["action"] == "price":
                        audit("web-admin", "ubah_harga", f"produk #{pid} varian {vid or 0} -> Rp {price}")
                    elif form["action"] == "stock":
                        audit("web-admin", "tambah_stok", f"produk #{pid} varian {vid or 0} +{inserted} unit")
                    elif form["action"] == "edit-stock":
                        audit("web-admin", "hapus_stok_massal", f"produk #{pid} varian {vid or 0} -{len(removed)} unit")
                    elif form["action"] == "delete":
                        audit("web-admin", "hapus_unit", f"produk #{pid} unit #{stock_id}")
                    c.commit()
                    raise web.HTTPSeeOther(request.path+"?"+result)
        notice=error
        if not notice and request.query.get("removed","").isdigit():
            notice = f'{request.query["removed"][:8]} unit dihapus.'
        if not notice and request.query.get("deleted") == "1":
            notice = "Unit stok sudah dihapus."
        if not notice and request.query.get("stock","").isdigit():
            notice=f'{request.query["stock"][:4]} unit baru disimpan. Stok yang cocok sudah dialokasikan ke antrean PO.'
        elif not notice and request.query.get("price")=="ok":
            notice="Harga tersimpan."
        csrf=f'<input type="hidden" name="csrf" value="{request["csrf"]}">'
        editing = request.query.get("edit") == "1"
        mode_link = "?" if editing else "?edit=1"
        mode = "Tutup mode edit" if editing else "Aktifkan mode edit stok"
        editor = (f'<form method="post">{csrf}<input type="hidden" name="action" value="edit-stock">'
                  f'<input type="hidden" name="version" value="{version}"><label>Unit yang ingin disimpan'
                  f'<textarea name="units" rows="8">{preview}</textarea></label>'
                  '<p>Hapus baris unit yang ingin dikeluarkan, lalu simpan daftar.</p><button>Simpan daftar stok</button></form>') if editing else (
                  f'<label>Preview stok tersimpan<textarea rows="7" readonly>{preview}</textarea></label>')
        body = f'''<a href="/products">Daftar produk</a><p role="status">{h(notice)}</p>
            <div class="edit-layout"><section><div class="stock-heading"><h2>Stok tersedia · {len(units)} unit{f' · {reserved_now} ditahan pembeli QRIS' if reserved_now else ''}</h2>
            <a class="mode" href="{mode_link}">{mode}</a></div>{editor}</section>
            <section><form method="post">{csrf}<input type="hidden" name="action" value="stock">
            <label>Tambah stok<textarea name="stock" rows="4" placeholder="Satu kode penukaran atau unit demo per baris" required></textarea></label>
            <button>Simpan stok baru</button></form></section>
            <section><form method="post">{csrf}<input type="hidden" name="action" value="price">
            <label>Harga jual (Rp)<input name="price" type="number" min="1" max="999999999" value="{item['price']}" required></label>
            <button>Simpan harga</button></form></section></div>'''
        return page(product_name(item),body,"/products",request["csrf"])

    @routes.get("/orders")
    async def orders(request):
        po=request.query.get("filter")=="po"
        try:
            n=max(1,min(int(request.query.get("page","1")),1000000))
        except ValueError:
            raise web.HTTPBadRequest()
        with get_db() as c:
            rows=c.execute("""SELECT o.order_id,o.qty,o.amount,o.status,p.name,v.name AS variant,
                (SELECT COUNT(*) FROM stock_items s WHERE s.order_id=o.order_id) AS assigned
                FROM orders o JOIN products p ON p.id=o.product_id LEFT JOIN product_variants v ON v.id=o.variant_id
                WHERE o.payment_method!='deposit_qris' AND (?=0 OR o.status IN ('po_wait','po_ready'))
                ORDER BY o.id DESC LIMIT 26 OFFSET ?""",(po,(n-1)*25)).fetchall()
        shown=[(h(r["order_id"]),h(product_name(r)),r["qty"],rupiah(r["amount"]),h(
               f'Menunggu stok · {r["assigned"]}/{r["qty"]} siap' if r["status"]=="po_wait" else STATUS.get(r["status"],r["status"]))) for r in rows[:25]]
        body='<p class="filters"><a href="/orders">Semua pesanan</a><a href="/orders?filter=po">Antrean PO</a></p>'+table(["Pesanan","Produk","Unit","Total","Status"],shown,"Belum ada pesanan di halaman ini.")
        prefix="/orders?filter="+("po" if po else "all")+"&amp;page="
        body+='<p class="filters">'+(f'<a href="{prefix}{n-1}">Sebelumnya</a>' if n>1 else '')+(f'<a href="{prefix}{n+1}">Berikutnya</a>' if len(rows)>25 else '')+'</p>'
        return page("Pesanan & PO",body,"/orders",request["csrf"])

    app.add_routes(routes)
    return app


if __name__=="__main__":
    os.chdir(Path(__file__).resolve().parent)
    from database import init_db
    init_db()
    if sys.argv[1:] == ["--set-password"]:
        set_password()
        sys.exit(0)
    web.run_app(create_app(),host="127.0.0.1",port=PORT,access_log=None)
