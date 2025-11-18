import os
import sqlite3
import json
from datetime import datetime
from functools import wraps
from flask import (
    Flask,
    g,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
import pathlib
from flask_wtf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
import smtplib
from email.message import EmailMessage
import requests
from flask_session import Session
import redis as redis_lib

APP_DB = "data/store.db"

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET", "dev-secret-change-me")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# upload config
BASE_DIR = pathlib.Path(__file__).parent
UPLOAD_FOLDER = BASE_DIR / "static" / "images"
UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
app.config["UPLOAD_FOLDER"] = str(UPLOAD_FOLDER)
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif"}

# CSRF protection
csrf = CSRFProtect()
csrf.init_app(app)

# Rate limiting
limiter = Limiter(key_func=get_remote_address)

# Optional Redis for limiter/session. Set REDIS_URL like redis://:pass@host:6379/0
REDIS_URL = os.environ.get('REDIS_URL')
redis_client = None
if REDIS_URL:
    try:
        redis_client = redis_lib.from_url(REDIS_URL)
        # configure limiter to use redis storage
        from limits.storage import RedisStorage
        storage = RedisStorage(REDIS_URL)
        limiter.init_app(app, storage_uri=REDIS_URL)
        # configure server-side sessions
        app.config['SESSION_TYPE'] = 'redis'
        app.config['SESSION_REDIS'] = redis_client
        app.config['SESSION_PERMANENT'] = False
        sess = Session()
        sess.init_app(app)
    except Exception as e:
        print('Could not initialize Redis, falling back to in-memory limiter/session:', e)
        limiter.init_app(app)
else:
    limiter.init_app(app)

# email token serializer
serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"])

# SMTP/email settings (configure in environment)
SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 587))
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASS = os.environ.get("SMTP_PASS")
# Use provided EMAIL_FROM env or default to the requested sender
EMAIL_FROM = os.environ.get("EMAIL_FROM", "msudhanshu416@gmail.com")


def send_email(to_address: str, subject: str, body: str):
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        # SMTP not configured; log and skip sending
        print("SMTP not configured; skipping sending email to", to_address)
        return False
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = EMAIL_FROM
        msg["To"] = to_address
        msg.set_content(body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return True
    except Exception as e:
        print("Failed sending email:", e)
        return False

# Stripe keys (set these in your environment for live test mode)
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY")
if STRIPE_SECRET_KEY:
    try:
        import stripe

        stripe.api_key = STRIPE_SECRET_KEY
    except Exception:
        stripe = None
else:
    stripe = None

# Razorpay client init (for India payments)
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET")
try:
    import razorpay
    razorpay_client = None
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET:
        razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
except Exception:
    razorpay = None
    razorpay_client = None


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(APP_DB)
        db.row_factory = sqlite3.Row
    return db


@app.context_processor
def inject_cart_count():
    cart = session.get('cart', {})
    count = sum(int(q) for q in cart.values()) if cart else 0
    user = session.get('username')
    return dict(cart_count=count, current_user=user)


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def query_db(query, args=(), one=False):
    cur = get_db().execute(query, args)
    rv = cur.fetchall()
    cur.close()
    return (rv[0] if rv else None) if one else rv


def execute_db(query, args=()):
    db = get_db()
    cur = db.execute(query, args)
    db.commit()
    return cur.lastrowid


def get_product(product_id):
    return query_db("SELECT * FROM products WHERE id = ?", (product_id,), one=True)


def load_cart_for_user(user_id):
    row = query_db("SELECT cart_json FROM customers WHERE id = ?", (user_id,), one=True)
    if not row:
        return {}
    try:
        return json.loads(row["cart_json"]) if row["cart_json"] else {}
    except Exception:
        return {}


def save_cart_for_user(user_id, cart):
    try:
        execute_db("UPDATE customers SET cart_json = ? WHERE id = ?", (json.dumps(cart), user_id))
    except Exception:
        # try insert if missing
        execute_db("INSERT OR REPLACE INTO customers (id, cart_json) VALUES (?, ?)", (user_id, json.dumps(cart)))


@app.route("/")
def index():
    return redirect(url_for("products"))


@app.route("/products")
def products():
    # support search and sort
    q = request.args.get('q', '').strip()
    sort = request.args.get('sort', 'new')
    sql = "SELECT * FROM products"
    args = ()
    if q:
        sql += " WHERE name LIKE ? OR description LIKE ?"
        like = f"%{q}%"
        args = (like, like)

    if sort == 'price_asc':
        sql += " ORDER BY price ASC"
    elif sort == 'price_desc':
        sql += " ORDER BY price DESC"
    else:
        sql += " ORDER BY id DESC"

    rows = query_db(sql, args)
    products = [dict(row) for row in rows]

    # featured: newest 4 products
    featured_rows = query_db("SELECT * FROM products ORDER BY id DESC LIMIT 4")
    featured = [dict(r) for r in featured_rows]

    # ensure featured products aren't shown twice in the main list
    try:
        featured_ids = {f['id'] for f in featured}
        products = [p for p in products if p['id'] not in featured_ids]
    except Exception:
        # if something odd happens, leave products as-is
        pass

    # build cart items for sidebar (if any)
    cart = session.get('cart', {})
    items = []
    total = 0.0
    for pid, qty in cart.items():
        prod = query_db("SELECT * FROM products WHERE id = ?", (pid,), one=True)
        if prod:
            it = dict(prod)
            it['quantity'] = int(qty)
            it['subtotal'] = it['price'] * it['quantity']
            total += it['subtotal']
            items.append(it)

    return render_template("products.html", products=products, featured=featured, cart_items=items, cart_total=total, q=q, sort=sort)



@app.route('/subscribe', methods=['POST'])
def subscribe():
    email = request.form.get('email')
    if not email:
        flash('Please provide an email')
        return redirect(request.referrer or url_for('products'))
    try:
        execute_db('INSERT INTO subscribers (email, created_at) VALUES (?, datetime("now"))', (email,))
        flash('Thanks — check your inbox for updates')
    except Exception:
        flash('You are already subscribed or an error occurred')
    return redirect(request.referrer or url_for('products'))


@app.route("/product/<int:product_id>")
def product_detail(product_id):
    p = get_product(product_id)
    if not p:
        flash("Product not found")
        return redirect(url_for("products"))
    return render_template("product.html", product=dict(p))


def _cart():
    return session.setdefault("cart", {})


@app.route("/cart")
def view_cart():
    cart = _cart()
    # if logged in, ensure session cart is synced from DB
    if session.get('user_id'):
        saved = load_cart_for_user(session['user_id'])
        # if saved has items and session empty, load saved
        if saved and not cart:
            session['cart'] = saved
            cart = session['cart']
    items = []
    total = 0.0
    for pid, qty in cart.items():
        prod = get_product(pid)
        if prod:
            item = dict(prod)
            item["quantity"] = qty
            item["subtotal"] = qty * item["price"]
            total += item["subtotal"]
            items.append(item)
    return render_template("cart.html", items=items, total=total)


@app.route('/api/cart')
def api_cart():
    cart = session.get('cart', {})
    items = []
    total = 0.0
    for pid, qty in cart.items():
        prod = get_product(pid)
        if prod:
            it = dict(prod)
            it['quantity'] = int(qty)
            it['subtotal'] = it['price'] * it['quantity']
            total += it['subtotal']
            items.append(it)
    return {
        'items': items,
        'total': total,
        'count': sum(int(q) for q in cart.values()) if cart else 0,
    }


@app.route("/cart/add", methods=["POST"])
def add_to_cart():
    pid = request.form.get("product_id")
    qty = int(request.form.get("quantity", 1))
    if not pid:
        return redirect(url_for("products"))
    cart = _cart()
    cart[pid] = cart.get(pid, 0) + qty
    session["cart"] = cart
    # persist for logged-in customers
    if session.get('user_id'):
        try:
            save_cart_for_user(session['user_id'], session['cart'])
        except Exception:
            pass
    flash("Added to cart")
    return redirect(request.referrer or url_for("products"))


@app.route("/cart/update", methods=["POST"])
def update_cart():
    cart = _cart()
    for pid, qty in request.form.items():
        if not pid.startswith("qty_"):
            continue
        _id = pid.split("qty_")[1]
        try:
            q = int(qty)
        except ValueError:
            q = 0
        if q <= 0:
            cart.pop(_id, None)
        else:
            cart[_id] = q
    session["cart"] = cart
    if session.get('user_id'):
        try:
            save_cart_for_user(session['user_id'], session['cart'])
        except Exception:
            pass
    flash("Cart updated")
    return redirect(url_for("view_cart"))


@app.route('/cart/change', methods=['POST'])
def change_cart_item():
    product_id = request.form.get('product_id')
    action = request.form.get('action')
    cart = _cart()
    if not product_id:
        return redirect(url_for('view_cart'))
    qty = int(cart.get(product_id, 0))
    if action == 'inc':
        qty += 1
        cart[product_id] = qty
    elif action == 'dec':
        qty -= 1
        if qty <= 0:
            cart.pop(product_id, None)
        else:
            cart[product_id] = qty
    elif action == 'remove':
        cart.pop(product_id, None)
    session['cart'] = cart
    if session.get('user_id'):
        try:
            save_cart_for_user(session['user_id'], session['cart'])
        except Exception:
            pass
    return redirect(url_for('view_cart'))


@app.route("/checkout", methods=["GET", "POST"])
def checkout():
    cart = _cart()
    if not cart:
        flash("Your cart is empty")
        return redirect(url_for("products"))

    if request.method == "POST":
        name = request.form.get("name")
        email = request.form.get("email")
        address = request.form.get("address")
        # Enforce email verification: if this email belongs to a customer and is not
        # verified, send a verification email and block order placement.
        try:
            cust = query_db("SELECT * FROM customers WHERE id = ?", (session.get('user_id'),), one=True) if session.get('user_id') else None
            if not cust:
                cust = query_db("SELECT * FROM customers WHERE email = ?", (email,), one=True)

            if cust:
                # cust is a sqlite3.Row — check email_verified (0/1)
                if not cust.get('email_verified'):
                    try:
                        token = serializer.dumps({'user_id': cust['id'], 'email': email})
                        verify_url = url_for('user_verify', token=token, _external=True)
                        body = f"Hello {name or ''},\n\nYour email is not verified. Please verify your email by clicking the link:\n{verify_url}\n\nAfter verification you will be able to place your order."
                        send_email(email, 'Verify your email to complete your order', body)
                    except Exception as e:
                        print('Could not send verification email during checkout:', e)
                    flash('Your email is not verified. A verification link has been sent to your email. Please verify before placing the order.')
                    return redirect(url_for('checkout'))
            else:
                # create a minimal customer record (guest) so we can track verification
                try:
                    new_id = execute_db('INSERT INTO customers (username, email, password_hash, email_verified) VALUES (?, ?, ?, ?)', (email, email, '', 0))
                    token = serializer.dumps({'user_id': new_id, 'email': email})
                    verify_url = url_for('user_verify', token=token, _external=True)
                    body = f"Hello,\n\nPlease verify your email by clicking the link:\n{verify_url}\n\nAfter verification you will be able to place your order."
                    send_email(email, 'Verify your email to complete your order', body)
                except Exception as e:
                    print('Could not create customer or send verification during checkout:', e)
                flash('A verification link has been sent to your email. Please verify before placing the order.')
                return redirect(url_for('checkout'))
        except Exception as e:
            print('Error checking/creating customer during checkout:', e)
        items = []
        total = 0.0
        for pid, qty in cart.items():
            prod = get_product(pid)
            if prod:
                it = dict(prod)
                it["quantity"] = qty
                it["subtotal"] = it["price"] * qty
                total += it["subtotal"]
                items.append(it)
        created_at = datetime.utcnow().isoformat()
        order_id = execute_db(
            "INSERT INTO orders (customer_name, email, address, items_json, total, created_at, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                email,
                address,
                json.dumps(items),
                total,
                created_at,
                "pending",
            ),
        )

        # If Stripe is configured, create a Checkout session and redirect there
        if stripe:
            # Build line items for Stripe
            line_items = []
            for it in items:
                line_items.append(
                    {
                        "price_data": {
                            "currency": "usd",
                            "product_data": {"name": it["name"]},
                            "unit_amount": int(it["price"] * 100),
                        },
                        "quantity": it["quantity"],
                    }
                )

            success_url = url_for("payment_success", _external=True) + "?session_id={CHECKOUT_SESSION_ID}&order_id=%d" % order_id
            cancel_url = url_for("checkout", _external=True)
            try:
                session_obj = stripe.checkout.Session.create(
                    payment_method_types=["card"],
                    line_items=line_items,
                    mode="payment",
                    success_url=success_url,
                    cancel_url=cancel_url,
                )
                # store stripe session id on the order
                execute_db("UPDATE orders SET stripe_session_id = ? WHERE id = ?", (session_obj.id, order_id))
                # clear cart and redirect to Stripe
                session.pop("cart", None)
                return redirect(session_obj.url, code=303)
            except Exception as e:
                flash("Payment initialization failed: %s" % str(e))
                # fall back to non-payment flow

        # If no Stripe or fallback, mark order placed and show confirmation
        order = {
            "id": order_id,
            "customer_name": name,
            "email": email,
            "address": address,
            "items": items,
            "total": total,
            "created_at": created_at,
            "status": "placed",
        }
        session.pop("cart", None)
        flash("Order placed successfully")
        return render_template("order_confirm.html", order=order)

    # GET
    # show summary
    items = []
    total = 0.0
    for pid, qty in cart.items():
        prod = get_product(pid)
        if prod:
            it = dict(prod)
            it["quantity"] = qty
            it["subtotal"] = it["price"] * qty
            total += it["subtotal"]
            items.append(it)
    return render_template("checkout.html", items=items, total=total)


@app.route("/admin", methods=["GET", "POST"])
def admin():
    # Admin-managed product add/edit/delete will be available here
    # This route will be protected by admin login in routing below.
    if request.method == "POST":
        name = request.form.get("name")
        price = float(request.form.get("price", 0))
        description = request.form.get("description", "")
        image = request.form.get("image", "")
        stock = int(request.form.get("stock", 0))
        execute_db(
            "INSERT INTO products (name, description, price, image, stock) VALUES (?, ?, ?, ?, ?)",
            (name, description, price, image, stock),
        )
        flash("Product added")
        return redirect(url_for("admin_products"))

    return redirect(url_for("admin_products"))


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("is_admin"):
            flash("Please log in as admin to access that page")
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)

    return decorated


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute")
def login():
    next_url = request.args.get("next") or url_for("admin_products")
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        user = query_db("SELECT * FROM users WHERE username = ?", (username,), one=True)
        if user and check_password_hash(user["password_hash"], password):
            session["is_admin"] = True
            session["admin_id"] = user["id"]
            # set username for navbar/greeting
            try:
                session["username"] = user["username"]
            except Exception:
                session["username"] = None
            flash("Logged in")
            return redirect(next_url)
        flash("Invalid credentials")
    return render_template("login.html", next=next_url)



@app.route('/user/register', methods=['GET', 'POST'])
def user_register():
    if request.method == 'POST':
        username = request.form.get('username')
        email = request.form.get('email')
        password = request.form.get('password')
        if not username or not email or not password:
            flash('All fields required')
            return redirect(url_for('user_register'))
        pw_hash = generate_password_hash(password)
        try:
            execute_db('INSERT INTO customers (username, email, password_hash) VALUES (?, ?, ?)', (username, email, pw_hash))
            # login user
            row = query_db('SELECT id FROM customers WHERE username = ?', (username,), one=True)
            session['user_id'] = row['id']
            session['username'] = username
            # merge any existing saved cart with session cart
            saved = load_cart_for_user(session['user_id'])
            sess_cart = session.get('cart', {})
            # merge by summing quantities
            for k, v in saved.items():
                sess_cart[k] = sess_cart.get(k, 0) + int(v)
            session['cart'] = sess_cart
            # persist merged cart
            try:
                save_cart_for_user(session['user_id'], session['cart'])
            except Exception:
                pass
            # send verification email
            try:
                token = serializer.dumps({'user_id': session['user_id'], 'email': email})
                verify_url = url_for('user_verify', token=token, _external=True)
                body = f"Hello {username},\n\nPlease verify your email by clicking the link:\n{verify_url}\n\nIf you didn't sign up, ignore this email."
                send_email(email, 'Verify your account', body)
            except Exception as e:
                print('Could not queue verification email:', e)
            flash('Registered and logged in')
            return redirect(url_for('products'))
        except Exception as e:
            flash('Could not create user: %s' % str(e))
            return redirect(url_for('user_register'))
    return render_template('user_register.html')


@app.route('/user/login', methods=['GET', 'POST'])
@limiter.limit("6 per minute")
def user_login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = query_db('SELECT * FROM customers WHERE username = ? OR email = ?', (username, username), one=True)
        if user and check_password_hash(user['password_hash'], password):
            session['user_id'] = user['id']
            session['username'] = user['username']
            # merge saved cart into session cart
            saved = load_cart_for_user(session['user_id'])
            sess_cart = session.get('cart', {})
            for k, v in saved.items():
                sess_cart[k] = sess_cart.get(k, 0) + int(v)
            session['cart'] = sess_cart
            # persist merged cart
            try:
                save_cart_for_user(session['user_id'], session['cart'])
            except Exception:
                pass
            flash('Logged in')
            return redirect(url_for('products'))
        flash('Invalid credentials')
    return render_template('user_login.html')


@app.route('/user/verify/<token>')
def user_verify(token):
    try:
        data = serializer.loads(token, max_age=60*60*24)
    except SignatureExpired:
        flash('Verification link expired')
        return redirect(url_for('products'))
    except BadSignature:
        flash('Invalid verification link')
        return redirect(url_for('products'))
    user_id = data.get('user_id')
    email = data.get('email')
    if not user_id:
        flash('Invalid token')
        return redirect(url_for('products'))
    execute_db('UPDATE customers SET email_verified = 1 WHERE id = ?', (user_id,))
    flash('Email verified — thank you')
    return redirect(url_for('products'))


@app.route('/user/forgot', methods=['GET', 'POST'])
@limiter.limit('3 per minute')
def user_forgot():
    if request.method == 'POST':
        email = request.form.get('email')
        user = query_db('SELECT * FROM customers WHERE email = ?', (email,), one=True)
        if user:
            token = serializer.dumps({'user_id': user['id'], 'email': user['email']})
            reset_url = url_for('user_reset', token=token, _external=True)
            body = f"Hello,\n\nTo reset your password click:\n{reset_url}\n\nIf you didn't request this, ignore."
            send_email(user['email'], 'Password reset', body)
        # Always show generic message
        flash('If an account with that email exists, a reset link was sent')
        return redirect(url_for('user_forgot'))
    return render_template('user_forgot.html')


@app.route('/user/reset/<token>', methods=['GET', 'POST'])
@limiter.limit('5 per minute')
def user_reset(token):
    try:
        data = serializer.loads(token, max_age=60*60)
    except SignatureExpired:
        flash('Reset link expired')
        return redirect(url_for('user_forgot'))
    except BadSignature:
        flash('Invalid reset link')
        return redirect(url_for('user_forgot'))
    user_id = data.get('user_id')
    if not user_id:
        flash('Invalid reset token')
        return redirect(url_for('user_forgot'))
    if request.method == 'POST':
        password = request.form.get('password')
        confirm = request.form.get('confirm')
        if not password or password != confirm:
            flash('Passwords do not match')
            return redirect(url_for('user_reset', token=token))
        pw_hash = generate_password_hash(password)
        execute_db('UPDATE customers SET password_hash = ? WHERE id = ?', (pw_hash, user_id))
        flash('Password updated — you can now log in')
        return redirect(url_for('user_login'))
    return render_template('user_reset.html')


@app.route("/admin/users", methods=["GET", "POST"])
@admin_required
def admin_users():
    # Create new admin user
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        if not username or not password:
            flash("username and password required")
            return redirect(url_for("admin_users"))
        pw_hash = generate_password_hash(password)
        try:
            execute_db("INSERT INTO users (username, password_hash) VALUES (?, ?)", (username, pw_hash))
            flash("Admin user created")
        except Exception as e:
            flash("Could not create user: %s" % str(e))
        return redirect(url_for("admin_users"))

    users = query_db("SELECT id, username FROM users ORDER BY id")
    return render_template("admin_users.html", users=[dict(u) for u in users])


@app.route("/admin/user/<int:user_id>/password", methods=["POST"])
@admin_required
def admin_user_change_password(user_id):
    pw = request.form.get("password")
    if not pw:
        flash("Password required")
        return redirect(url_for("admin_users"))
    pw_hash = generate_password_hash(pw)
    execute_db("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))
    flash("Password updated")
    return redirect(url_for("admin_users"))


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@app.route("/admin/product/<int:product_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_product(product_id):
    p = query_db("SELECT * FROM products WHERE id = ?", (product_id,), one=True)
    if not p:
        flash("Product not found")
        return redirect(url_for("admin_products"))
    if request.method == "POST":
        name = request.form.get("name")
        price = float(request.form.get("price", 0))
        description = request.form.get("description", "")
        stock = int(request.form.get("stock", 0))
        image_url = request.form.get("image") or None

        # handle file upload
        file = request.files.get("image_file")
        if file and file.filename and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            # prefix with timestamp to avoid collisions
            fname = f"{int(datetime.utcnow().timestamp())}_{filename}"
            dest = pathlib.Path(app.config["UPLOAD_FOLDER"]) / fname
            file.save(dest)
            image_url = url_for("static", filename=f"images/{fname}")

        execute_db(
            "UPDATE products SET name = ?, description = ?, price = ?, image = ?, stock = ? WHERE id = ?",
            (name, description, price, image_url, stock, product_id),
        )
        flash("Product updated")
        return redirect(url_for("admin_products"))

    return render_template("admin_product_edit.html", product=dict(p))


@app.route("/logout")
def logout():
    # clear both admin and user sessions
    # if a user is logged in, persist their cart
    user_id = session.get('user_id')
    if user_id:
        try:
            save_cart_for_user(user_id, session.get('cart', {}))
        except Exception:
            pass
    session.pop("is_admin", None)
    session.pop("admin_id", None)
    session.pop("user_id", None)
    session.pop("username", None)
    flash("Logged out")
    return redirect(url_for("products"))


@app.route("/admin/products", methods=["GET", "POST"])
@admin_required
def admin_products():
    # Handle product creation from the admin products page
    if request.method == "POST":
        name = request.form.get("name")
        price = float(request.form.get("price", 0))
        description = request.form.get("description", "")
        image = request.form.get("image", "")
        stock = int(request.form.get("stock", 0))

        # handle file upload if present
        file = request.files.get("image_file")
        image_url = image or None
        if file and file.filename and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            fname = f"{int(datetime.utcnow().timestamp())}_{filename}"
            dest = pathlib.Path(app.config["UPLOAD_FOLDER"]) / fname
            file.save(dest)
            image_url = url_for("static", filename=f"images/{fname}")

        execute_db(
            "INSERT INTO products (name, description, price, image, stock) VALUES (?, ?, ?, ?, ?)",
            (name, description, price, image_url, stock),
        )
        flash("Product added")
        return redirect(url_for("admin_products"))

    prods = query_db("SELECT * FROM products ORDER BY id DESC")
    return render_template("admin.html", products=[dict(p) for p in prods])


@app.route("/admin/product/<int:product_id>/delete", methods=["POST"])
@admin_required
def admin_delete_product(product_id):
    execute_db("DELETE FROM products WHERE id = ?", (product_id,))
    flash("Product deleted")
    return redirect(url_for("admin_products"))


@app.route("/admin/orders")
@admin_required
def admin_orders():
    rows = query_db("SELECT * FROM orders ORDER BY id DESC")
    orders = [dict(r) for r in rows]
    # parse items_json for display
    for o in orders:
        try:
            o["items"] = json.loads(o.get("items_json") or "[]")
        except Exception:
            o["items"] = []
    return render_template("admin_orders.html", orders=orders)


@app.route("/admin/order/<int:order_id>")
@admin_required
def admin_order_detail(order_id):
    o = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not o:
        flash("Order not found")
        return redirect(url_for("admin_orders"))
    order = dict(o)
    try:
        order["items"] = json.loads(order.get("items_json") or "[]")
    except Exception:
        order["items"] = []
    return render_template("admin_order_detail.html", order=order)


def shiprocket_auth():
    """Get Shiprocket auth token (requires SHIPROCKET_EMAIL and SHIPROCKET_PASSWORD env vars)."""
    SHIPROCKET_EMAIL = os.environ.get('SHIPROCKET_EMAIL')
    SHIPROCKET_PASSWORD = os.environ.get('SHIPROCKET_PASSWORD')
    if not SHIPROCKET_EMAIL or not SHIPROCKET_PASSWORD:
        return None
    try:
        r = requests.post('https://apiv2.shiprocket.in/v1/external/auth/login', json={'email': SHIPROCKET_EMAIL, 'password': SHIPROCKET_PASSWORD})
        if r.status_code == 200:
            return r.json().get('token')
    except Exception as e:
        print('Shiprocket auth error', e)
    return None


@app.route('/admin/shipments')
@admin_required
def admin_shipments():
    rows = query_db('SELECT * FROM shipments ORDER BY id DESC')
    shipments = [dict(r) for r in rows]
    return render_template('admin_shipments.html', shipments=shipments)


@app.route('/admin/order/<int:order_id>/create_shipment', methods=['GET', 'POST'])
@admin_required
def admin_create_shipment(order_id):
    o = query_db('SELECT * FROM orders WHERE id = ?', (order_id,), one=True)
    if not o:
        flash('Order not found')
        return redirect(url_for('admin_orders'))
    order = dict(o)
    if request.method == 'POST':
        carrier = request.form.get('carrier')
        service = request.form.get('service')
        weight = float(request.form.get('weight', 0.5))
        # Try to create shipment via Shiprocket if configured
        token = shiprocket_auth()
        tracking = None
        status = 'created'
        if token:
            try:
                payload = {
                    'order_id': str(order_id),
                    'order_date': order.get('created_at'),
                    'channel_id': None,
                    'billing_customer_name': order.get('customer_name'),
                    'billing_customer_address': order.get('address'),
                    'billing_customer_phone': order.get('email'),
                    'shipping_is_billing': True,
                    'payment_method': 'Prepaid' if order.get('status') == 'paid' else 'COD',
                    'shipping_charges': 0,
                    'sub_total': order.get('total') or 0,
                    'length': 10,
                    'breadth': 10,
                    'height': 5,
                    'weight': weight,
                }
                headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}
                r = requests.post('https://apiv2.shiprocket.in/v1/external/shipments/create/adhoc', json=payload, headers=headers)
                if r.status_code in (200,201):
                    data = r.json()
                    tracking = data.get('shipment_id') or data.get('tracking_number')
                    status = 'shipped'
                else:
                    print('Shiprocket create shipment failed', r.status_code, r.text)
            except Exception as e:
                print('Shiprocket error', e)

        # Insert in shipments table
        execute_db('INSERT INTO shipments (order_id, carrier, tracking_number, status) VALUES (?, ?, ?, ?)', (order_id, carrier, tracking, status))
        flash('Shipment created')
        return redirect(url_for('admin_shipments'))

    return render_template('admin_create_shipment.html', order=order)


@app.route("/admin/order/<int:order_id>/update", methods=["POST"])
@admin_required
def admin_order_update(order_id):
    status = request.form.get("status")
    execute_db("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
    flash("Order updated")
    return redirect(url_for("admin_order_detail", order_id=order_id))


@app.route("/payment_success")
def payment_success():
    # Called by Stripe after successful payment (or can be used by manual redirect)
    session_id = request.args.get("session_id")
    order_id = request.args.get("order_id")
    if stripe and session_id and order_id:
        try:
            s = stripe.checkout.Session.retrieve(session_id)
            payment_status = s.get("payment_status")
            if payment_status == "paid":
                execute_db("UPDATE orders SET status = ? WHERE id = ?", ("paid", int(order_id)))
                flash("Payment successful — order updated")
            else:
                flash("Payment status: %s" % str(payment_status))
        except Exception as e:
            flash("Could not verify payment: %s" % str(e))

    return redirect(url_for("products"))


@app.route('/webhook/stripe', methods=['POST'])
def webhook_stripe():
    # verify and handle webhook events from Stripe
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get('Stripe-Signature')
    endpoint_secret = os.environ.get('STRIPE_WEBHOOK_SECRET')
    if not stripe or not endpoint_secret:
        return ('', 400)
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, endpoint_secret)
    except Exception as e:
        print('Stripe webhook error', e)
        return ('', 400)

    # handle checkout.session.completed
    if event['type'] == 'checkout.session.completed':
        session_obj = event['data']['object']
        order_id = session_obj.get('client_reference_id') or session_obj.get('metadata', {}).get('order_id')
        # Mark order paid if found
        if order_id:
            try:
                execute_db('UPDATE orders SET status = ? WHERE id = ?', ('paid', int(order_id)))
            except Exception as e:
                print('Failed to update order status from stripe webhook', e)
    return ('', 200)


@app.route('/webhook/razorpay', methods=['POST'])
def webhook_razorpay():
    # Razorpay webhook handler
    payload = request.get_data(as_text=True)
    signature = request.headers.get('X-Razorpay-Signature')
    if not razorpay_client or not RAZORPAY_WEBHOOK_SECRET:
        return ('', 400)
    try:
        razorpay_client.utility.verify_webhook_signature(payload, signature, RAZORPAY_WEBHOOK_SECRET)
    except Exception as e:
        print('Razorpay webhook signature verification failed', e)
        return ('', 400)
    data = request.get_json()
    event = data.get('event')
    # handle payment captured
    if event == 'payment.captured':
        payload_entity = data.get('payload', {}).get('payment', {}).get('entity', {})
        notes = payload_entity.get('notes', {})
        order_id = notes.get('order_id') or payload_entity.get('order_id')
        if order_id:
            try:
                execute_db('UPDATE orders SET status = ? WHERE id = ?', ('paid', int(order_id)))
            except Exception as e:
                print('Failed to update order status from razorpay webhook', e)
    return ('', 200)


if __name__ == "__main__":
    app.run(debug=True)
