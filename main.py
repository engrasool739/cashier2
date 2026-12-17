import os
import secrets
import sqlite3
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash


app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("POS_SECRET_KEY") or secrets.token_hex(32)
app.config["LOGIN_NAME"] = os.environ.get("POS_LOGIN_NAME", "أحمد")
app.config["LOGIN_PIN"] = os.environ.get("POS_LOGIN_PIN", "12")
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("POS_SECURE_COOKIES") == "1"
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["DATABASE"] = os.environ.get(
    "POS_DATABASE", str(Path(app.instance_path) / "pos.sqlite3")
)

PAGE_DEFINITIONS = (
    ("pos", "شاشة البيع السريع"),
    ("checkout", "الفاتورة الحالية"),
    ("summary", "ملخص اليوم"),
    ("inventory", "المنتجات والمخزون"),
    ("activity", "آخر الفواتير"),
    ("users", "إدارة المستخدمين"),
)

@app.context_processor
def inject_static_asset_version():
    def static_asset_version(filename):
        return Path(app.static_folder, filename).stat().st_mtime_ns

    def format_sale_datetime(value):
        if not value:
            return ""
        value = str(value).strip()
        date_part, separator, time_part = value.partition(" ")
        if not separator:
            date_part, separator, time_part = value.partition("T")
        if time_part:
            time_part = time_part[:5]
        return f"{date_part}  -  {time_part}" if time_part else date_part

    return {
        "static_asset_version": static_asset_version,
        "format_sale_datetime": format_sale_datetime,
    }


def get_db():
    if "db" not in g:
        database_path = Path(app.config["DATABASE"])
        database_path.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(database_path)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def normalize_sale_payment(sale):
    normalized = dict(sale)
    method = str(normalized.get("payment_method", "")).strip().lower()
    debt_iqd = int(normalized.get("debt_iqd") or 0)
    total_iqd = int(normalized.get("total_iqd") or 0)
    if method != "debt" or debt_iqd <= 0:
        normalized["payment_method"] = "cash"
        normalized["customer_name"] = ""
        normalized["customer_phone"] = ""
        normalized["paid_iqd"] = total_iqd
        normalized["debt_iqd"] = 0
    return normalized


def repair_sale_payment_data(db):
    db.execute(
        """
        UPDATE sales
        SET payment_method = 'cash',
            customer_name = '',
            customer_phone = '',
            paid_iqd = total_iqd,
            debt_iqd = 0
        WHERE lower(trim(COALESCE(payment_method, ''))) != 'debt'
           OR COALESCE(debt_iqd, 0) <= 0
        """
    )
    db.execute(
        """
        UPDATE sales
        SET paid_iqd = total_iqd - debt_iqd
        WHERE lower(trim(COALESCE(payment_method, ''))) = 'debt'
          AND COALESCE(debt_iqd, 0) > 0
        """
    )
    db.commit()


def initialize_database():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            pin_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS user_permissions (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            page_key TEXT NOT NULL,
            PRIMARY KEY (user_id, page_key)
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'عام',
            barcode TEXT NOT NULL DEFAULT '',
            price_iqd INTEGER NOT NULL CHECK (price_iqd >= 0),
            stock INTEGER NOT NULL CHECK (stock >= 0),
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            total_iqd INTEGER NOT NULL CHECK (total_iqd >= 0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            payment_method TEXT NOT NULL DEFAULT 'cash',
            customer_name TEXT NOT NULL DEFAULT '',
            customer_phone TEXT NOT NULL DEFAULT '',
            paid_iqd INTEGER NOT NULL DEFAULT 0 CHECK (paid_iqd >= 0),
            debt_iqd INTEGER NOT NULL DEFAULT 0 CHECK (debt_iqd >= 0)
        );
        CREATE TABLE IF NOT EXISTS sale_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL REFERENCES sales(id),
            product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
            product_name TEXT NOT NULL,
            barcode TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            unit_price_iqd INTEGER NOT NULL CHECK (unit_price_iqd >= 0),
            line_total_iqd INTEGER NOT NULL CHECK (line_total_iqd >= 0)
        );
        """
    )

    product_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(products)").fetchall()
    }
    if "price_cents" in product_columns and "price_iqd" not in product_columns:
        db.execute("ALTER TABLE products RENAME COLUMN price_cents TO price_iqd")
        db.execute(
            "UPDATE products SET price_iqd = CAST((price_iqd + 50) / 100 AS INTEGER)"
        )
    if "barcode" not in product_columns:
        db.execute("ALTER TABLE products ADD COLUMN barcode TEXT NOT NULL DEFAULT ''")
    db.execute(
        "UPDATE products SET barcode = '200' || printf('%010d', id) "
        "WHERE trim(barcode) = ''"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS products_barcode_unique ON products(barcode)"
    )

    sale_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(sales)").fetchall()
    }
    if "total_cents" in sale_columns and "total_iqd" not in sale_columns:
        db.execute("ALTER TABLE sales RENAME COLUMN total_cents TO total_iqd")
        db.execute(
            "UPDATE sales SET total_iqd = CAST((total_iqd + 50) / 100 AS INTEGER)"
        )
    for column, definition in (
        ("payment_method", "TEXT NOT NULL DEFAULT 'cash'"),
        ("customer_name", "TEXT NOT NULL DEFAULT ''"),
        ("customer_phone", "TEXT NOT NULL DEFAULT ''"),
        ("paid_iqd", "INTEGER NOT NULL DEFAULT 0"),
        ("debt_iqd", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in sale_columns:
            db.execute(f"ALTER TABLE sales ADD COLUMN {column} {definition}")
    db.execute(
        "UPDATE sales SET paid_iqd = total_iqd "
        "WHERE payment_method = 'cash' AND paid_iqd = 0"
    )
    db.execute(
        """
        UPDATE sales
        SET payment_method = 'cash',
            customer_name = '',
            customer_phone = '',
            paid_iqd = total_iqd,
            debt_iqd = 0
        WHERE payment_method != 'debt'
           OR debt_iqd <= 0
        """
    )
    db.execute(
        """
        UPDATE sales
        SET paid_iqd = total_iqd - debt_iqd
        WHERE payment_method = 'debt' AND debt_iqd > 0
        """
    )

    item_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(sale_items)").fetchall()
    }
    if "unit_price_cents" in item_columns and "unit_price_iqd" not in item_columns:
        db.execute(
            "ALTER TABLE sale_items RENAME COLUMN unit_price_cents TO unit_price_iqd"
        )
        db.execute(
            "UPDATE sale_items SET unit_price_iqd = "
            "CAST((unit_price_iqd + 50) / 100 AS INTEGER)"
        )
    if "line_total_cents" in item_columns and "line_total_iqd" not in item_columns:
        db.execute(
            "ALTER TABLE sale_items RENAME COLUMN line_total_cents TO line_total_iqd"
        )
        db.execute(
            "UPDATE sale_items SET line_total_iqd = "
            "CAST((line_total_iqd + 50) / 100 AS INTEGER)"
        )
    if "barcode" not in item_columns:
        db.execute(
            "ALTER TABLE sale_items ADD COLUMN barcode TEXT NOT NULL DEFAULT ''"
        )
        db.execute(
            """
            UPDATE sale_items SET barcode = COALESCE(
                (SELECT products.barcode FROM products
                 WHERE products.id = sale_items.product_id), ''
            )
            """
        )

    admin = db.execute(
        "SELECT id FROM users WHERE is_admin = 1 AND active = 1 "
        "ORDER BY id LIMIT 1"
    ).fetchone()
    if admin is None:
        admin_name = app.config["LOGIN_NAME"]
        admin_pin = app.config["LOGIN_PIN"]
        admin = db.execute(
            "SELECT id FROM users WHERE name = ? AND is_admin = 1",
            (admin_name,),
        ).fetchone()
        if admin is None:
            cursor = db.execute(
                "INSERT INTO users (name, pin_hash, is_admin, active) VALUES (?, ?, 1, 1)",
                (admin_name, generate_password_hash(admin_pin)),
            )
            admin_id = cursor.lastrowid
        else:
            admin_id = admin["id"]
            db.execute("UPDATE users SET active = 1 WHERE id = ?", (admin_id,))
    else:
        admin_id = admin["id"]

    for page_key, _page_label in PAGE_DEFINITIONS:
        db.execute(
            "INSERT OR IGNORE INTO user_permissions (user_id, page_key) "
            "VALUES (?, ?)",
            (admin_id, page_key),
        )
    db.commit()


def money_to_iqd(value):
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("أدخل سعراً صحيحاً.")
    if not amount.is_finite() or amount < 0:
        raise ValueError("يجب أن يكون السعر صفراً أو أكبر.")
    if amount != amount.to_integral_value(rounding=ROUND_HALF_UP):
        raise ValueError("أدخل السعر بالدينار العراقي الصحيح دون كسور.")
    return int(amount)


def product_form_values(form):
    name = form.get("name", "").strip()
    category = form.get("category", "").strip() or "عام"
    barcode = form.get("barcode", "").strip()
    if not name:
        raise ValueError("اسم الصنف مطلوب.")
    if not barcode:
        raise ValueError("باركود الصنف مطلوب.")
    if len(barcode) > 64:
        raise ValueError("يجب ألا يتجاوز الباركود 64 خانة.")
    try:
        stock = int(form.get("stock", ""))
    except (TypeError, ValueError):
        raise ValueError("أدخل كمية صحيحة.")
    if stock < 0:
        raise ValueError("لا يمكن أن تكون الكمية سالبة.")
    return name, category, barcode, money_to_iqd(form.get("price", "")), stock


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


with app.app_context():
    initialize_database()


def normalize_name(value):
    return value.strip().replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")


def normalize_pin(value):
    digit_translation = str.maketrans(
        "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"
    )
    return value.strip().translate(digit_translation)


def current_user_permissions():
    user_id = session.get("user_id")
    if user_id:
        rows = get_db().execute(
            "SELECT page_key FROM user_permissions WHERE user_id = ?", (user_id,)
        ).fetchall()
        return {row["page_key"] for row in rows}
    if session.get("authenticated") and session.get("user_name"):
        return {page_key for page_key, _label in PAGE_DEFINITIONS}
    return set()


def require_page_permission(page_key):
    if not session.get("is_admin") and page_key not in current_user_permissions():
        flash("ليس لديك صلاحية الوصول إلى هذه الواجهة.", "error")
        return redirect(url_for("index"))
    return None


@app.before_request
def require_login():
    if request.endpoint not in {"login", "static"} and not session.get("authenticated"):
        return redirect(url_for("login"))

    if not session.get("authenticated"):
        return None

    endpoint_permissions = {
        "index": None,
        "pos_page": "pos",
        "checkout_page": "checkout",
        "inventory_page": "inventory",
        "summary_page": "summary",
        "sales_page": "activity",
        "create_sale": "pos",
        "search_sales": "activity",
        "print_sale": "activity",
        "add_product": "inventory",
        "update_product": "inventory",
        "delete_product": "inventory",
        "manage_users": "users",
        "add_user": "users",
        "update_user": "users",
        "delete_user": "users",
    }
    page_key = endpoint_permissions.get(request.endpoint)
    if page_key:
        return require_page_permission(page_key)
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("authenticated"):
        return redirect(url_for("index"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        pin = request.form.get("pin", "").strip()
        db = get_db()
        matched_user = None
        normalized_name = normalize_name(name)
        for user in db.execute(
            "SELECT id, name, pin_hash, is_admin FROM users WHERE active = 1"
        ).fetchall():
            if normalize_name(user["name"]) == normalized_name:
                matched_user = user
                break

        valid_login = (
            matched_user is not None
            and check_password_hash(matched_user["pin_hash"], normalize_pin(pin))
        )
        if valid_login:
            session.clear()
            session["authenticated"] = True
            session["user_id"] = matched_user["id"]
            session["user_name"] = matched_user["name"]
            session["is_admin"] = bool(matched_user["is_admin"])
            return redirect(url_for("index"))
        flash("الاسم أو الرمز غير صحيح. حاول مرة أخرى.", "error")
    return render_template("login.html", login_name=app.config["LOGIN_NAME"])


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/users", methods=["GET", "POST"])
def manage_users():
    db = get_db()
    users = db.execute(
        "SELECT id, name, is_admin, active, created_at FROM users "
        "WHERE active = 1 ORDER BY is_admin DESC, name COLLATE NOCASE"
    ).fetchall()
    user_permissions = {}
    for user in users:
        rows = db.execute(
            "SELECT page_key FROM user_permissions WHERE user_id = ?", (user["id"],)
        ).fetchall()
        user_permissions[user["id"]] = {row["page_key"] for row in rows}
    return render_template(
        "users.html",
        users=users,
        pages=PAGE_DEFINITIONS,
        user_permissions=user_permissions,
        today=datetime.now().strftime("%Y/%m/%d"),
        user_name=session["user_name"],
        is_admin=True,
    )


@app.post("/users/add")
def add_user():
    name = request.form.get("name", "").strip()
    pin = normalize_pin(request.form.get("pin", ""))
    selected_pages = set(request.form.getlist("pages"))
    if not name or len(name) > 60:
        flash("أدخل اسم مستخدم صحيحاً (حتى 60 حرفاً).", "error")
        return redirect(url_for("manage_users"))
    if not pin or len(pin) < 2:
        flash("يجب أن يكون رمز الدخول رقماً من خانتين على الأقل.", "error")
        return redirect(url_for("manage_users"))
    db = get_db()
    for existing in db.execute(
        "SELECT name FROM users WHERE active = 1"
    ).fetchall():
        if normalize_name(existing["name"]) == normalize_name(name):
            flash("يوجد مستخدم بهذا الاسم بالفعل.", "error")
            return redirect(url_for("manage_users"))
    cursor = db.execute(
        "INSERT INTO users (name, pin_hash, is_admin, active) VALUES (?, ?, 0, 1)",
        (name, generate_password_hash(pin)),
    )
    user_id = cursor.lastrowid
    valid_keys = {key for key, _label in PAGE_DEFINITIONS}
    db.executemany(
        "INSERT INTO user_permissions (user_id, page_key) VALUES (?, ?)",
        [(user_id, key) for key in selected_pages if key in valid_keys],
    )
    db.commit()
    flash("تمت إضافة المستخدم وتحديد صلاحياته.", "success")
    return redirect(url_for("manage_users"))


@app.post("/users/<int:user_id>")
def update_user(user_id):
    db = get_db()
    user = db.execute(
        "SELECT id, name, is_admin FROM users WHERE id = ? AND active = 1",
        (user_id,),
    ).fetchone()
    if user is None:
        flash("المستخدم غير موجود.", "error")
        return redirect(url_for("manage_users"))

    name = request.form.get("name", "").strip()
    pin = normalize_pin(request.form.get("pin", ""))
    if not name or len(name) > 60:
        flash("أدخل اسم مستخدم صحيحاً (حتى 60 حرفاً).", "error")
        return redirect(url_for("manage_users"))
    if pin and len(pin) < 2:
        flash("يجب أن يكون رمز الدخول رقماً من خانتين على الأقل.", "error")
        return redirect(url_for("manage_users"))
    for existing in db.execute(
        "SELECT id, name FROM users WHERE active = 1"
    ).fetchall():
        if existing["id"] != user_id and normalize_name(existing["name"]) == normalize_name(name):
            flash("يوجد مستخدم بهذا الاسم بالفعل.", "error")
            return redirect(url_for("manage_users"))

    if pin:
        db.execute(
            "UPDATE users SET name = ?, pin_hash = ? WHERE id = ?",
            (name, generate_password_hash(pin), user_id),
        )
    else:
        db.execute("UPDATE users SET name = ? WHERE id = ?", (name, user_id))

    if not user["is_admin"]:
        selected_pages = set(request.form.getlist("pages"))
        valid_keys = {key for key, _label in PAGE_DEFINITIONS}
        db.execute("DELETE FROM user_permissions WHERE user_id = ?", (user_id,))
        db.executemany(
            "INSERT INTO user_permissions (user_id, page_key) VALUES (?, ?)",
            [(user_id, key) for key in selected_pages if key in valid_keys],
        )
    db.commit()
    flash("تم حفظ بيانات المستخدم وصلاحياته.", "success")
    return redirect(url_for("manage_users"))


@app.post("/users/<int:user_id>/delete")
def delete_user(user_id):
    db = get_db()
    user = db.execute(
        "SELECT id, is_admin FROM users WHERE id = ? AND active = 1",
        (user_id,),
    ).fetchone()
    if user is None:
        flash("المستخدم غير موجود.", "error")
    elif user["is_admin"]:
        flash("لا يمكن حذف حساب المدير الرئيسي.", "error")
    else:
        db.execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))
        db.execute("DELETE FROM user_permissions WHERE user_id = ?", (user_id,))
        db.commit()
        flash("تم حذف المستخدم.", "success")
    return redirect(url_for("manage_users"))


@app.get("/")
def index():
    permissions = current_user_permissions()
    is_admin = bool(session.get("is_admin"))
    if is_admin or "pos" in permissions:
        return pos_page()
    if "checkout" in permissions:
        return checkout_page()
    if "inventory" in permissions:
        return inventory_page()
    if "summary" in permissions:
        return summary_page()
    if "activity" in permissions:
        return sales_page()
    if is_admin:
        return redirect(url_for("manage_users"))
    return redirect(url_for("logout"))


def page_context():
    return {
        "today": datetime.now().strftime("%Y/%m/%d"),
        "user_name": session["user_name"],
        "permissions": current_user_permissions(),
        "is_admin": bool(session.get("is_admin")),
    }


@app.get("/pos")
def pos_page():
    db = get_db()
    products = db.execute(
        "SELECT * FROM products WHERE active = 1 ORDER BY name COLLATE NOCASE"
    ).fetchall()
    context = page_context()
    context.update(products=products)
    return render_template("pos.html", **context)


@app.get("/checkout")
def checkout_page():
    context = page_context()
    return render_template("checkout.html", **context)


@app.get("/inventory")
def inventory_page():
    db = get_db()
    products = db.execute(
        "SELECT * FROM products WHERE active = 1 ORDER BY name COLLATE NOCASE"
    ).fetchall()
    context = page_context()
    context.update(products=products)
    return render_template("inventory.html", **context)


@app.get("/summary")
def summary_page():
    db = get_db()
    today = date.today().isoformat()
    summary = db.execute(
        """
        SELECT COUNT(*) AS count, COALESCE(SUM(total_iqd), 0) AS revenue
        FROM sales WHERE date(created_at) = ?
        """,
        (today,),
    ).fetchone()
    low_stock = db.execute(
        "SELECT COUNT(*) FROM products WHERE active = 1 AND stock <= 5"
    ).fetchone()[0]
    product_count = db.execute(
        "SELECT COUNT(*) FROM products WHERE active = 1"
    ).fetchone()[0]
    context = page_context()
    context.update(
        summary=summary,
        low_stock=low_stock,
        product_count=product_count,
    )
    return render_template("summary.html", **context)


@app.get("/sales")
def sales_page():
    db = get_db()
    repair_sale_payment_data(db)
    recent_sales = db.execute(
        """
        SELECT id, total_iqd, created_at, payment_method,
               customer_name, customer_phone, paid_iqd, debt_iqd
        FROM sales ORDER BY id DESC LIMIT 100
        """
    ).fetchall()
    recent_sales = [normalize_sale_payment(sale) for sale in recent_sales]
    context = page_context()
    context.update(recent_sales=recent_sales)
    return render_template("sales.html", **context)


@app.post("/products")
def add_product():
    try:
        name, category, barcode, price_iqd, stock = product_form_values(request.form)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("inventory_page"))
    db = get_db()
    try:
        db.execute(
            """
            INSERT INTO products (name, category, barcode, price_iqd, stock)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, category, barcode, price_iqd, stock),
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        flash("هذا الباركود مستخدم لصنف آخر. أدخل باركوداً مختلفاً.", "error")
        return redirect(url_for("inventory_page"))
    flash("تمت إضافة الصنف بنجاح.", "success")
    return redirect(url_for("inventory_page"))


@app.post("/products/<int:product_id>")
def update_product(product_id):
    try:
        name, category, barcode, price_iqd, stock = product_form_values(request.form)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("inventory_page"))
    db = get_db()
    try:
        result = db.execute(
            """
            UPDATE products
            SET name = ?, category = ?, barcode = ?, price_iqd = ?, stock = ?
            WHERE id = ? AND active = 1
            """,
            (name, category, barcode, price_iqd, stock, product_id),
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        flash("هذا الباركود مستخدم لصنف آخر. أدخل باركوداً مختلفاً.", "error")
        return redirect(url_for("inventory_page"))
    if result.rowcount == 0:
        flash("الصنف غير موجود أو تم حذفه.", "error")
    else:
        flash("تم تحديث بيانات الصنف.", "success")
    return redirect(url_for("inventory_page"))


@app.post("/products/<int:product_id>/delete")
def delete_product(product_id):
    db = get_db()
    result = db.execute(
        "UPDATE products SET active = 0 WHERE id = ? AND active = 1", (product_id,)
    )
    db.commit()
    if result.rowcount == 0:
        flash("الصنف غير موجود أو تم حذفه مسبقاً.", "error")
    else:
        flash("تم حذف الصنف من قائمة البيع.", "success")
    return redirect(url_for("inventory_page"))


@app.get("/sales/search")
def search_sales():
    repair_sale_payment_data(get_db())
    query = request.args.get("q", "").strip()
    sale_date = request.args.get("date", "").strip()
    conditions = []
    parameters = []

    if query:
        conditions.append(
            "(CAST(sales.id AS TEXT) LIKE ? OR EXISTS ("
            "SELECT 1 FROM sale_items "
            "WHERE sale_items.sale_id = sales.id "
            "AND (sale_items.product_name LIKE ? OR sale_items.barcode LIKE ?)"
            ") OR sales.customer_name LIKE ? OR sales.customer_phone LIKE ?)"
        )
        like_query = f"%{query}%"
        parameters.extend((like_query, like_query, like_query, like_query, like_query))
    if sale_date:
        conditions.append("substr(sales.created_at, 1, 10) = ?")
        parameters.append(sale_date)

    sql = """
        SELECT id, total_iqd, created_at, payment_method,
               customer_name, customer_phone, paid_iqd, debt_iqd
        FROM sales
    """
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY id DESC LIMIT 100"

    rows = get_db().execute(sql, parameters).fetchall()
    return jsonify(
        sales=[
            normalize_sale_payment(row)
            for row in rows
        ]
    )


@app.get("/sales/<int:sale_id>/print")
def print_sale(sale_id):
    db = get_db()
    repair_sale_payment_data(db)
    sale = db.execute(
        """
        SELECT id, total_iqd, created_at, payment_method,
               customer_name, customer_phone, paid_iqd, debt_iqd
        FROM sales WHERE id = ?
        """,
        (sale_id,),
    ).fetchone()
    if sale is None:
        return "الفاتورة غير موجودة.", 404
    sale = normalize_sale_payment(sale)
    items = db.execute(
        """
        SELECT product_name, barcode, quantity,
               unit_price_iqd, line_total_iqd
        FROM sale_items
        WHERE sale_id = ?
        ORDER BY id
        """,
        (sale_id,),
    ).fetchall()
    return render_template(
        "sale_print.html",
        sale=sale,
        items=items,
        user_name=session["user_name"],
    )


@app.post("/sales")
def create_sale():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return jsonify(error="بيانات الفاتورة غير صحيحة."), 400
    if not payload["items"]:
        return jsonify(error="أضف صنفاً واحداً على الأقل إلى الفاتورة."), 400

    payment_method = payload.get("payment_method", "cash")
    if payment_method not in ("cash", "debt"):
        return jsonify(error="اختر طريقة الدفع الصحيحة."), 400
    customer_name = str(payload.get("customer_name", "")).strip()
    customer_phone = str(payload.get("customer_phone", "")).strip()
    try:
        raw_paid = payload.get("paid_iqd", 0)
        if type(raw_paid) not in (int, str):
            raise ValueError
        paid_iqd = int(raw_paid)
        if paid_iqd < 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(error="المبلغ المدفوع غير صحيح."), 400

    quantities = {}
    try:
        for item in payload["items"]:
            raw_id = item["id"]
            raw_quantity = item["quantity"]
            if type(raw_id) not in (int, str) or type(raw_quantity) not in (int, str):
                raise ValueError
            product_id = int(raw_id)
            quantity = int(raw_quantity)
            if product_id <= 0 or quantity <= 0:
                raise ValueError
            quantities[product_id] = quantities.get(product_id, 0) + quantity
    except (KeyError, TypeError, ValueError):
        return jsonify(error="تحقق من الأصناف والكميات في الفاتورة."), 400

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        lines = []
        total_iqd = 0
        for product_id, quantity in quantities.items():
            product = db.execute(
                "SELECT id, name, barcode, price_iqd, stock FROM products "
                "WHERE id = ? AND active = 1",
                (product_id,),
            ).fetchone()
            if product is None:
                raise ValueError("أحد الأصناف لم يعد متاحاً للبيع.")
            if product["stock"] < quantity:
                raise ValueError(f"الكمية المتاحة من «{product['name']}» غير كافية.")
            line_total = product["price_iqd"] * quantity
            total_iqd += line_total
            lines.append((product, quantity, line_total))

        if payment_method == "cash":
            paid_iqd = total_iqd
            debt_iqd = 0
            customer_name = ""
            customer_phone = ""
        else:
            if paid_iqd > total_iqd:
                raise ValueError("المبلغ المدفوع أكبر من إجمالي الفاتورة.")
            debt_iqd = total_iqd - paid_iqd
            if debt_iqd == 0:
                payment_method = "cash"
                customer_name = ""
                customer_phone = ""
            elif not customer_name:
                raise ValueError("اسم العميل مطلوب للبيع بالدين.")

        sale_cursor = db.execute(
            """
            INSERT INTO sales
                (total_iqd, created_at, payment_method, customer_name,
                 customer_phone, paid_iqd, debt_iqd)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                total_iqd,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                payment_method,
                customer_name,
                customer_phone,
                paid_iqd,
                debt_iqd,
            ),
        )
        sale_id = sale_cursor.lastrowid
        for product, quantity, line_total in lines:
            db.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ?",
                (quantity, product["id"]),
            )
            db.execute(
                """
                INSERT INTO sale_items
                    (sale_id, product_id, product_name, barcode, quantity,
                     unit_price_iqd, line_total_iqd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sale_id,
                    product["id"],
                    product["name"],
                    product["barcode"],
                    quantity,
                    product["price_iqd"],
                    line_total,
                ),
            )
        db.commit()
    except ValueError as error:
        db.rollback()
        return jsonify(error=str(error)), 400
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("تعذر حفظ الفاتورة في قاعدة البيانات")
        return jsonify(error="تعذر حفظ الفاتورة. حاول مرة أخرى."), 500

    return jsonify(
        id=sale_id,
        total_iqd=total_iqd,
        payment_method=payment_method,
        paid_iqd=paid_iqd,
        debt_iqd=debt_iqd,
        message=f"تم إتمام البيع بنجاح — الفاتورة رقم {sale_id}",
    )


if __name__ == "__main__":
    app.run(debug=os.environ.get("POS_DEBUG") == "1")
