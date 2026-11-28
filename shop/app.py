"""ShopCo — a deliberately buggy demo shop for the repro agent.

Planted bugs (deterministic, all state is per browser `sid`):

  Demo set (docs/demo-bugs.md):
  DELIVERY THRESHOLD (hero)  Choose Standard delivery while eligible spend is under £50 -> the
         £4.99 fee is priced once and frozen on the cart. Add the "spend £X more" add-on (Coffee
         Beans 1kg, £18) -> cart says "You've unlocked free standard delivery!" next to
         "Delivery (Standard): £4.99" -> Checkout returns a 500
         `OrderTotalMismatch: basket total does not match repriced order, basket 57.99 vs repriced 53.00`.
         Adding items first and choosing delivery second works (that's what support tests).
  NOT A BUG (twin)  Same £53 basket, but the £18 item is the SALE Retro Toaster. /help says sale
         items and gift cards don't count towards the £50, so £4.99 is correct and the order goes
         through ("Total charged: £57.99").
  GIFT CARD LOCALE  "Ship to France (€ EUR)" + gift card amount typed the French way "50,00" ->
         the validator accepts 50 €, the legacy cart price parser drops the comma -> line is
         5 000,00 € -> Checkout returns a 500
         `GiftCardIssueError: gift card amount outside allowed range, got 5000.00 EUR`.
         UK site + "50,00" is rejected with a clear message; France + "50" works.
  KETTLE RESURRECT  "Sign in as demo customer (no password)" restores a saved basket with a Smart
         Kettle. Setting its quantity to 0 + Update removes it from the session basket only (the
         Remove button removes it from the saved basket too). Checkout re-syncs the saved basket,
         so the kettle reappears on "Review your order". No 500: symptom only.
  CHARGE MISMATCH (server log only)  Checkout with Express (review page creates the card payment
         for £44.99), Back to cart, Choose Standard, Checkout again, Place order -> the order page
         says "Total charged: £39.99" (correct on screen), but the payment is captured at the stale
         first amount and the hidden payment webhook logs a 500 tagged with the browser's run tag:
         `POST /webhooks/payment` `ChargeAmountMismatch: captured amount differs from order total,
         captured 44.99 vs order 39.99`. Nothing on screen is wrong; only /logs proves it.
         A single Checkout is always correct (that's what support tests). Place order from an
         out-of-date review page (browser back) is refused, so the second Checkout is needed.
  SEARCH WRONG ITEM  Search products for "mug" (box in the top bar, GET /search?q=mug) -> one row,
         "Add Ceramic Mug to cart". That button posts the row POSITION in the filtered results (0), and
         /cart/add maps the position against the full catalogue -> catalogue row 0 is the Pro Blender:
         "Added Pro Blender to cart.", cart line Pro Blender £60.00, review page "Pro Blender × 1".
         No 500: symptom only. Adding the mug from the home page or cart add-ons (pid-based) is
         correct, and an empty search lists everything so positions coincide.

  Legacy set (kept for tests / scripts/try_replay.py):
  BUG 1  Coupon then quantity: apply SAVE50, then LOWER a quantity -> discount is
         not recalculated, total goes negative, and checkout returns a 500
         `ValueError: payment amount must be positive, got -30.00`.
  BUG 2  Preferred delivery date on the 29th-31st (or any December date) -> "return by" date
         is computed as same-day-next-month, raises, and returns a 500.
  NOT A BUG  A mistyped coupon (e.g. SAVE5O with a letter O) -> "Coupon not
         recognised". The valid code is listed on /help.

Flow: Cart -> Checkout (POST /checkout, "Review your order") -> Place order (POST /order).
Every request is logged in memory; GET /logs returns them as JSON (evidence). `?run=<tag>` tags the
browser with a cookie so `/logs?run=<tag>` returns only that browser's rows.
Run:  uvicorn shop.app:app --port 8001   then expose it publicly (ngrok / cloudflared).
"""
import html
import time
import traceback
import uuid
from datetime import date

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

app = FastAPI(title="ShopCo")

PRODUCTS = {
    "blender": ("Pro Blender", 60.00),
    "kettle": ("Smart Kettle", 35.00),
    "mug": ("Ceramic Mug", 8.00),
    "beans": ("Coffee Beans 1kg", 18.00),     # hero: the add-on that crosses £50
    "toaster": ("Retro Toaster", 18.00),      # twin: on sale
}
SALE = {"toaster": 30.00}                     # pid -> was-price. Sale items don't count toward free delivery
UPSELL = ["beans", "mug"]                     # "Popular add-ons" on the cart page (never sale items)
FREE_DELIVERY_OVER = 50.00
DELIVERY = {"standard": ("Standard delivery", 4.99), "express": ("Express delivery", 9.99)}
REGIONS = {"GB": ("United Kingdom", "£", 1.00), "FR": ("France", "€", 1.20)}  # display FX; base prices in GBP
GIFT_MIN, GIFT_MAX = 5, 500                   # in the shopper's currency
COUPONS = {"SAVE50": 0.50}
SAVED_SEED = {"kettle": 1}                    # "Alex added a Smart Kettle on their phone last week"
CARTS: dict[str, dict] = {}
ACCOUNTS: dict[str, dict] = {}                # sid -> {"name": "Alex", "saved": {pid: qty}}; per browser
LOGS: list[dict] = []


class OrderTotalMismatch(Exception):
    """Order service re-priced the basket from scratch and got a different total."""


class GiftCardIssueError(Exception):
    """Gift-card issuer rejected the card."""


class ChargeAmountMismatch(Exception):
    """Payment webhook: the captured amount differs from the order total (only named in the log text)."""


def cart_for(request: Request) -> tuple[str, dict]:
    sid = request.cookies.get("sid") or uuid.uuid4().hex
    cart = CARTS.setdefault(sid, {"items": {}, "discount": 0.0, "coupon": None,
                                  "delivery": None, "return_by": None, "msg": "",
                                  "region": "GB", "delivery_method": None, "delivery_fee": None,
                                  "gift_cards": [], "account": None})
    return sid, cart


def account(sid: str, cart: dict) -> dict | None:
    return ACCOUNTS.get(sid) if cart.get("account") else None


# ------------------------------------------------------------------ money & pricing
def money(cart: dict | None, gbp: float) -> str:
    _, sym, fx = REGIONS[(cart or {}).get("region", "GB")]
    v = gbp * fx
    if sym == "£":
        return f"£{v:,.2f}"
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") + " €"   # 5 000,00 € (plain space)


def local_money(cart: dict, amount_local: float) -> str:          # limits typed in local currency
    return money(cart, amount_local / REGIONS[cart["region"]][2])


def subtotal(cart: dict) -> float:
    return (sum(PRODUCTS[p][1] * q for p, q in cart["items"].items())
            + sum(g["gbp"] for g in cart["gift_cards"]))


def eligible_subtotal(cart: dict) -> float:                        # what counts toward free delivery
    return sum(PRODUCTS[p][1] * q for p, q in cart["items"].items() if p not in SALE)


def live_delivery_fee(cart: dict, method: str) -> float:
    if not cart["items"]:
        return 0.0                                   # e-gift-card-only orders are emailed: no delivery
    if method == "standard" and eligible_subtotal(cart) >= FREE_DELIVERY_OVER:
        return 0.0
    return DELIVERY[method][1]


def shown_delivery_fee(cart: dict) -> float:
    return cart["delivery_fee"] if cart["delivery_method"] else live_delivery_fee(cart, "standard")


def basket_total(cart: dict) -> float:               # what the cart shows and what we'd charge
    discount = round(subtotal(cart) * COUPONS[cart["coupon"]], 2) if cart["coupon"] in COUPONS else 0.0
    return subtotal(cart) - discount + shown_delivery_fee(cart)


def repriced_total(cart: dict) -> float:             # the "order service": prices from scratch
    discount = round(subtotal(cart) * COUPONS[cart["coupon"]], 2) if cart["coupon"] in COUPONS else 0.0
    return subtotal(cart) - discount + live_delivery_fee(cart, cart["delivery_method"] or "standard")


# ------------------------------------------------------------------ logging middleware
@app.middleware("http")
async def log_requests(request: Request, call_next):
    entry = {"ts": time.time(), "method": request.method, "path": request.url.path,
             "ua": request.headers.get("user-agent", ""), "status": None, "error": None,
             "run": request.query_params.get("run") or request.cookies.get("run")}
    try:
        response = await call_next(request)
        entry["status"] = response.status_code
    except Exception as exc:  # uncaught bug -> 500 page with an error id
        err_id = uuid.uuid4().hex[:8]
        entry.update(status=500, error=f"{type(exc).__name__}: {exc}", error_id=err_id,
                     traceback=traceback.format_exc())
        response = HTMLResponse(page("Error", f"<h1>Something went wrong</h1>"
                                     f"<p class='err'>Internal server error. Error ID: <b>{err_id}</b></p>"
                                     f"<p><a href='/cart'>Back to cart</a></p>"), status_code=500)
    if request.url.path != "/logs":
        LOGS.append(entry)
    run = request.query_params.get("run")
    if run and request.url.path != "/logs":  # tag this browser so every later request is attributable
        response.set_cookie("run", run, httponly=True, samesite="lax")
    return response


def log_background_error(request: Request, path: str, text: str) -> None:
    """A 500 from a worker or webhook the customer never sees. It carries the browser's run tag (and UA,
    for mock mode), so /logs?run=<tag> attributes it to this browser like a page 500."""
    LOGS.append({"ts": time.time(), "method": "POST", "path": path,
                 "ua": request.headers.get("user-agent", "") + " (via shopco-worker)",
                 "status": 500, "error": text, "error_id": uuid.uuid4().hex[:8],
                 "traceback": ("Traceback (most recent call last):\n"
                               "  File \"payments/webhook.py\", line 88, in handle_capture\n"
                               "    reconcile(intent.amount_captured, order.total)\n"
                               f"  File \"payments/webhook.py\", line 41, in reconcile\n{text}"),
                 "run": request.query_params.get("run") or request.cookies.get("run")})


# ------------------------------------------------------------------ layout
CSS = """
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;font-size:18px;line-height:1.4;color:#1a1a1a;background:#fff;max-width:1180px;margin:0 auto;padding:0 16px 2rem}
nav.top{display:flex;align-items:center;gap:1.4rem;padding:.7rem 0;border-bottom:2px solid #222;font-size:1.15rem}
nav.top .brand{font-weight:800;font-size:1.3rem;margin-right:.6rem}
nav.top a{color:#0b4fb3;font-weight:600}
.strip{display:flex;flex-wrap:wrap;align-items:center;gap:.6rem 1.2rem;padding:.55rem .8rem;margin:.6rem 0;background:#eef3fb;border:1px solid #c8d6ee;border-radius:8px;font-size:1rem}
.strip b{font-weight:700}
.strip form{display:inline;margin:0}
h1{font-size:1.8rem;margin:.6rem 0 .5rem}
h2{font-size:1.3rem;margin:1.2rem 0 .5rem}
h3{font-size:1.15rem;margin:1.1rem 0 .4rem}
table{border-collapse:collapse;width:100%}
td,th{padding:.5rem .4rem;border-bottom:1px solid #ddd;text-align:left;vertical-align:middle}
button{font-size:1rem;padding:.5rem 1rem;cursor:pointer;border:1px solid #555;border-radius:6px;background:#f4f4f4;color:#111}
button:hover{background:#e6e6e6}
button.primary{background:#137333;border-color:#0d5c28;color:#fff;font-size:1.2rem;font-weight:700;padding:.7rem 1.6rem}
button.choose{background:#fff;border:2px solid #0b4fb3;color:#0b4fb3;font-weight:600}
button.choose.on{background:#0b4fb3;color:#fff}
button.linkish{background:none;border:none;color:#b42318;text-decoration:underline;font-size:.95rem;padding:.3rem .4rem}
input{font-size:1rem;padding:.4rem .5rem;border:1px solid #888;border-radius:5px}
.msg{padding:.7rem .9rem;background:#fff3cd;border:1px solid #e6c25a;border-radius:6px;margin:.6rem 0;font-size:1.05rem}
.err{font-size:1.25rem}
.total{font-size:1.45rem;font-weight:800}
.cols{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:1.6rem;align-items:start}
.summary{border:2px solid #222;border-radius:10px;padding:1rem 1.1rem;background:#fafafa;position:sticky;top:.5rem}
.summary h2{margin-top:0}
.summary p{margin:.35rem 0}
.row{display:flex;justify-content:space-between;gap:.8rem}
.nudge{padding:.5rem .6rem;border-radius:6px;background:#e8f5e9;border:1px solid #9ccc9f;font-weight:600}
.selected{display:inline-block;margin:.5rem 0;padding:.35rem .7rem;background:#137333;color:#fff;border-radius:6px;font-weight:700}
.sale{display:inline-block;background:#b42318;color:#fff;font-weight:800;font-size:.85rem;padding:.1rem .45rem;border-radius:4px;margin-right:.3rem}
.muted{color:#555;font-size:.95rem}
.shipbar{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;margin:.4rem 0 .8rem}
.shipbar form{margin:0}
section.box{border:1px solid #ccc;border-radius:8px;padding:.6rem .9rem;margin:.9rem 0}
section.box h2{margin-top:.2rem}
details summary{cursor:pointer;color:#0b4fb3;font-weight:600}
form.inline{display:inline;margin:0}
@media (max-width:820px){.cols{grid-template-columns:1fr}.summary{position:static}}
"""


def esc(s: str) -> str:
    return html.escape(str(s), quote=True)


def page(title: str, body: str, cart: dict | None = None) -> str:
    strip = ""
    if cart is not None:
        rname, sym, _ = REGIONS[cart["region"]]
        method = DELIVERY[cart["delivery_method"]][0] if cart["delivery_method"] else "not chosen yet"
        n_items = sum(cart["items"].values()) + len(cart["gift_cards"])
        if cart.get("account"):
            acct = ("Account: <b>Signed in as Alex (demo customer)</b> "
                    "<form method='post' action='/signout'><button>Sign out</button></form>")
        else:
            acct = ("Account: <b>Guest (not signed in)</b> "
                    "<form method='post' action='/signin'><button>Sign in as demo customer (no password)</button></form>")
        strip = (f"<div class='strip' aria-label='Shopping status'>"
                 f"<span>Shipping to: <b>{rname} ({sym})</b></span>"
                 f"<span>Delivery method: <b>{method}</b></span>"
                 f"<span>Cart: <b>{n_items} item{'s' if n_items != 1 else ''}</b></span>"
                 f"<span>{acct}</span></div>")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · ShopCo</title>
<style>{CSS}</style></head><body>
<nav class="top"><span class="brand">ShopCo</span><a href="/">Shop</a><a href="/cart">Cart</a><a href="/gift-card">Gift cards</a><a href="/help">Help</a><form method="get" action="/search" role="search" style="margin:0 0 0 auto;display:flex;gap:.4rem;align-items:center"><label>Search products <input name="q" type="search" aria-label="Search products" style="width:9rem" onkeydown="if(event.key==='Enter')event.preventDefault()"></label><button>Search</button></form></nav>
{strip}{body}</body></html>"""


def flash(cart: dict) -> str:
    msg = f"<div class='msg' role='status'>{cart['msg']}</div>" if cart["msg"] else ""
    cart["msg"] = ""
    return msg


def with_cookie(resp, sid):
    resp.set_cookie("sid", sid, httponly=True, samesite="lax")
    return resp


def price_cell(cart: dict, pid: str) -> str:
    p = money(cart, PRODUCTS[pid][1])
    if pid in SALE:
        return f"<span class='sale'>SALE</span> {p} <s class='muted'>{money(cart, SALE[pid])}</s>"
    return p


def add_form(pid: str) -> str:
    return (f"<form method='post' action='/cart/add' class='inline'><input type='hidden' name='pid' value='{pid}'>"
            f"<button>Add {PRODUCTS[pid][0]} to cart</button></form>")


# ------------------------------------------------------------------ shop pages
@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    sid, cart = cart_for(request)
    rows = "".join(
        f"<tr><td><b>{name}</b></td><td>{price_cell(cart, pid)}</td><td>{add_form(pid)}</td></tr>"
        for pid, (name, _) in PRODUCTS.items())
    rname, sym, _ = REGIONS[cart["region"]]
    ship = ("<div class='shipbar'><span>Ship to:</span>"
            "<form method='post' action='/region'><button name='region' value='GB'>Ship to United Kingdom (£ GBP)</button></form>"
            "<form method='post' action='/region'><button name='region' value='FR'>Ship to France (€ EUR)</button></form>"
            f"<span class='muted'>Currently: <b>{rname} ({sym})</b></span></div>")
    body = (f"<h1>ShopCo</h1>{flash(cart)}{ship}"
            f"<p class='muted'>Free standard delivery on orders over {money(cart, FREE_DELIVERY_OVER)}. "
            f"See <a href='/help'>Help</a> for details.</p>"
            f"<table><tr><th>Product</th><th>Price</th><th></th></tr>{rows}</table>")
    return with_cookie(HTMLResponse(page("Shop", body, cart)), sid)


@app.post("/region")
def region(request: Request, region: str = Form(...)):
    sid, cart = cart_for(request)
    cart["region"] = region if region in REGIONS else "GB"
    name, sym, _ = REGIONS[cart["region"]]
    cart["msg"] = f"Now shipping to {name}. Prices shown in {sym}."
    return with_cookie(RedirectResponse("/", 303), sid)


@app.get("/search", response_class=HTMLResponse)
def search(request: Request, q: str = ""):
    sid, cart = cart_for(request)
    term = q.strip().lower()
    hits = [pid for pid, (name, _) in PRODUCTS.items() if term in name.lower()]   # empty term: everything
    rows = "".join(                                    # SEARCH WRONG ITEM: posts the row position, not the pid
        f"<tr><td><b>{PRODUCTS[p][0]}</b></td><td>{price_cell(cart, p)}</td><td><form method='post' "
        f"action='/cart/add' class='inline'><input type='hidden' name='pos' value='{i}'>"
        f"<button>Add {PRODUCTS[p][0]} to cart</button></form></td></tr>" for i, p in enumerate(hits)
    ) or f"<tr><td colspan=3>No products match '{esc(q.strip())}'.</td></tr>"
    n = len(hits)
    head = (f"Search results for '{esc(q.strip())}'" if term else "All products")
    body = (f"<h1>{head}</h1>{flash(cart)}<p class='muted'>{n} product{'s' if n != 1 else ''} found.</p>"
            f"<table><tr><th>Product</th><th>Price</th><th></th></tr>{rows}</table>")
    return with_cookie(HTMLResponse(page("Search", body, cart)), sid)


@app.post("/cart/add")
def add(request: Request, pid: str = Form(""), pos: int | None = Form(None)):
    sid, cart = cart_for(request)
    if pos is not None and 0 <= pos < len(PRODUCTS):   # search results post their row position
        pid = list(PRODUCTS)[pos]                     # SEARCH WRONG ITEM: catalogue order, not the filtered list
    if pid not in PRODUCTS:
        cart["msg"] = "Unknown product."
        return with_cookie(RedirectResponse("/cart", 303), sid)
    cart["items"][pid] = cart["items"].get(pid, 0) + 1
    if (acct := account(sid, cart)):
        acct["saved"][pid] = cart["items"][pid]
    cart["msg"] = f"Added {PRODUCTS[pid][0]} to cart."
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/cart/update")
def update(request: Request, pid: str = Form(...), qty: int = Form(...)):
    sid, cart = cart_for(request)
    acct = account(sid, cart)
    name = PRODUCTS.get(pid, ("Item",))[0]
    if qty <= 0:
        cart["items"].pop(pid, None)
        # KETTLE RESURRECT: forgets acct["saved"]; the Remove button handles both.
        cart["msg"] = f"{name} removed from your basket."
    else:
        cart["items"][pid] = qty
        if acct:
            acct["saved"][pid] = qty
        cart["msg"] = "Cart updated."
    # BUG 1: discount was frozen as a fixed amount when the coupon was applied
    # and is NOT recalculated here.
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/cart/remove")                          # the Remove button: correct, deletes in both places
def remove(request: Request, pid: str = Form(...)):
    sid, cart = cart_for(request)
    cart["items"].pop(pid, None)
    if (acct := account(sid, cart)):
        acct["saved"].pop(pid, None)
    cart["msg"] = f"{PRODUCTS.get(pid, ('Item',))[0]} removed from your basket."
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/cart/remove-gift")
def remove_gift(request: Request, idx: int = Form(0)):
    sid, cart = cart_for(request)
    if 0 <= idx < len(cart["gift_cards"]):
        cart["gift_cards"].pop(idx)
    cart["msg"] = "Gift card removed from your basket."
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/cart/coupon")
def coupon(request: Request, code: str = Form(...)):
    sid, cart = cart_for(request)
    code = code.strip()
    if code in COUPONS:  # case-sensitive by design (see /help)
        cart["coupon"] = code
        cart["discount"] = round(subtotal(cart) * COUPONS[code], 2)  # frozen amount (BUG 1)
        cart["msg"] = f"Coupon {code} applied: 50% off."
    else:
        cart["msg"] = "Coupon not recognised. Codes are case-sensitive — see Help for current codes."
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/cart/delivery-method")
def delivery_method(request: Request, method: str = Form(...)):
    sid, cart = cart_for(request)
    if not cart["items"]:
        cart["msg"] = "Add an item to your basket before choosing delivery."
        return with_cookie(RedirectResponse("/cart", 303), sid)
    if method not in DELIVERY:
        method = "standard"
    cart["delivery_method"] = method
    # DELIVERY THRESHOLD: the fee is priced once, here, and stored. Adding or removing items later
    # never re-prices it. (Fix: drop delivery_fee and always use live_delivery_fee.)
    cart["delivery_fee"] = live_delivery_fee(cart, method)
    cart["msg"] = f"{DELIVERY[method][0]} selected."
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/cart/delivery")
def delivery(request: Request, when: str = Form(...)):
    sid, cart = cart_for(request)
    try:
        d = date.fromisoformat(when.strip())
    except ValueError:
        cart["msg"] = "Please enter the date as YYYY-MM-DD."
        return with_cookie(RedirectResponse("/cart", 303), sid)
    # BUG 2: "return by = same day next month" overflows on the 29th-31st and in December.
    return_by = date(d.year, d.month + 1, d.day)
    cart["delivery"], cart["return_by"] = d.isoformat(), return_by.isoformat()
    cart["msg"] = f"Delivery booked for {d.isoformat()}."
    return with_cookie(RedirectResponse("/cart", 303), sid)


def delivery_summary_line(cart: dict) -> str:
    if not cart["items"]:
        return ("<p class='row'><span>Delivery</span><span>none (gift cards are emailed)</span></p>"
                if cart["gift_cards"] else "")
    fee = shown_delivery_fee(cart)
    fee_s = "FREE" if fee == 0 else money(cart, fee)
    if cart["delivery_method"]:
        label = f"Delivery ({DELIVERY[cart['delivery_method']][0].split()[0]})"
    else:
        label = "Delivery: Standard (not yet chosen)"
    return f"<p class='row'><span>{label}:</span><span><b>{fee_s}</b></span></p>"


@app.get("/cart", response_class=HTMLResponse)
def view_cart(request: Request):
    sid, cart = cart_for(request)
    msg = flash(cart)
    rows = "".join(
        f"<tr><td><b>{PRODUCTS[p][0]}</b>"
        f"{' <span class=sale>SALE</span>' if p in SALE else ''}</td><td>{money(cart, PRODUCTS[p][1])}</td><td>"
        f"<form method='post' action='/cart/update' class='inline'><input type='hidden' name='pid' value='{p}'>"
        f"<label>Quantity <input name='qty' type='number' min='0' value='{q}' style='width:4.5rem' "
        f"aria-label='{PRODUCTS[p][0]} quantity'></label> "
        f"<button>Update {PRODUCTS[p][0]} quantity</button></form></td>"
        f"<td style='text-align:right'><form method='post' action='/cart/remove' class='inline'>"
        f"<input type='hidden' name='pid' value='{p}'><button class='linkish'>Remove {PRODUCTS[p][0]}</button>"
        f"</form></td></tr>"
        for p, q in cart["items"].items())
    rows += "".join(
        f"<tr><td><b>ShopCo Gift Card for {esc(g['to'])}</b></td><td>{money(cart, g['gbp'])}</td>"
        f"<td class='muted'>Sent by email</td><td style='text-align:right'>"
        f"<form method='post' action='/cart/remove-gift' class='inline'><input type='hidden' name='idx' value='{i}'>"
        f"<button class='linkish'>Remove gift card</button></form></td></tr>"
        for i, g in enumerate(cart["gift_cards"]))
    rows = rows or "<tr><td colspan=4>Your cart is empty.</td></tr>"

    # delivery method
    if cart["items"]:
        btns = "".join(
            f"<form method='post' action='/cart/delivery-method' class='inline'>"
            f"<input type='hidden' name='method' value='{m}'>"
            f"<button class='choose{' on' if cart['delivery_method'] == m else ''}'>"
            f"Choose {label} ({money(cart, fee)})</button></form> "
            for m, (label, fee) in DELIVERY.items())
        sel = (f"<div class='selected'>Selected: {DELIVERY[cart['delivery_method']][0]}</div>"
               if cart["delivery_method"] else "<p class='muted'>No delivery method chosen yet.</p>")
        dm = (f"<section class='box'><h2>Delivery method</h2>{btns}{sel}"
              f"<details><summary>Delivery information</summary><p>Free standard delivery on orders over "
              f"{money(cart, FREE_DELIVERY_OVER)}. See <a href='/help'>Help</a> for what counts towards it.</p>"
              f"</details></section>")
    else:
        dm = ""
    upsell = " ".join(add_form(p) for p in UPSELL)
    sub = subtotal(cart)
    total = basket_total(cart)
    if cart["items"]:
        elig = eligible_subtotal(cart)
        nudge = ("<p class='nudge'>🎉 You've unlocked free standard delivery!</p>" if elig >= FREE_DELIVERY_OVER
                 else f"<p class='nudge'>Spend {money(cart, FREE_DELIVERY_OVER - elig)} more on eligible items "
                      f"for free standard delivery.</p>")
    else:
        nudge = ""
    discount = (f"<p class='row'><span>Discount ({cart['coupon']}):</span><span>-{money(cart, cart['discount'])}</span></p>"
                if cart["discount"] else "")
    date_line = (f"<p>Delivery date: {cart['delivery']} · Return by: {cart['return_by']}</p>"
                 if cart["delivery"] else "")
    summary = f"""<aside class="summary"><h2>Order summary</h2>
<p class="row"><span>Subtotal:</span><span>{money(cart, sub)}</span></p>{discount}
{delivery_summary_line(cart)}{nudge}
<p class="total row"><span>Total:</span><span>{money(cart, total)}</span></p>
<form method="post" action="/checkout"><button class="primary">Checkout</button></form></aside>"""
    left = f"""<table><tr><th>Item</th><th>Price</th><th>Quantity</th><th></th></tr>{rows}</table>
{dm}
<section class="box"><h2>Popular add-ons</h2>{upsell}</section>
<section class="box"><h2>Coupon</h2><form method="post" action="/cart/coupon"><label>Coupon code <input name="code"></label> <button>Apply coupon</button></form></section>
<section class="box"><h3>Preferred delivery date (optional)</h3><form method="post" action="/cart/delivery"><label>Delivery date (YYYY-MM-DD) <input name="when" placeholder="2026-12-05"></label> <button>Book delivery</button></form>
{date_line}</section>"""
    body = f"<h1>Your cart</h1>{msg}<div class='cols'><div>{left}</div>{summary}</div>"
    return with_cookie(HTMLResponse(page("Cart", body, cart)), sid)


# ------------------------------------------------------------------ gift cards
def parse_amount(raw: str, region: str) -> float:      # i18n helper, used by the validator (correct)
    s = raw.strip().replace("£", "").replace("€", "").replace(" ", "").replace(" ", "")
    s = s.replace(".", "").replace(",", ".") if region == "FR" else s.replace(",", "")
    return float(s)


def legacy_price_from_input(raw: str) -> float:        # pre-i18n helper, still used by the cart line builder
    # GIFT CARD LOCALE: assumes en-GB, so every comma is a thousands separator: "50,00" -> 5000.0
    return float(raw.strip().replace("£", "").replace("€", "").replace(" ", "").replace(" ", "")
                 .replace(",", ""))


@app.get("/gift-card", response_class=HTMLResponse)
def gift_card_page(request: Request):
    sid, cart = cart_for(request)
    lo, hi = local_money(cart, GIFT_MIN), local_money(cart, GIFT_MAX)
    body = f"""<h1>Gift cards</h1>{flash(cart)}<p>Choose any amount from <b>{lo}</b> to <b>{hi}</b>. E-gift cards are sent by email (no delivery charge).</p>
<form method="post" action="/gift-card" style="max-width:560px">
 <p><label>Recipient name (optional)<br><input name="recipient" style="width:100%"></label></p>
 <p><label>Gift card amount<br><input name="amount" type="text" inputmode="decimal" style="font-size:1.4rem;width:10rem"></label></p>
 <p><label>Message (optional)<br><input name="message" style="width:100%"></label></p>
 <button class="primary">Add gift card to cart</button></form>"""
    return with_cookie(HTMLResponse(page("Gift cards", body, cart)), sid)


@app.post("/gift-card")
def add_gift_card(request: Request, amount: str = Form(""), recipient: str = Form(""), message: str = Form("")):
    sid, cart = cart_for(request)
    try:
        ok = GIFT_MIN <= parse_amount(amount, cart["region"]) <= GIFT_MAX
    except ValueError:
        ok = False
    if not ok:
        cart["msg"] = (f"Please enter an amount between {local_money(cart, GIFT_MIN)} "
                       f"and {local_money(cart, GIFT_MAX)}.")
        return with_cookie(RedirectResponse("/gift-card", 303), sid)
    local = legacy_price_from_input(amount)              # GIFT CARD LOCALE (should be the parse_amount value)
    fx = REGIONS[cart["region"]][2]
    cart["gift_cards"].append({"to": recipient.strip() or "you", "local": local, "message": message.strip(),
                               "currency": "EUR" if cart["region"] == "FR" else "GBP", "gbp": local / fx})
    cart["msg"] = "Gift card added to cart."
    return with_cookie(RedirectResponse("/cart", 303), sid)


# ------------------------------------------------------------------ account (demo sign-in)
@app.post("/signin")
def signin(request: Request):
    sid, cart = cart_for(request)
    acct = ACCOUNTS.setdefault(sid, {"name": "Alex", "saved": dict(SAVED_SEED)})   # per-browser seed
    cart["account"] = "alex"
    restored = [p for p in acct["saved"] if p not in cart["items"]]
    for p, q in acct["saved"].items():
        cart["items"].setdefault(p, q)
    for p, q in cart["items"].items():                  # guest items are now saved to the account too
        acct["saved"].setdefault(p, q)
    names = ", ".join(PRODUCTS[p][0] for p in restored)
    cart["msg"] = (f"Welcome back, Alex. We added {len(restored)} item{'s' if len(restored) != 1 else ''} "
                   f"from your saved basket: {names}." if restored else "Welcome back, Alex.")
    return with_cookie(RedirectResponse("/cart", 303), sid)


@app.post("/signout")
def signout(request: Request):
    sid, cart = cart_for(request)
    cart["account"] = None
    cart["msg"] = "Signed out."
    return with_cookie(RedirectResponse("/", 303), sid)


# ------------------------------------------------------------------ checkout -> review -> order
def summary_table(cart: dict) -> str:
    rows = "".join(f"<tr><td><b>{PRODUCTS[p][0]} × {q}</b></td><td>{money(cart, PRODUCTS[p][1] * q)}</td></tr>"
                   for p, q in cart["items"].items())
    rows += "".join(f"<tr><td><b>ShopCo Gift Card for {esc(g['to'])} × 1</b></td><td>{money(cart, g['gbp'])}</td></tr>"
                    for g in cart["gift_cards"])
    rows += f"<tr><td>Subtotal</td><td>{money(cart, subtotal(cart))}</td></tr>"
    if cart["discount"]:
        rows += f"<tr><td>Discount ({cart['coupon']})</td><td>-{money(cart, cart['discount'])}</td></tr>"
    if cart["items"]:
        fee = shown_delivery_fee(cart)
        method = DELIVERY[cart["delivery_method"] or "standard"][0]
        rows += f"<tr><td>Delivery ({method})</td><td>{'FREE' if fee == 0 else money(cart, fee)}</td></tr>"
    return f"<table style='max-width:640px'><tr><th>Item</th><th>Price</th></tr>{rows}</table>"


@app.post("/checkout", response_class=HTMLResponse)
def checkout(request: Request):
    sid, cart = cart_for(request)
    if (acct := account(sid, cart)):
        # "pick up items added on other devices" -- runs BEFORE the empty check
        for p, q in acct["saved"].items():
            cart["items"].setdefault(p, q)              # KETTLE RESURRECT surfaces: a qty-0 line is still saved
    if not cart["items"] and not cart["gift_cards"]:
        cart["msg"] = "Your cart is empty."
        return with_cookie(RedirectResponse("/cart", 303), sid)
    for g in cart["gift_cards"]:                        # gift-card issuer pre-check
        if not GIFT_MIN <= g["local"] <= GIFT_MAX:
            raise GiftCardIssueError(f"gift card amount outside allowed range, got {g['local']:.2f} {g['currency']}")
    total = basket_total(cart)
    if total < 0:
        raise ValueError(f"payment amount must be positive, got {total:.2f}")  # BUG 1 surfaces
    repriced = repriced_total(cart)
    if abs(total - repriced) > 0.005:                   # DELIVERY THRESHOLD surfaces
        raise OrderTotalMismatch(f"basket total does not match repriced order, "
                                 f"basket {total:.2f} vs repriced {repriced:.2f}")
    # CHARGE MISMATCH: the card payment (PaymentIntent) is created once per cart, on the first review
    # page, and never updated when the customer goes back and changes the basket or delivery.
    # (Fix: cart["intent_amount"] = total.)
    cart.setdefault("intent_amount", total)
    body = (f"<h1>Review your order</h1><p class='muted'>Step 2 of 2. Check your items, then place your order.</p>"
            f"{summary_table(cart)}<p class='total'>Total: {money(cart, total)}</p>"
            f"<form method='post' action='/order'><input type='hidden' name='reviewed_total' value='{total:.2f}'>"
            f"<button class='primary'>Place order</button></form>"
            f"<p><a href='/cart'>Back to cart</a></p>")
    return with_cookie(HTMLResponse(page("Review your order", body, cart)), sid)


@app.post("/order", response_class=HTMLResponse)
def place_order(request: Request, reviewed_total: str = Form("")):
    sid, cart = cart_for(request)
    if not cart["items"] and not cart["gift_cards"]:
        cart["msg"] = "Your cart is empty."
        return with_cookie(RedirectResponse("/cart", 303), sid)
    if reviewed_total and reviewed_total != f"{basket_total(cart):.2f}":   # out-of-date review page (browser back)
        cart["msg"] = "Your basket changed since you reviewed it. Please press Checkout to review your order again."
        return with_cookie(RedirectResponse("/cart", 303), sid)
    total = basket_total(cart)
    captured = cart.get("intent_amount", total)          # CHARGE MISMATCH: captures the stale intent
    if abs(captured - total) > 0.005:                    # the customer still sees "Total charged: <total>"
        log_background_error(request, "/webhooks/payment",
                             f"ChargeAmountMismatch: captured amount differs from order total, "
                             f"captured {captured:.2f} vs order {total:.2f}")
    order = uuid.uuid4().hex[:6].upper()
    lines = summary_table(cart)
    CARTS.pop(sid, None)
    if (acct := ACCOUNTS.get(sid)):
        acct["saved"].clear()
    return HTMLResponse(page("Order placed", f"<h1>Thanks! Order placed.</h1><p>Order <b>{order}</b> placed.</p>"
                                             f"{lines}<p class='total'>Total charged: {money(cart, total)}</p>"
                                             f"<p><a href='/'>Continue shopping</a></p>"))


# ------------------------------------------------------------------ help, logs, reset
@app.get("/help", response_class=HTMLResponse)
def help_page(request: Request):
    sid, cart = cart_for(request)
    body = """<h1>Help</h1>
<h3>Promo codes</h3><p>Current promo code: <b>SAVE50</b> (50% off your basket). Codes are case-sensitive.</p>
<h3>Delivery</h3>
<p>Standard delivery £4.99, <b>free on orders over £50</b>. Express delivery £9.99.</p>
<p><b>Sale items and gift cards don't count towards the £50 free-delivery threshold.</b></p>
<h3>Payments</h3>
<p>Your card is charged once, when you place your order, for <b>exactly the order total shown on your order confirmation</b>.</p>
<h3>Delivery dates</h3><p>Pick any date in the next 3 months. You can return items within one month of delivery.</p>
<h3>Gift cards</h3>
<p>Any amount from £5 to £500 (5 € to 500 € when shipping to France). E-gift cards are emailed, so there is no delivery charge.</p>
<h3>Your account</h3>
<p>When you're signed in, your basket is saved to your account and synced across your devices.</p>
<h3>Returns</h3>
<p>You can return items within one month of delivery.</p>"""
    return with_cookie(HTMLResponse(page("Help", body, cart)), sid)


@app.get("/logs")
def logs(since: float = 0.0, errors_only: bool = False, run: str | None = None):
    out = [e for e in LOGS if e["ts"] >= since and (not errors_only or (e["status"] or 0) >= 500)
           and (run is None or e.get("run") == run)]
    return JSONResponse(out)


@app.get("/reset")
def reset():
    CARTS.clear()
    ACCOUNTS.clear()
    LOGS.clear()
    return {"ok": True}
