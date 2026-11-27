from __future__ import annotations

import base64
import ctypes
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Iterator

import jwt
import pymysql
from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pymysql.cursors import DictCursor

ROOT = Path(__file__).resolve().parent
C_SOURCE = ROOT / "finance_engine.c"
C_LIBRARY = ROOT / "finance_engine.so"
MIGRATION_DIR = ROOT / "migrations"


def load_engine() -> ctypes.CDLL:
    """Compile and load the real C calculation library."""
    if not C_LIBRARY.exists() or C_LIBRARY.stat().st_mtime < C_SOURCE.stat().st_mtime:
        subprocess.run(
            ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-std=c11", "-fPIC", "-shared",
             str(C_SOURCE), "-o", str(C_LIBRARY), "-lm"],
            check=True, capture_output=True, text=True,
        )
    library = ctypes.CDLL(str(C_LIBRARY))
    library.finance_total.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_size_t]
    library.finance_total.restype = ctypes.c_double
    for name in ("finance_balance", "finance_savings", "finance_savings_percentage", "finance_budget_utilization"):
        function = getattr(library, name)
        function.argtypes = [ctypes.c_double, ctypes.c_double]
        function.restype = ctypes.c_double
    library.finance_yearly_projection.argtypes = [ctypes.c_double]
    library.finance_yearly_projection.restype = ctypes.c_double
    library.finance_is_discretionary.argtypes = [ctypes.c_char_p]
    library.finance_is_discretionary.restype = ctypes.c_int
    library.finance_review_unnecessary.argtypes = [ctypes.c_char_p, ctypes.c_double]
    library.finance_review_unnecessary.restype = ctypes.c_int
    library.finance_recommendation_code.argtypes = [ctypes.c_double, ctypes.c_double, ctypes.c_double]
    library.finance_recommendation_code.restype = ctypes.c_int
    return library


engine = load_engine()
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["JSON_SORT_KEYS"] = False
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

INCOME_CATEGORIES = {"Salary", "Freelance", "Business", "Investments", "Other"}
EXPENSE_CATEGORIES = {"Food", "Shopping", "Education", "Travel", "Bills", "Entertainment", "Health", "Housing", "Transport", "Other"}


def oauth_setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def require_platform_config() -> tuple[str, str, str, str]:
    values = (
        oauth_setting("DATABASE_URL"), oauth_setting("MANUS_JWT_SECRET"),
        oauth_setting("MANUS_PROJECT_ID"), oauth_setting("MANUS_OAUTH_API_URL"),
    )
    if not all(values):
        raise RuntimeError("Required platform authentication/database configuration is unavailable.")
    return values  # type: ignore[return-value]


def connect_db():
    dsn = oauth_setting("DATABASE_URL")
    if not dsn:
        raise RuntimeError("Durable database is not configured.")
    parsed = urllib.parse.urlparse(dsn)
    if parsed.scheme not in {"mysql", "mysql+pymysql"} or not parsed.hostname or not parsed.path.strip("/"):
        raise RuntimeError("DATABASE_URL must be a MySQL connection URL.")
    tls = ssl.create_default_context()
    tls.check_hostname = True
    return pymysql.connect(
        host=parsed.hostname,
        port=parsed.port or 3306,
        user=urllib.parse.unquote(parsed.username or ""),
        password=urllib.parse.unquote(parsed.password or ""),
        database=urllib.parse.unquote(parsed.path.lstrip("/")),
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
        connect_timeout=10,
        read_timeout=15,
        write_timeout=15,
        ssl=tls,
    )


@contextmanager
def db_connection() -> Iterator[Any]:
    connection = connect_db()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def migrate_database() -> None:
    """Apply committed, idempotent migrations once; never seed users with fake finances."""
    with db_connection() as db:
        with db.cursor() as cursor:
            cursor.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version VARCHAR(100) PRIMARY KEY, applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
            cursor.execute("SELECT version FROM schema_migrations WHERE version=%s", ("001_account_scoped_finances",))
            if cursor.fetchone():
                return
            migration = MIGRATION_DIR / "001_account_scoped_finances.sql"
            for statement in migration.read_text(encoding="utf-8").split(";"):
                sql = statement.strip()
                if sql:
                    cursor.execute(sql)
            cursor.execute("INSERT INTO schema_migrations(version) VALUES(%s)", ("001_account_scoped_finances",))


def current_month() -> str:
    return date.today().strftime("%Y-%m")


def valid_month(raw: str | None) -> str:
    month = raw or current_month()
    try:
        datetime.strptime(month, "%Y-%m")
    except (ValueError, TypeError) as exc:
        raise ValueError("Month must use YYYY-MM format.") from exc
    return month


def amount_list(rows: list[dict[str, Any]]) -> float:
    if not rows:
        return 0.0
    values = (ctypes.c_double * len(rows))(*(float(row["amount"]) for row in rows))
    return float(engine.finance_total(values, len(rows)))


def tx_dict(row: dict[str, Any]) -> dict[str, Any]:
    tx_date = row["happened_on"]
    return {
        "id": int(row["id"]), "kind": row["kind"], "amount": round(float(row["amount"]), 2),
        "category": row["category"], "description": row["description"],
        "date": tx_date.isoformat() if hasattr(tx_date, "isoformat") else str(tx_date),
    }


def monthly_rows(cursor: Any, user_id: str, month: str, kind: str | None = None) -> list[dict[str, Any]]:
    year, mon = (int(part) for part in month.split("-"))
    start = date(year, mon, 1)
    end = date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
    if kind:
        cursor.execute("SELECT id,kind,amount,category,description,happened_on FROM transactions WHERE user_id=%s AND happened_on >= %s AND happened_on < %s AND kind=%s ORDER BY happened_on DESC,id DESC", (user_id, start, end, kind))
    else:
        cursor.execute("SELECT id,kind,amount,category,description,happened_on FROM transactions WHERE user_id=%s AND happened_on >= %s AND happened_on < %s ORDER BY happened_on DESC,id DESC", (user_id, start, end))
    return list(cursor.fetchall())


def summary_for(user_id: str, month: str) -> dict[str, Any]:
    with db_connection() as db:
        with db.cursor() as cursor:
            rows = monthly_rows(cursor, user_id, month)
            income_rows = [row for row in rows if row["kind"] == "income"]
            expense_rows = [row for row in rows if row["kind"] == "expense"]
            income, expenses = amount_list(income_rows), amount_list(expense_rows)
            cursor.execute("SELECT amount FROM budgets WHERE user_id=%s AND month=%s", (user_id, month))
            budget_row = cursor.fetchone()
            budget = float(budget_row["amount"]) if budget_row else 0.0
            savings = float(engine.finance_savings(income, expenses))
            utilization = float(engine.finance_budget_utilization(expenses, budget))
            category_totals: dict[str, float] = {}
            for row in expense_rows:
                category_totals[row["category"]] = category_totals.get(row["category"], 0.0) + float(row["amount"])
            flagged = [row for row in expense_rows if engine.finance_is_discretionary(row["category"].encode("utf-8"))]
            review_candidates = [row for row in expense_rows if engine.finance_review_unnecessary(row["category"].encode("utf-8"), float(row["amount"]))]
            return {
                "month": month, "income": round(income, 2), "expenses": round(expenses, 2),
                "savings": round(savings, 2), "balance": round(float(engine.finance_balance(income, expenses)), 2),
                "savings_percentage": round(float(engine.finance_savings_percentage(income, expenses)), 1),
                "yearly_projection": round(float(engine.finance_yearly_projection(savings)), 2),
                "budget": round(budget, 2), "budget_remaining": round(budget - expenses, 2),
                "budget_utilization": round(utilization, 1), "over_budget": budget > 0 and expenses > budget,
                "category_totals": {key: round(value, 2) for key, value in sorted(category_totals.items(), key=lambda item: -item[1])},
                "transactions": [tx_dict(row) for row in rows],
                "discretionary": [tx_dict(row) for row in flagged],
                "review_candidates": [tx_dict(row) for row in review_candidates],
            }


def api_error(message: str, status: int):
    return jsonify({"error": message}), status


def decode_project_jwt(token: str) -> dict[str, Any]:
    secret = oauth_setting("MANUS_JWT_SECRET")
    project_id = oauth_setting("MANUS_PROJECT_ID")
    if not secret or not project_id:
        raise RuntimeError("Authentication service is unavailable.")
    claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp"]}, leeway=20)
    if claims.get("appId") != project_id:
        raise jwt.InvalidTokenError("Session belongs to a different project.")
    open_id = claims.get("openId")
    if not isinstance(open_id, str) or not open_id.strip() or len(open_id) > 191:
        raise jwt.InvalidTokenError("Session has no valid account identity.")
    return claims


def platform_post(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    api_base = oauth_setting("MANUS_OAUTH_API_URL").rstrip("/")
    if not api_base:
        raise RuntimeError("Authentication service is unavailable.")
    url = f"{api_base}/webdev.v1.WebDevAuthPublicService/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Could not verify your Manus account. Please retry sign-in.") from exc
    if not isinstance(result, dict) or result.get("error"):
        raise RuntimeError("Could not verify your Manus account. Please retry sign-in.")
    return result


def upsert_user(open_id: str, profile: dict[str, Any]) -> dict[str, str]:
    returned_open_id = profile.get("openId")
    if returned_open_id != open_id:
        raise RuntimeError("The authentication identity did not match the active session.")
    name = str(profile.get("name") or "Finwise member")[:160]
    email = str(profile.get("email") or "")[:320]
    with db_connection() as db:
        with db.cursor() as cursor:
            cursor.execute("INSERT INTO users(open_id,display_name,email) VALUES(%s,%s,%s) ON DUPLICATE KEY UPDATE display_name=VALUES(display_name),email=VALUES(email)", (open_id, name, email))
    return {"open_id": open_id, "name": name}


def authenticated_user() -> tuple[dict[str, str] | None, Any | None, str | None]:
    token = request.cookies.get("webdev_app_session")
    if not token:
        return None, None, "Sign in with your Manus account to continue."
    try:
        claims = decode_project_jwt(token)
        open_id = claims["openId"]
        with db_connection() as db:
            with db.cursor() as cursor:
                cursor.execute("SELECT open_id,display_name FROM users WHERE open_id=%s", (open_id,))
                user = cursor.fetchone()
        if user:
            return {"open_id": user["open_id"], "name": user["display_name"]}, claims, None
        # Preview/gateway sessions may arrive without an OAuth callback; sync the real identity once.
        profile = platform_post("GetUserInfoWithJwt", {"jwtToken": token, "projectId": oauth_setting("MANUS_PROJECT_ID")})
        user = upsert_user(open_id, profile)
        return user, claims, None
    except jwt.ExpiredSignatureError:
        return None, None, "Your session expired. Please sign in again."
    except (jwt.InvalidTokenError, RuntimeError):
        return None, None, "Your session could not be verified. Please sign in again."
    except Exception:
        app.logger.exception("Authenticated request failed")
        return None, None, "Secure data service is temporarily unavailable. Please retry."


def require_auth(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user, claims, error = authenticated_user()
        if error:
            return api_error(error, 401 if "sign in" in error.lower() or "session" in error.lower() else 503)
        g.finance_user = user
        g.finance_claims = claims
        return fn(*args, **kwargs)
    return wrapped


def csrf_token(open_id: str, today: date | None = None) -> str:
    secret = oauth_setting("MANUS_JWT_SECRET").encode("utf-8")
    day = (today or datetime.now(timezone.utc).date()).isoformat()
    signature = hmac.new(secret, f"finwise-csrf:{day}:{open_id}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{day}.{signature}"


def require_csrf(open_id: str) -> bool:
    supplied = request.headers.get("X-CSRF-Token", "")
    today = datetime.now(timezone.utc).date()
    return any(hmac.compare_digest(supplied, csrf_token(open_id, today - timedelta(days=offset))) for offset in (0, 1))


def require_csrf_response():
    if not require_csrf(g.finance_user["open_id"]):
        return api_error("Security check failed. Refresh the page and try again.", 403)
    return None


def validate_origin(origin: str) -> str:
    parsed = urllib.parse.urlparse(origin)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Sign-in must start from this secure website.")
    return f"https://{parsed.netloc}"


def get_state_serializer() -> URLSafeTimedSerializer:
    secret = oauth_setting("MANUS_JWT_SECRET")
    if not secret:
        raise RuntimeError("Authentication service is unavailable.")
    return URLSafeTimedSerializer(secret, salt="finwise-oauth-state-v1")


@app.get("/manus-routes.json")
def route_manifest():
    return send_from_directory(str(ROOT / "static"), "manus-routes.json")


@app.get("/")
def home():
    return send_from_directory(str(ROOT / "static"), "index.html")


@app.get("/api/health")
def health():
    try:
        if not oauth_setting("DATABASE_URL"):
            return jsonify({"ok": False, "error": "database_unavailable"}), 503
        with db_connection() as db:
            with db.cursor() as cursor:
                cursor.execute("SELECT 1 AS ok")
                cursor.fetchone()
        return jsonify({"ok": True, "engine": "C shared library", "database": "Managed MySQL", "authentication": "Manus account"})
    except Exception:
        app.logger.exception("Health check failed")
        return jsonify({"ok": False, "error": "database_unavailable"}), 503


@app.get("/api/auth/me")
def auth_me():
    user, _, error = authenticated_user()
    if error or user is None:
        return jsonify({"authenticated": False}), 200
    return jsonify({"authenticated": True, "user": {"name": user["name"]}, "csrf_token": csrf_token(user["open_id"])})


@app.post("/api/auth/start")
def auth_start():
    try:
        payload = request.get_json(silent=True) or {}
        origin = validate_origin(str(payload.get("origin", "")))
        request_origin = request.headers.get("Origin")
        if not request_origin or validate_origin(request_origin) != origin:
            return api_error("Sign-in origin could not be verified.", 403)
        project_id = oauth_setting("MANUS_PROJECT_ID")
        portal = oauth_setting("MANUS_OAUTH_PORTAL_URL").rstrip("/")
        if not project_id or not portal:
            return api_error("Manus sign-in is not configured yet.", 503)
        redirect_uri = f"{origin}/api/auth/callback"
        nonce = secrets.token_urlsafe(32)
        state_payload = {"redirectUri": redirect_uri, "nonce": nonce}
        state = base64.urlsafe_b64encode(json.dumps(state_payload, separators=(",", ":")).encode()).decode().rstrip("=")
        authorization_url = portal + "/app-auth?" + urllib.parse.urlencode({
            "appId": project_id, "redirectUri": redirect_uri, "state": state, "responseType": "code",
        })
        response = jsonify({"authorization_url": authorization_url})
        signed_state = get_state_serializer().dumps(state_payload)
        response.set_cookie("finwise_oauth_state", signed_state, max_age=300, httponly=True,
                            secure=True, samesite="None", path="/api/auth/callback")
        response.headers["Cache-Control"] = "no-store"
        return response
    except ValueError as exc:
        return api_error(str(exc), 400)
    except RuntimeError as exc:
        return api_error(str(exc), 503)


@app.get("/api/auth/callback")
def auth_callback():
    code, state, signed_state = request.args.get("code", ""), request.args.get("state", ""), request.cookies.get("finwise_oauth_state", "")
    if not code or not state or not signed_state:
        return redirect("/?login=failed", code=303)
    try:
        saved = get_state_serializer().loads(signed_state, max_age=300)
        padding = "=" * (-len(state) % 4)
        received = json.loads(base64.urlsafe_b64decode(state + padding))
        if not isinstance(received, dict) or not secrets.compare_digest(str(received.get("nonce", "")), str(saved.get("nonce", ""))) or received.get("redirectUri") != saved.get("redirectUri"):
            return redirect("/?login=failed", code=303)
        project_id = oauth_setting("MANUS_PROJECT_ID")
        redirect_uri = str(saved["redirectUri"])
        token_response = platform_post("ExchangeToken", {"clientId": project_id, "grantType": "authorization_code", "code": code, "redirectUri": redirect_uri})
        access_token = token_response.get("accessToken")
        if not isinstance(access_token, str) or len(access_token) > 12000:
            return redirect("/?login=failed", code=303)
        claims = decode_project_jwt(access_token)
        profile = platform_post("GetUserInfo", {"accessToken": access_token})
        user = upsert_user(claims["openId"], profile)
        max_age = max(60, min(int(claims["exp"] - datetime.now(timezone.utc).timestamp()), 30 * 24 * 60 * 60))
        response = redirect("/", code=303)
        response.set_cookie("webdev_app_session", access_token, max_age=max_age, httponly=True,
                            secure=True, samesite="None", path="/")
        response.delete_cookie("finwise_oauth_state", path="/api/auth/callback", secure=True, samesite="None")
        response.headers["Cache-Control"] = "no-store"
        return response
    except (BadSignature, SignatureExpired, ValueError, RuntimeError, jwt.InvalidTokenError, KeyError, TypeError):
        return redirect("/?login=failed", code=303)


@app.post("/api/auth/logout")
@require_auth
def auth_logout():
    blocked = require_csrf_response()
    if blocked:
        return blocked
    response = jsonify({"ok": True})
    response.delete_cookie("webdev_app_session", path="/", secure=True, httponly=True, samesite="None")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/summary")
@require_auth
def get_summary():
    try:
        return jsonify(summary_for(g.finance_user["open_id"], valid_month(request.args.get("month"))))
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception:
        app.logger.exception("Summary query failed")
        return api_error("Finance data is temporarily unavailable.", 503)


@app.get("/api/transactions")
@require_auth
def list_transactions():
    try:
        month = valid_month(request.args.get("month"))
        kind = request.args.get("kind")
        if kind not in (None, "income", "expense"):
            raise ValueError("Kind must be income or expense.")
        with db_connection() as db:
            with db.cursor() as cursor:
                return jsonify({"transactions": [tx_dict(row) for row in monthly_rows(cursor, g.finance_user["open_id"], month, kind)]})
    except ValueError as exc:
        return api_error(str(exc), 400)


def validate_transaction(payload: Any, kind: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Please send a valid transaction.")
    try:
        amount = float(payload.get("amount", ""))
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid amount.") from exc
    if not (0.01 <= amount <= 1_000_000_000):
        raise ValueError("Amount must be between 0.01 and 1,000,000,000.")
    category = str(payload.get("category", "")).strip()
    choices = INCOME_CATEGORIES if kind == "income" else EXPENSE_CATEGORIES
    if category not in choices:
        raise ValueError("Choose a valid category.")
    description = str(payload.get("description", "")).strip()[:120]
    happened_on = str(payload.get("date", ""))
    try:
        datetime.strptime(happened_on, "%Y-%m-%d")
    except (ValueError, TypeError) as exc:
        raise ValueError("Choose a valid date.") from exc
    return {"kind": kind, "amount": round(amount, 2), "category": category, "description": description, "date": happened_on}


@app.post("/api/transactions")
@require_auth
def create_transaction():
    blocked = require_csrf_response()
    if blocked:
        return blocked
    try:
        payload = request.get_json(silent=True) or {}
        kind = payload.get("kind")
        if kind not in ("income", "expense"):
            raise ValueError("Kind must be income or expense.")
        tx = validate_transaction(payload, kind)
        with db_connection() as db:
            with db.cursor() as cursor:
                cursor.execute("INSERT INTO transactions(user_id,kind,amount,category,description,happened_on) VALUES(%s,%s,%s,%s,%s,%s)", (g.finance_user["open_id"], tx["kind"], tx["amount"], tx["category"], tx["description"], tx["date"]))
                tx_id = cursor.lastrowid
                cursor.execute("SELECT id,kind,amount,category,description,happened_on FROM transactions WHERE user_id=%s AND id=%s", (g.finance_user["open_id"], tx_id))
                row = cursor.fetchone()
        return jsonify({"transaction": tx_dict(row)}), 201
    except ValueError as exc:
        return api_error(str(exc), 400)


@app.put("/api/transactions/<int:tx_id>")
@require_auth
def update_transaction(tx_id: int):
    blocked = require_csrf_response()
    if blocked:
        return blocked
    try:
        payload = request.get_json(silent=True) or {}
        kind = payload.get("kind")
        if kind not in ("income", "expense"):
            raise ValueError("Kind must be income or expense.")
        tx = validate_transaction(payload, kind)
        with db_connection() as db:
            with db.cursor() as cursor:
                cursor.execute("SELECT id FROM transactions WHERE user_id=%s AND id=%s", (g.finance_user["open_id"], tx_id))
                if not cursor.fetchone():
                    return api_error("Transaction not found.", 404)
                cursor.execute("UPDATE transactions SET kind=%s,amount=%s,category=%s,description=%s,happened_on=%s WHERE user_id=%s AND id=%s", (tx["kind"], tx["amount"], tx["category"], tx["description"], tx["date"], g.finance_user["open_id"], tx_id))
                cursor.execute("SELECT id,kind,amount,category,description,happened_on FROM transactions WHERE user_id=%s AND id=%s", (g.finance_user["open_id"], tx_id))
                row = cursor.fetchone()
        return jsonify({"transaction": tx_dict(row)})
    except ValueError as exc:
        return api_error(str(exc), 400)


@app.delete("/api/transactions/<int:tx_id>")
@require_auth
def delete_transaction(tx_id: int):
    blocked = require_csrf_response()
    if blocked:
        return blocked
    with db_connection() as db:
        with db.cursor() as cursor:
            cursor.execute("DELETE FROM transactions WHERE user_id=%s AND id=%s", (g.finance_user["open_id"], tx_id))
            if cursor.rowcount == 0:
                return api_error("Transaction not found.", 404)
    return jsonify({"ok": True})


@app.put("/api/budget")
@require_auth
def set_budget():
    blocked = require_csrf_response()
    if blocked:
        return blocked
    payload = request.get_json(silent=True) or {}
    try:
        month = valid_month(payload.get("month"))
        amount = float(payload.get("amount", ""))
        if not (0 <= amount <= 1_000_000_000):
            raise ValueError("Budget must be between 0 and 1,000,000,000.")
    except (TypeError, ValueError) as exc:
        return api_error(str(exc) or "Enter a valid budget.", 400)
    with db_connection() as db:
        with db.cursor() as cursor:
            cursor.execute("INSERT INTO budgets(user_id,month,amount) VALUES(%s,%s,%s) ON DUPLICATE KEY UPDATE amount=VALUES(amount),updated_at=CURRENT_TIMESTAMP", (g.finance_user["open_id"], month, amount))
    return jsonify(summary_for(g.finance_user["open_id"], month))


@app.get("/api/advice")
@require_auth
def advice():
    try:
        summary = summary_for(g.finance_user["open_id"], valid_month(request.args.get("month")))
    except ValueError as exc:
        return api_error(str(exc), 400)
    code = int(engine.finance_recommendation_code(summary["income"], summary["expenses"], summary["budget"]))
    messages = {
        0: ("Your plan is in a healthy place", "Your current spending is within a sustainable range. Keep your savings habit consistent and review your plan as priorities change."),
        1: ("Spending is higher than income", "This month’s outgoings exceed income. Pause optional purchases and review recurring costs first; avoid using credit to bridge a recurring gap."),
        2: ("Give savings a little more room", "Your savings rate is below 20%. Try moving a small amount to savings on payday, then review flexible categories such as shopping, travel and entertainment."),
        3: ("You’ve reached your budget limit", "Spending has met or exceeded your planned budget. Check category totals and consider setting a lower flexible-spend cap for the rest of the month."),
    }
    title, message = messages[code]
    top_category = next(iter(summary["category_totals"]), None)
    tips = [message]
    if top_category and summary["category_totals"][top_category] > 0:
        tips.append(f"{top_category} is your largest expense category at ${summary['category_totals'][top_category]:,.2f}. A small reduction there may have the biggest impact.")
    tips.append(f"At this pace, your simple 12-month savings projection is ${summary['yearly_projection']:,.2f}. This estimate does not include interest or changing circumstances.")
    if summary["review_candidates"]:
        tips.append(f"We flagged {len(summary['review_candidates'])} higher-value flexible purchase(s) as possible unnecessary spend to review. This rule uses category and amount thresholds only; it cannot know whether a purchase was necessary.")
    return jsonify({"title": title, "message": message, "recommendations": tips, "signal": code,
                    "discretionary_count": len(summary["discretionary"]), "disclaimer": "Educational guidance only; not financial, tax or investment advice."})


@app.get("/api/report.csv")
@require_auth
def report_csv():
    try:
        month = valid_month(request.args.get("month"))
        summary = summary_for(g.finance_user["open_id"], month)
    except ValueError as exc:
        return api_error(str(exc), 400)
    output = io.StringIO()
    writer = csv.writer(output)

    def safe_text_cell(value: str) -> str:
        text = str(value or "")
        if text.lstrip(" \t\r\n\v\f")[:1] in ("=", "+", "-", "@"):
            return "'" + text
        return text

    writer.writerow(["Personal Finance Advisor Bot — Monthly report", month])
    writer.writerow(["Income", summary["income"]])
    writer.writerow(["Expenses", summary["expenses"]])
    writer.writerow(["Savings", summary["savings"]])
    writer.writerow(["Savings percentage", summary["savings_percentage"]])
    writer.writerow([])
    writer.writerow(["Date", "Type", "Category", "Description", "Amount"])
    for tx in summary["transactions"]:
        writer.writerow([tx["date"], tx["kind"].title(), safe_text_cell(tx["category"]), safe_text_cell(tx["description"]), tx["amount"]])
    response = Response("\ufeff" + output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=finwise-{month}.csv", "Cache-Control": "private, no-store"})
    return response


@app.after_request
def no_sensitive_caching(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Cookie"
    return response


if oauth_setting("DATABASE_URL"):
    migrate_database()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3000")), debug=False)
