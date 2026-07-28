from fastapi import FastAPI, UploadFile, File, Header, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
import gspread
from google.oauth2.service_account import Credentials
import cloudinary
import cloudinary.uploader
from PIL import Image
import io
import os
import json
import re
import base64
import requests
import time
import hmac
import hashlib
import secrets
from threading import Lock
from datetime import datetime, timezone

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

SCOPES = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
SHEET_URL = "https://docs.google.com/spreadsheets/d/1F8wYC4Q9r_kIgkFZMzrOWueVLYVaky60Vf7cfsjbs1M"

cloudinary.config(
    cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"],
    api_key=os.environ["CLOUDINARY_API_KEY"],
    api_secret=os.environ["CLOUDINARY_API_SECRET"]
)

COLS = ["id", "name", "price", "country", "material", "year", "images", "comments"]
CHANGE_COLS = ["timestamp", "coin_id", "coin_name", "action", "field", "old_value", "new_value"]
DEFAULT_ADMIN_PASSWORD_HASH = "40cc4ce4106db2584e6b7f1b756e22c934f257c51f45d0a7eac74d4c3725677a"
CACHE_TTL_SECONDS = 60
_coins_cache = {"data": None, "expires_at": 0}
_cache_lock = Lock()

def invalidate_coins_cache():
    with _cache_lock:
        _coins_cache["data"] = None
        _coins_cache["expires_at"] = 0

def get_sheet():
    info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT"])
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_url(SHEET_URL).worksheet("coins")

def get_book():
    info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT"])
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return gspread.authorize(creds).open_by_url(SHEET_URL)

def get_changes_sheet():
    book = get_book()
    try:
        return book.worksheet("changes")
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(title="changes", rows=1000, cols=len(CHANGE_COLS))
        ws.append_row(CHANGE_COLS)
        return ws

def log_change(coin_id, coin_name, action, field="", old_value="", new_value=""):
    get_changes_sheet().append_row([
        datetime.now(timezone.utc).isoformat(),
        str(coin_id),
        str(coin_name or ""),
        action,
        field,
        str(old_value or ""),
        str(new_value or ""),
    ])

def admin_secret():
    return os.environ.get("ADMIN_PASSWORD") or DEFAULT_ADMIN_PASSWORD_HASH

def valid_admin_password(supplied):
    configured = os.environ.get("ADMIN_PASSWORD")
    if configured:
        return hmac.compare_digest(str(supplied), configured)
    supplied_hash = hashlib.sha256(str(supplied).encode()).hexdigest()
    return hmac.compare_digest(supplied_hash, DEFAULT_ADMIN_PASSWORD_HASH)

def create_admin_token():
    expires = int(time.time()) + (60 * 60 * 24 * 7)
    nonce = secrets.token_urlsafe(12)
    payload = f"{expires}.{nonce}"
    signature = hmac.new(admin_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"

def require_admin(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Admin login required")
    token = authorization[7:]
    try:
        expires, nonce, signature = token.split(".", 2)
        payload = f"{expires}.{nonce}"
        expected = hmac.new(admin_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
        if int(expires) < int(time.time()) or not hmac.compare_digest(signature, expected):
            raise ValueError
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Invalid or expired admin session")
    return True

def parse_comments(value):
    if not value:
        return []
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []

@app.post("/auth/login")
def admin_login(data: dict):
    supplied = str(data.get("password", ""))
    if not valid_admin_password(supplied):
        raise HTTPException(status_code=401, detail="Wrong password")
    return {"token": create_admin_token()}

@app.get("/auth/me")
def admin_me(authorization: str = Header(default="")):
    require_admin(authorization)
    return {"admin": True}

@app.get("/coins")
def get_coins():
    now = time.time()
    with _cache_lock:
        if _coins_cache["data"] is not None and now < _coins_cache["expires_at"]:
            return _coins_cache["data"]

    records = get_sheet().get_all_records()
    with _cache_lock:
        _coins_cache["data"] = records
        _coins_cache["expires_at"] = now + CACHE_TTL_SECONDS
    return records

@app.post("/coins")
def add_coin(data: dict, authorization: str = Header(default="")):
    require_admin(authorization)
    ws = get_sheet()
    rows = ws.get_all_records()
    if not rows:
        ws.append_row(COLS)
    ws.append_row([data.get(c, "") for c in COLS])
    invalidate_coins_cache()
    return {"ok": True}

@app.put("/coins/{coin_id}")
def update_coin(coin_id: str, data: dict, authorization: str = Header(default="")):
    require_admin(authorization)
    ws = get_sheet()
    records = ws.get_all_records()
    for i, row in enumerate(records):
        if str(row["id"]) == coin_id:
            for j, col in enumerate(COLS):
                if col in data:
                    ws.update_cell(i + 2, j + 1, data[col])
            invalidate_coins_cache()
            return {"ok": True}
    return {"ok": False}

@app.delete("/coins/{coin_id}")
def delete_coin(coin_id: str, authorization: str = Header(default="")):
    require_admin(authorization)
    ws = get_sheet()
    records = ws.get_all_records()
    for i, row in enumerate(records):
        if str(row["id"]) == coin_id:
            ws.delete_rows(i + 2)
            invalidate_coins_cache()
            return {"ok": True}
    return {"ok": False}

@app.patch("/coins/{coin_id}/public")
def public_update_coin(coin_id: str, data: dict, background_tasks: BackgroundTasks):
    allowed = {k: str(data.get(k, "")).strip() for k in ("name", "price") if k in data}
    if not allowed:
        raise HTTPException(status_code=400, detail="Only name and price can be updated")
    if "name" in allowed and not allowed["name"]:
        raise HTTPException(status_code=400, detail="Name cannot be empty")
    if "price" in allowed:
        try:
            if float(allowed["price"]) < 0:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid price")
    ws = get_sheet()
    records = ws.get_all_records()
    for i, row in enumerate(records):
        if str(row["id"]) == coin_id:
            for field, value in allowed.items():
                if str(row.get(field, "")) != value:
                    ws.update_cell(i + 2, COLS.index(field) + 1, value)
                    background_tasks.add_task(
                        log_change, coin_id, row.get("name"), "public_update",
                        field, row.get(field), value
                    )
            invalidate_coins_cache()
            return {"ok": True}
    raise HTTPException(status_code=404, detail="Coin not found")

@app.post("/coins/{coin_id}/comments")
def add_comment(coin_id: str, data: dict, background_tasks: BackgroundTasks):
    text = str(data.get("text", "")).strip()
    if not text or len(text) > 500:
        raise HTTPException(status_code=400, detail="Comment must be 1-500 characters")
    ws = get_sheet()
    records = ws.get_all_records()
    for i, row in enumerate(records):
        if str(row["id"]) == coin_id:
            comments = parse_comments(row.get("comments"))
            comment = {
                "id": secrets.token_urlsafe(8),
                "text": text,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            comments.append(comment)
            ws.update_cell(i + 2, COLS.index("comments") + 1, json.dumps(comments, ensure_ascii=False))
            background_tasks.add_task(
                log_change, coin_id, row.get("name"), "comment_added",
                "comments", "", text
            )
            invalidate_coins_cache()
            return {"ok": True, "comment": comment}
    raise HTTPException(status_code=404, detail="Coin not found")

@app.delete("/coins/{coin_id}/comments/{comment_id}")
def delete_comment(coin_id: str, comment_id: str, authorization: str = Header(default="")):
    require_admin(authorization)
    ws = get_sheet()
    records = ws.get_all_records()
    for i, row in enumerate(records):
        if str(row["id"]) == coin_id:
            comments = parse_comments(row.get("comments"))
            updated = [c for c in comments if str(c.get("id")) != comment_id]
            ws.update_cell(i + 2, COLS.index("comments") + 1, json.dumps(updated, ensure_ascii=False))
            invalidate_coins_cache()
            return {"ok": True}
    raise HTTPException(status_code=404, detail="Coin not found")

@app.get("/changes")
def get_changes(authorization: str = Header(default="")):
    require_admin(authorization)
    rows = get_changes_sheet().get_all_records()
    return list(reversed(rows[-200:]))

NUMISTA_API = "https://api.numista.com/v3"
GRADE_ORDER = ["g", "vg", "f", "vf", "xf", "au", "unc"]

def numista_get(path, api_key, params=None):
    try:
        response = requests.get(
            f"{NUMISTA_API}{path}",
            headers={"Numista-API-Key": api_key, "Accept": "application/json"},
            params=params or {},
            timeout=15,
        )
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Numista is temporarily unavailable")
    if response.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid Numista API key")
    if response.status_code == 429:
        raise HTTPException(status_code=429, detail="Numista monthly quota reached")
    if not response.ok:
        raise HTTPException(status_code=502, detail="Numista lookup failed")
    return response.json()

def as_items(payload):
    if isinstance(payload, list):
        return payload
    for key in ("types", "issues", "results"):
        if isinstance(payload.get(key), list):
            return payload[key]
    return []

def year_value(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    match = re.search(r"(?<!\d)(1[5-9]\d{2}|20\d{2})(?!\d)", str(value or ""))
    return int(match.group()) if match else None

@app.post("/numista/estimate")
def numista_estimate(
    data: dict,
    authorization: str = Header(default=""),
    x_numista_key: str = Header(default=""),
):
    require_admin(authorization)
    api_key = x_numista_key.strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="Numista API key required")

    name = str(data.get("name", "")).strip()
    country = str(data.get("country", "")).strip()
    wanted_year = year_value(data.get("year"))
    grade = str(data.get("grade", "vf")).lower()
    if grade not in GRADE_ORDER:
        grade = "vf"
    if not name:
        raise HTTPException(status_code=400, detail="Coin name required")

    search = numista_get("/types", api_key, {"q": f"{name} {wanted_year or ''}".strip(), "lang": "en"})
    types = as_items(search)
    if not types:
        search = numista_get("/types", api_key, {"q": name, "lang": "en"})
        types = as_items(search)
    if not types:
        raise HTTPException(status_code=404, detail="No matching coin found on Numista")

    def type_score(item):
        title = str(item.get("title") or item.get("name") or "").lower()
        tokens = [t for t in re.split(r"\W+", name.lower()) if len(t) > 1]
        return sum(2 for token in tokens if token in title)

    ranked_types = sorted(types[:20], key=type_score, reverse=True)
    coin_type = None
    issue = None
    type_id = None
    for candidate in ranked_types[:8]:
        candidate_id = candidate.get("id")
        if not candidate_id:
            continue
        issues = as_items(numista_get(f"/types/{candidate_id}/issues", api_key, {"lang": "en"}))
        if wanted_year:
            matched = next((row for row in issues if year_value(row) == wanted_year), None)
        else:
            matched = issues[0] if len(issues) == 1 else None
        if matched:
            coin_type, issue, type_id = candidate, matched, candidate_id
            break
    if not issue or not issue.get("id"):
        raise HTTPException(status_code=404, detail="Coin found, but the exact year was not found")

    price_data = numista_get(
        f"/types/{type_id}/issues/{issue['id']}/prices",
        api_key,
        {"currency": "ILS", "lang": "en"},
    )
    raw_prices = price_data.get("prices", [])
    prices = {
        str(row.get("grade", "")).lower(): float(row["price"])
        for row in raw_prices
        if row.get("grade") and row.get("price") is not None
    }
    if not prices:
        raise HTTPException(status_code=404, detail="Numista has no price data for this coin")

    selected = prices.get(grade)
    if selected is None:
        selected_grade = min(
            prices,
            key=lambda candidate: abs(GRADE_ORDER.index(candidate) - GRADE_ORDER.index(grade))
            if candidate in GRADE_ORDER else 99,
        )
        selected = prices[selected_grade]
    else:
        selected_grade = grade
    ordered = [prices[g] for g in GRADE_ORDER if g in prices]
    return {
        "type_id": type_id,
        "issue_id": issue["id"],
        "title": coin_type.get("title") or coin_type.get("name") or name,
        "year": issue.get("gregorian_year") or issue.get("year") or wanted_year,
        "grade": selected_grade,
        "price": round(selected, 2),
        "min_price": round(min(ordered), 2),
        "max_price": round(max(ordered), 2),
        "prices": prices,
        "source_url": f"https://en.numista.com/catalogue/pieces{type_id}.html",
    }

@app.post("/upload")
async def upload_image(file: UploadFile = File(...), authorization: str = Header(default="")):
    require_admin(authorization)
    data = await file.read()
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    s = min(w, h)
    img = img.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2))
    img = img.resize((800, 800), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=85)
    res = cloudinary.uploader.upload(buf.getvalue(), format="webp")
    return {"url": res["secure_url"]}

@app.post("/identify")
async def identify(front: UploadFile = File(...), back: UploadFile = File(None), authorization: str = Header(default="")):
    require_admin(authorization)
    def compress(f):
        img = Image.open(io.BytesIO(f)).convert("RGB")
        img.thumbnail((600, 600), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=75)
        return base64.b64encode(buf.getvalue()).decode()

    front_b64 = compress(await front.read())
    content = [
        {"type": "text", "text": """You are a coin expert. Identify the coin and return JSON only:
{"name":"coin name in English, including denomination","country":"country in Hebrew","year":"year","material":"כסף/זהב/נחושת/ניקל/ברונזה/אלומיניום/מתכת מעורבת","price":"fallback estimated ILS value as number only","grade":"one of g/vg/f/vf/xf/au/unc based only on visible condition","grade_confidence":"low/medium/high"}"""},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{front_b64}"}}
    ]
    if back:
        back_b64 = compress(await back.read())
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{back_b64}"}})

    res = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {os.environ['OPENROUTER_KEY']}",
            "Content-Type": "application/json"
        },
        json={"model": "openrouter/auto", "messages": [{"role": "user", "content": content}]},
        timeout=30
    )
    result = res.json()
    if "error" in result:
        return {"error": result["error"]["message"]}
    text = result["choices"][0]["message"]["content"].strip()
    text = re.sub(r'```json|```', '', text).strip()
    match = re.search(r'\{.*\}', text, re.DOTALL)
    if match:
        return json.loads(match.group())
    return json.loads(text)
