"""
Railways & Bus Booking System - Flask Backend
Uses Python's built-in sqlite3 with explicit transactional locking for seat bookings.
"""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import string
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# Environment Loader (.env)
# ---------------------------------------------------------------------------
def _load_dotenv(env_path: str) -> None:
    """Load key=value pairs from .env into os.environ without overwriting existing vars."""
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Paths & Application Setup
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
_load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

DB_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", "database"))
DB_PATH = os.path.join(DB_DIR, "booking_system.db")
FRONTEND_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", "frontend"))

os.makedirs(DB_DIR, exist_ok=True)

app = Flask(__name__, static_folder=FRONTEND_DIR, static_url_path="")
CORS(app)

SEAT_COUNT = 20
PNR_ALPHABET = string.ascii_uppercase + string.digits
PNR_LENGTH = 8
VALID_TRANSPORT_TYPES = {"Train"}
VALID_ROLES = {"Passenger", "Admin"}
VALID_GENDERS = {"Male", "Female", "Other"}
ALL_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ALL_DAYS_STR = ",".join(ALL_DAYS)
STATION_CODES = {
    "bengaluru": "SBC",
    "mysuru": "MYS",
    "belagavi": "BGM",
    "shivamogga": "SMET",
    "tumakuru": "TK",
    "davanagere": "DVG",
    "hubballi": "UBL",
    "mangaluru": "MAJN",
    "chennai": "MAS",
    "hyderabad": "HYB",
    "mumbai": "CSMT",
    "delhi": "NDLS",
}


def _resolve_station_code(station_name: str, explicit_code: str = "") -> str:
    """Return explicit uppercase IRCTC-style station code or resolve from known stations."""
    cleaned = explicit_code.strip().upper()
    if cleaned:
        return cleaned[:5]
    return STATION_CODES.get(station_name.strip().lower(), station_name.strip()[:3].upper())


def _normalize_running_days(raw_days: Any) -> Optional[str]:
    """Normalize a list or comma-separated string of weekday abbreviations (Mon..Sun)."""
    if raw_days is None or raw_days == "":
        return ALL_DAYS_STR
    if isinstance(raw_days, list):
        tokens = [str(d).strip().capitalize()[:3] for d in raw_days if str(d).strip()]
    else:
        tokens = [d.strip().capitalize()[:3] for d in str(raw_days).split(",") if d.strip()]
    valid_set = {d for d in tokens if d in ALL_DAYS}
    if not valid_set:
        return None
    return ",".join(d for d in ALL_DAYS if d in valid_set)


def _route_runs_on_date(running_days: str, travel_date_iso: str) -> bool:
    """Return True if the route operates on the weekday of travel_date_iso."""
    day_abbr = datetime.strptime(travel_date_iso, "%Y-%m-%d").strftime("%a")
    allowed = {d.strip() for d in (running_days or ALL_DAYS_STR).split(",") if d.strip()}
    return day_abbr in allowed


# ---------------------------------------------------------------------------
# Database Helpers
# ---------------------------------------------------------------------------
def get_db_connection() -> sqlite3.Connection:
    """
    Open a SQLite connection in autocommit mode (isolation_level=None) so
    BEGIN EXCLUSIVE / BEGIN IMMEDIATE / COMMIT / ROLLBACK are managed explicitly
    without conflicting with sqlite3's implicit transaction handling.
    """
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _generate_unique_pnr(cursor: sqlite3.Cursor) -> str:
    """Generate a unique 8-character uppercase alphanumeric PNR inside an active transaction."""
    for _ in range(20):
        candidate = "".join(secrets.choice(PNR_ALPHABET) for _ in range(PNR_LENGTH))
        existing = cursor.execute(
            "SELECT 1 FROM bookings WHERE pnr_number = ?",
            (candidate,),
        ).fetchone()
        if existing is None:
            return candidate
    raise RuntimeError("Failed to generate a unique PNR number")


def _create_seats_for_route(cursor: sqlite3.Cursor, route_id: int) -> None:
    """Insert seats S1 through S20 with is_booked = 0 for a route."""
    seat_rows = [(route_id, f"S{i}", 0) for i in range(1, SEAT_COUNT + 1)]
    cursor.executemany(
        "INSERT INTO seats (route_id, seat_number, is_booked) VALUES (?, ?, ?)",
        seat_rows,
    )


def init_db() -> None:
    """Create schema tables if missing and seed initial data on first run."""
    with closing(get_db_connection()) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN EXCLUSIVE")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('Passenger', 'Admin'))
                )
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS routes (
                    route_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transport_type TEXT NOT NULL CHECK(transport_type IN ('Train', 'Bus')),
                    source TEXT NOT NULL,
                    source_code TEXT NOT NULL DEFAULT '',
                    destination TEXT NOT NULL,
                    destination_code TEXT NOT NULL DEFAULT '',
                    departure_time TEXT NOT NULL,
                    fare REAL NOT NULL,
                    running_days TEXT NOT NULL DEFAULT 'Mon,Tue,Wed,Thu,Fri,Sat,Sun'
                )
                """
            )

            existing_route_cols = {
                row["name"] for row in cursor.execute("PRAGMA table_info(routes)").fetchall()
            }
            for col_name, col_def in {
                "source_code": "TEXT NOT NULL DEFAULT ''",
                "destination_code": "TEXT NOT NULL DEFAULT ''",
                "running_days": "TEXT NOT NULL DEFAULT 'Mon,Tue,Wed,Thu,Fri,Sat,Sun'",
            }.items():
                if col_name not in existing_route_cols:
                    cursor.execute(f"ALTER TABLE routes ADD COLUMN {col_name} {col_def}")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS seats (
                    seat_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    route_id INTEGER NOT NULL,
                    seat_number TEXT NOT NULL,
                    is_booked INTEGER NOT NULL DEFAULT 0 CHECK(is_booked IN (0, 1)),
                    UNIQUE(route_id, seat_number),
                    FOREIGN KEY (route_id) REFERENCES routes(route_id) ON DELETE CASCADE
                )
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS bookings (
                    booking_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pnr_number TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL,
                    route_id INTEGER NOT NULL,
                    seat_number TEXT NOT NULL,
                    travel_date TEXT NOT NULL DEFAULT '',
                    passenger_name TEXT NOT NULL DEFAULT '',
                    passenger_age INTEGER,
                    passenger_gender TEXT,
                    passenger_phone TEXT,
                    status TEXT NOT NULL CHECK(status IN ('Confirmed', 'Cancelled')),
                    FOREIGN KEY (user_id) REFERENCES users(user_id),
                    FOREIGN KEY (route_id) REFERENCES routes(route_id)
                )
                """
            )

            existing_booking_cols = {
                row["name"] for row in cursor.execute("PRAGMA table_info(bookings)").fetchall()
            }
            migration_columns = {
                "travel_date": "TEXT NOT NULL DEFAULT ''",
                "passenger_name": "TEXT NOT NULL DEFAULT ''",
                "passenger_age": "INTEGER",
                "passenger_gender": "TEXT",
                "passenger_phone": "TEXT",
                "payment_status": "TEXT NOT NULL DEFAULT 'PENDING'",
                "payment_id": "TEXT NOT NULL DEFAULT ''",
                "payment_amount": "REAL NOT NULL DEFAULT 0",
                "payment_utr": "TEXT NOT NULL DEFAULT ''",
                "upi_intent": "TEXT NOT NULL DEFAULT ''",
                "checkout_url": "TEXT NOT NULL DEFAULT ''",
                "paid_at": "TEXT NOT NULL DEFAULT ''",
                "payment_expires_at": "TEXT NOT NULL DEFAULT ''",
            }
            for col_name, col_def in migration_columns.items():
                if col_name not in existing_booking_cols:
                    cursor.execute(f"ALTER TABLE bookings ADD COLUMN {col_name} {col_def}")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS payment_webhook_events (
                    delivery_id TEXT PRIMARY KEY,
                    payment_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    amount_paise INTEGER NOT NULL DEFAULT 0,
                    utr TEXT NOT NULL DEFAULT '',
                    received_at TEXT NOT NULL
                )
                """
            )

            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_seats_route_seat ON seats(route_id, seat_number)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_bookings_pnr ON bookings(pnr_number)"
            )
            cursor.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_bookings_unique_active_seat
                ON bookings(route_id, seat_number, travel_date)
                WHERE status = 'Confirmed' AND travel_date != ''
                """
            )

            # Seed initial accounts if users table is empty
            user_count = cursor.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
            if user_count == 0:
                cursor.execute(
                    "INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)",
                    (
                        "Admin",
                        "admin@vtu.edu",
                        generate_password_hash("admin123"),
                        "Admin",
                    ),
                )
                cursor.execute(
                    "INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)",
                    (
                        "Student",
                        "student@vtu.edu",
                        generate_password_hash("pass123"),
                        "Passenger",
                    ),
                )

            # Convert any legacy Bus routes to Train and backfill IRCTC station codes
            cursor.execute("UPDATE routes SET transport_type = 'Train' WHERE transport_type != 'Train'")
            existing_routes = cursor.execute(
                "SELECT route_id, source, source_code, destination, destination_code FROM routes"
            ).fetchall()
            for r in existing_routes:
                src_code = r["source_code"] or _resolve_station_code(r["source"])
                dst_code = r["destination_code"] or _resolve_station_code(r["destination"])
                if src_code != r["source_code"] or dst_code != r["destination_code"]:
                    cursor.execute(
                        "UPDATE routes SET source_code = ?, destination_code = ? WHERE route_id = ?",
                        (src_code, dst_code, r["route_id"]),
                    )

            # Ensure core Karnataka railway routes exist with their running schedules
            default_train_routes = [
                ("Train", "Bengaluru", "SBC", "Mysuru", "MYS", "08:30 AM", 250.0, "Mon,Tue,Wed,Thu,Fri,Sat,Sun"),
                ("Train", "Bengaluru", "SBC", "Belagavi", "BGM", "10:00 PM", 850.0, "Tue,Thu"),
                ("Train", "Bengaluru", "SBC", "Shivamogga", "SMET", "06:45 AM", 380.0, "Mon,Tue,Wed,Thu,Fri,Sat,Sun"),
                ("Train", "Bengaluru", "SBC", "Tumakuru", "TK", "07:15 AM", 120.0, "Mon,Tue,Wed,Thu,Fri,Sat"),
                ("Train", "Bengaluru", "SBC", "Davanagere", "DVG", "09:30 PM", 420.0, "Mon,Tue,Thu,Fri,Sat,Sun"),
            ]
            for t_type, src, src_code, dst, dst_code, dep_time, fare, r_days in default_train_routes:
                existing_row = cursor.execute(
                    """
                    SELECT route_id FROM routes
                    WHERE LOWER(source) = LOWER(?) AND LOWER(destination) = LOWER(?)
                    """,
                    (src, dst),
                ).fetchone()
                if existing_row is None:
                    cursor.execute(
                        """
                        INSERT INTO routes (
                            transport_type, source, source_code, destination, destination_code,
                            departure_time, fare, running_days
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (t_type, src, src_code, dst, dst_code, dep_time, fare, r_days),
                    )
                    _create_seats_for_route(cursor, cursor.lastrowid)
                else:
                    cursor.execute(
                        "UPDATE routes SET running_days = ? WHERE route_id = ?",
                        (r_days, existing_row["route_id"]),
                    )

            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise


def _parse_json_body() -> Optional[Dict[str, Any]]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _parse_travel_date(raw_date: Any, default_today: bool = False) -> Optional[str]:
    """Validate YYYY-MM-DD travel date string, optionally defaulting to today."""
    text = str(raw_date or "").strip()
    if not text:
        return date.today().isoformat() if default_today else None
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
        return parsed.isoformat()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Static Frontend Serving
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def serve_index():
    index_file = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.isfile(index_file):
        return send_from_directory(FRONTEND_DIR, "index.html")
    return jsonify({"status": "ok", "message": "Railways & Bus Booking System API"}), 200


@app.route("/<path:filename>", methods=["GET"])
def serve_frontend_static(filename: str):
    if filename.startswith("api/"):
        return jsonify({"error": "Endpoint not found"}), 404
    return send_from_directory(FRONTEND_DIR, filename)


# ---------------------------------------------------------------------------
# Authentication Endpoints
# ---------------------------------------------------------------------------
@app.route("/api/register", methods=["POST"])
def register():
    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    role = str(data.get("role", "Passenger")).strip() or "Passenger"

    if not name or not email or not password:
        return jsonify({"error": "Name, email, and password are required"}), 400

    if "@" not in email or "." not in email.split("@")[-1]:
        return jsonify({"error": "Invalid email format"}), 400

    if role not in VALID_ROLES:
        return jsonify({"error": "Role must be 'Passenger' or 'Admin'"}), 400

    password_hash = generate_password_hash(password)

    with closing(get_db_connection()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)",
                (name, email, password_hash, role),
            )
            user_id = cursor.lastrowid
            cursor.execute("COMMIT")
            return (
                jsonify(
                    {
                        "user_id": user_id,
                        "name": name,
                        "role": role,
                    }
                ),
                201,
            )
        except sqlite3.IntegrityError:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            return jsonify({"error": "Email already registered"}), 409
        except sqlite3.Error:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            return jsonify({"error": "Database error during registration"}), 500


@app.route("/api/login", methods=["POST"])
def login():
    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400

    with closing(get_db_connection()) as conn:
        user = conn.execute(
            "SELECT user_id, name, email, password, role FROM users WHERE email = ?",
            (email,),
        ).fetchone()

    if user is None or not check_password_hash(user["password"], password):
        return jsonify({"error": "Invalid email or password"}), 401

    return (
        jsonify(
            {
                "user_id": user["user_id"],
                "name": user["name"],
                "role": user["role"],
            }
        ),
        200,
    )


# ---------------------------------------------------------------------------
# Admin Endpoints
# ---------------------------------------------------------------------------
def _require_admin(conn: sqlite3.Connection):
    raw_user_id = request.headers.get("X-User-Id", "").strip()
    try:
        admin_user_id = int(raw_user_id)
    except (TypeError, ValueError):
        return jsonify({"error": "Admin privileges required"}), 403

    row = conn.execute(
        "SELECT role FROM users WHERE user_id = ?",
        (admin_user_id,),
    ).fetchone()
    if row is None or row["role"] != "Admin":
        return jsonify({"error": "Admin privileges required"}), 403
    return None


@app.route("/api/admin/routes", methods=["POST"])
def add_route():
    with closing(get_db_connection()) as auth_conn:
        auth_err = _require_admin(auth_conn)
        if auth_err is not None:
            return auth_err

    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    transport_type = str(data.get("transport_type", "Train")).strip().capitalize() or "Train"
    source = str(data.get("source", "")).strip()
    destination = str(data.get("destination", "")).strip()
    source_code = _resolve_station_code(source, str(data.get("source_code", "")))
    destination_code = _resolve_station_code(destination, str(data.get("destination_code", "")))
    departure_time = str(data.get("departure_time", "")).strip()
    raw_fare = data.get("fare")
    running_days = _normalize_running_days(data.get("running_days"))
    if running_days is None:
        return jsonify({"error": "running_days must include at least one valid day (Mon–Sun)"}), 400

    if transport_type not in VALID_TRANSPORT_TYPES:
        return jsonify({"error": "Only 'Train' routes are supported"}), 400

    if not source or not destination or not departure_time:
        return jsonify({"error": "source, destination, and departure_time are required"}), 400

    try:
        fare = float(raw_fare)
        if fare <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "fare must be a positive number"}), 400

    with closing(get_db_connection()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                """
                INSERT INTO routes (
                    transport_type, source, source_code, destination, destination_code,
                    departure_time, fare, running_days
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transport_type,
                    source,
                    source_code,
                    destination,
                    destination_code,
                    departure_time,
                    fare,
                    running_days,
                ),
            )
            route_id = cursor.lastrowid
            _create_seats_for_route(cursor, route_id)
            cursor.execute("COMMIT")
        except sqlite3.Error:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            return jsonify({"error": "Failed to create route"}), 500

    return (
        jsonify(
            {
                "route_id": route_id,
                "transport_type": transport_type,
                "source": source,
                "source_code": source_code,
                "destination": destination,
                "destination_code": destination_code,
                "departure_time": departure_time,
                "fare": fare,
                "running_days": running_days,
                "seats_created": SEAT_COUNT,
            }
        ),
        201,
    )


@app.route("/api/admin/bookings", methods=["GET"])
def get_all_bookings():
    with closing(get_db_connection()) as conn:
        auth_err = _require_admin(conn)
        if auth_err is not None:
            return auth_err

        rows = conn.execute(
            """
            SELECT
                b.booking_id,
                b.pnr_number,
                b.user_id,
                u.name AS user_name,
                u.email AS user_email,
                b.route_id,
                r.transport_type,
                r.source,
                r.source_code,
                r.destination,
                r.destination_code,
                r.departure_time,
                r.fare,
                b.seat_number,
                b.travel_date,
                COALESCE(NULLIF(b.passenger_name, ''), u.name) AS passenger_name,
                b.passenger_age,
                b.passenger_gender,
                b.status,
                b.payment_status,
                b.payment_id,
                b.payment_utr,
                b.paid_at
            FROM bookings b
            JOIN users u ON b.user_id = u.user_id
            JOIN routes r ON b.route_id = r.route_id
            ORDER BY b.booking_id DESC
            """
        ).fetchall()

    return jsonify([dict(row) for row in rows]), 200


# ---------------------------------------------------------------------------
# Route & Seat Endpoints
# ---------------------------------------------------------------------------
@app.route("/api/routes", methods=["GET"])
def get_routes():
    source = request.args.get("source", "").strip()
    destination = request.args.get("destination", "").strip()
    transport_type = request.args.get("transport_type", "").strip()
    travel_date = _parse_travel_date(request.args.get("travel_date"), default_today=True)
    if travel_date is None:
        return jsonify({"error": "travel_date must be in YYYY-MM-DD format"}), 400

    conditions: List[str] = []
    params: List[Any] = [travel_date]

    if source:
        conditions.append("(LOWER(r.source) LIKE LOWER(?) OR LOWER(r.source_code) LIKE LOWER(?))")
        params.extend([f"%{source}%", f"%{source}%"])

    if destination:
        conditions.append("(LOWER(r.destination) LIKE LOWER(?) OR LOWER(r.destination_code) LIKE LOWER(?))")
        params.extend([f"%{destination}%", f"%{destination}%"])

    if transport_type:
        conditions.append("LOWER(r.transport_type) = LOWER(?)")
        params.append(transport_type)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    query = f"""
        SELECT
            r.route_id,
            r.transport_type,
            r.source,
            r.source_code,
            r.destination,
            r.destination_code,
            r.departure_time,
            r.fare,
            r.running_days,
            ? AS travel_date,
            (
                SELECT COUNT(*)
                FROM seats s
                WHERE s.route_id = r.route_id
                  AND NOT EXISTS (
                      SELECT 1
                      FROM bookings b
                      WHERE b.route_id = s.route_id
                        AND b.seat_number = s.seat_number
                        AND b.travel_date = ?
                        AND b.status = 'Confirmed'
                  )
            ) AS available_seats
        FROM routes r
        {where_clause}
        ORDER BY r.route_id ASC
    """

    query_params = [travel_date] + params

    with closing(get_db_connection()) as conn:
        _expire_timed_out_bookings(conn)
        rows = conn.execute(query, query_params).fetchall()

    results = []
    for row in rows:
        item = dict(row)
        item["runs_on_date"] = _route_runs_on_date(item.get("running_days", ALL_DAYS_STR), travel_date)
        results.append(item)

    return jsonify(results), 200


@app.route("/api/routes/<int:route_id>/seats", methods=["GET"])
def get_route_seats(route_id: int):
    travel_date = _parse_travel_date(request.args.get("travel_date"), default_today=True)
    if travel_date is None:
        return jsonify({"error": "travel_date must be in YYYY-MM-DD format"}), 400

    with closing(get_db_connection()) as conn:
        _expire_timed_out_bookings(conn)
        route = conn.execute(
            "SELECT route_id, running_days FROM routes WHERE route_id = ?",
            (route_id,),
        ).fetchone()
        if route is None:
            return jsonify({"error": "Route not found"}), 404

        if not _route_runs_on_date(route["running_days"], travel_date):
            day_name = datetime.strptime(travel_date, "%Y-%m-%d").strftime("%A")
            return jsonify({
                "error": f"This train does not run on {day_name} (Runs: {route['running_days']})"
            }), 400

        seats = conn.execute(
            """
            SELECT
                s.seat_id,
                s.route_id,
                s.seat_number,
                CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM bookings b
                        WHERE b.route_id = s.route_id
                          AND b.seat_number = s.seat_number
                          AND b.travel_date = ?
                          AND b.status = 'Confirmed'
                    ) THEN 1
                    ELSE 0
                END AS is_booked
            FROM seats s
            WHERE s.route_id = ?
            ORDER BY CAST(SUBSTR(s.seat_number, 2) AS INTEGER) ASC, s.seat_id ASC
            """,
            (travel_date, route_id),
        ).fetchall()

    return jsonify([dict(seat) for seat in seats]), 200


# ---------------------------------------------------------------------------
# Booking & Cancellation Endpoints
# ---------------------------------------------------------------------------
@app.route("/api/book", methods=["POST"])
def book_seat():
    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    try:
        user_id = int(data.get("user_id"))
        route_id = int(data.get("route_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Valid integer user_id and route_id are required"}), 400

    seat_number = str(data.get("seat_number", "")).strip().upper()
    if not seat_number:
        return jsonify({"error": "seat_number is required"}), 400

    travel_date = _parse_travel_date(data.get("travel_date"), default_today=False)
    if travel_date is None:
        return jsonify({"error": "Valid travel_date (YYYY-MM-DD) is required"}), 400

    if datetime.strptime(travel_date, "%Y-%m-%d").date() < date.today():
        return jsonify({"error": "travel_date cannot be in the past"}), 400

    passenger_name = str(data.get("passenger_name", "")).strip()
    if not passenger_name:
        return jsonify({"error": "passenger_name is required"}), 400

    try:
        passenger_age = int(data.get("passenger_age"))
        if passenger_age < 1 or passenger_age > 120:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "passenger_age must be an integer between 1 and 120"}), 400

    passenger_gender = str(data.get("passenger_gender", "")).strip().capitalize()
    if passenger_gender not in VALID_GENDERS:
        return jsonify({"error": "passenger_gender must be 'Male', 'Female', or 'Other'"}), 400

    passenger_phone = str(data.get("passenger_phone", "")).strip()

    with closing(get_db_connection()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN EXCLUSIVE")
            _expire_timed_out_bookings(cursor)

            user = cursor.execute(
                "SELECT user_id, name FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if user is None:
                cursor.execute("ROLLBACK")
                return jsonify({"error": "User not found"}), 404

            route = cursor.execute(
                """
                SELECT route_id, transport_type, source, source_code, destination, destination_code,
                       departure_time, fare, running_days
                FROM routes
                WHERE route_id = ?
                """,
                (route_id,),
            ).fetchone()
            if route is None:
                cursor.execute("ROLLBACK")
                return jsonify({"error": "Route not found"}), 404

            if not _route_runs_on_date(route["running_days"], travel_date):
                day_name = datetime.strptime(travel_date, "%Y-%m-%d").strftime("%A")
                cursor.execute("ROLLBACK")
                return jsonify({
                    "error": f"This train does not run on {day_name} (Runs: {route['running_days']})"
                }), 400

            seat = cursor.execute(
                "SELECT seat_id FROM seats WHERE route_id = ? AND seat_number = ?",
                (route_id, seat_number),
            ).fetchone()
            if seat is None:
                cursor.execute("ROLLBACK")
                return jsonify({"error": "Seat not found for this route"}), 404

            existing_booking = cursor.execute(
                """
                SELECT 1
                FROM bookings
                WHERE route_id = ?
                  AND seat_number = ?
                  AND travel_date = ?
                  AND status = 'Confirmed'
                """,
                (route_id, seat_number, travel_date),
            ).fetchone()
            if existing_booking is not None:
                cursor.execute("ROLLBACK")
                return jsonify({"error": f"Seat already booked for {travel_date}"}), 409

            pnr_number = _generate_unique_pnr(cursor)
            cursor.execute(
                """
                INSERT INTO bookings (
                    pnr_number,
                    user_id,
                    route_id,
                    seat_number,
                    travel_date,
                    passenger_name,
                    passenger_age,
                    passenger_gender,
                    passenger_phone,
                    status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Confirmed')
                """,
                (
                    pnr_number,
                    user_id,
                    route_id,
                    seat_number,
                    travel_date,
                    passenger_name,
                    passenger_age,
                    passenger_gender,
                    passenger_phone,
                ),
            )
            booking_id = cursor.lastrowid
            cursor.execute("COMMIT")

            return (
                jsonify(
                    {
                        "booking_id": booking_id,
                        "pnr_number": pnr_number,
                        "user_id": user["user_id"],
                        "user_name": user["name"],
                        "passenger_name": passenger_name,
                        "passenger_age": passenger_age,
                        "passenger_gender": passenger_gender,
                        "travel_date": travel_date,
                        "route_id": route["route_id"],
                        "transport_type": route["transport_type"],
                        "source": route["source"],
                        "source_code": route["source_code"],
                        "destination": route["destination"],
                        "destination_code": route["destination_code"],
                        "departure_time": route["departure_time"],
                        "fare": route["fare"],
                        "seat_number": seat_number,
                        "status": "Confirmed",
                    }
                ),
                201,
            )
        except sqlite3.Error:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            return jsonify({"error": "Booking failed due to a database error"}), 500


@app.route("/api/cancel", methods=["POST"])
def cancel_booking():
    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    pnr_number = str(data.get("pnr_number", "")).strip().upper()
    if not pnr_number:
        return jsonify({"error": "pnr_number is required"}), 400

    with closing(get_db_connection()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN EXCLUSIVE")
            _expire_timed_out_bookings(cursor)

            booking = cursor.execute(
                """
                SELECT booking_id, pnr_number, user_id, route_id, seat_number, status
                FROM bookings
                WHERE pnr_number = ?
                """,
                (pnr_number,),
            ).fetchone()

            if booking is None:
                cursor.execute("ROLLBACK")
                return jsonify({"error": "Booking not found"}), 404

            if booking["status"] == "Cancelled":
                cursor.execute("ROLLBACK")
                return jsonify({"error": "Booking is already cancelled"}), 400

            cursor.execute(
                "UPDATE bookings SET status = 'Cancelled' WHERE pnr_number = ?",
                (pnr_number,),
            )
            cursor.execute(
                "UPDATE seats SET is_booked = 0 WHERE route_id = ? AND seat_number = ?",
                (booking["route_id"], booking["seat_number"]),
            )
            cursor.execute("COMMIT")

            return (
                jsonify(
                    {
                        "message": "Booking cancelled successfully",
                        "booking_id": booking["booking_id"],
                        "pnr_number": booking["pnr_number"],
                        "route_id": booking["route_id"],
                        "seat_number": booking["seat_number"],
                        "status": "Cancelled",
                    }
                ),
                200,
            )
        except sqlite3.Error:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            return jsonify({"error": "Cancellation failed due to a database error"}), 500


@app.route("/api/bookings/<pnr_number>", methods=["GET"])
def get_booking_by_pnr(pnr_number: str):
    clean_pnr = pnr_number.strip().upper()

    with closing(get_db_connection()) as conn:
        booking = conn.execute(
            """
            SELECT
                b.booking_id,
                b.pnr_number,
                b.user_id,
                u.name AS user_name,
                u.email AS user_email,
                b.route_id,
                r.transport_type,
                r.source,
                r.source_code,
                r.destination,
                r.destination_code,
                r.departure_time,
                r.fare,
                b.seat_number,
                b.travel_date,
                COALESCE(NULLIF(b.passenger_name, ''), u.name) AS passenger_name,
                b.passenger_age,
                b.passenger_gender,
                b.status,
                b.payment_status,
                b.payment_id,
                b.payment_utr,
                b.paid_at
            FROM bookings b
            JOIN users u ON b.user_id = u.user_id
            JOIN routes r ON b.route_id = r.route_id
            WHERE b.pnr_number = ?
            """,
            (clean_pnr,),
        ).fetchone()

    if booking is None:
        return jsonify({"error": "Booking not found"}), 404

    return jsonify(dict(booking)), 200


@app.route("/api/users/<int:user_id>/bookings", methods=["GET"])
def get_user_bookings(user_id: int):
    with closing(get_db_connection()) as conn:
        user = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if user is None:
            return jsonify({"error": "User not found"}), 404

        rows = conn.execute(
            """
            SELECT
                b.booking_id,
                b.pnr_number,
                b.user_id,
                u.name AS user_name,
                b.route_id,
                r.transport_type,
                r.source,
                r.source_code,
                r.destination,
                r.destination_code,
                r.departure_time,
                r.fare,
                b.seat_number,
                b.travel_date,
                COALESCE(NULLIF(b.passenger_name, ''), u.name) AS passenger_name,
                b.passenger_age,
                b.passenger_gender,
                b.status,
                b.payment_status,
                b.payment_id,
                b.payment_utr,
                b.paid_at
            FROM bookings b
            JOIN users u ON b.user_id = u.user_id
            JOIN routes r ON b.route_id = r.route_id
            WHERE b.user_id = ?
            ORDER BY b.booking_id DESC
            """,
            (user_id,),
        ).fetchall()

    return jsonify([dict(row) for row in rows]), 200


# ---------------------------------------------------------------------------
# YouPI-PG UPI Payment & Webhook Endpoints
# ---------------------------------------------------------------------------
def _payment_timeout_seconds() -> int:
    try:
        val = int(os.environ.get("PAYMENT_TIMEOUT_SECONDS", "300"))
        return max(30, val)
    except ValueError:
        return 300


def _expire_timed_out_bookings(db_obj: Any) -> int:
    """Mark timed-out PENDING bookings as EXPIRED and release their seats."""
    now_iso = datetime.now(timezone.utc).isoformat()
    cur = db_obj.execute(
        """
        UPDATE bookings
        SET payment_status = 'EXPIRED',
            status = 'Cancelled'
        WHERE payment_status = 'PENDING'
          AND payment_expires_at != ''
          AND payment_expires_at <= ?
        """,
        (now_iso,),
    )
    return cur.rowcount or 0


def _youpi_config() -> Dict[str, str]:
    app_base = os.environ.get("APP_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
    return {
        "api_url": os.environ.get("YOUPI_API_URL", "http://localhost:6100").rstrip("/"),
        "merchant_id": os.environ.get("YOUPI_MERCHANT_ID", "00000000-0000-0000-0000-000000000001").strip(),
        "merchant_api_key": os.environ.get("YOUPI_MERCHANT_API_KEY", "").strip(),
        "admin_token": os.environ.get("YOUPI_ADMIN_TOKEN", "").strip(),
        "webhook_secret": os.environ.get("YOUPI_WEBHOOK_SECRET", "whsec_local_dev_secret_replace_me").strip(),
        "payee_vpa": os.environ.get("YOUPI_PAYEE_VPA", "your-upi-id@upi").strip(),
        "payee_name": os.environ.get("YOUPI_PAYEE_NAME", "RailBus Transit").strip(),
        "app_base_url": app_base,
        "webhook_url": os.environ.get("WEBHOOK_CALLBACK_URL", f"{app_base}/api/payments/webhook").strip(),
    }


def _build_upi_intent(vpa: str, payee_name: str, amount: float, pnr_number: str, tr_ref: str = "") -> str:
    # Omit `tr` for personal/P2P VPAs so NPCI does not reject the payment as an unregistered merchant intent
    params = {
        "pa": vpa,
        "pn": payee_name,
        "am": f"{amount:.2f}",
        "cu": "INR",
        "tn": f"RailBus Ticket {pnr_number}",
    }
    return "upi://pay?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _call_youpi_api(method: str, path: str, payload: Optional[Dict[str, Any]] = None, extra_headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, Any]]:
    cfg = _youpi_config()
    url = f"{cfg['api_url']}{path}"
    headers = {
        "Content-Type": "application/json",
        "X-Merchant-Id": cfg["merchant_id"],
    }
    if cfg["merchant_api_key"]:
        headers["X-Merchant-Key"] = cfg["merchant_api_key"]
    elif cfg["admin_token"]:
        headers["Authorization"] = f"Bearer {cfg['admin_token']}"
    if extra_headers:
        headers.update(extra_headers)

    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"error": raw or str(exc)}
        return exc.code, body
    except urllib.error.URLError as exc:
        return 503, {"error": f"YouPI-PG unreachable at {cfg['api_url']}: {exc.reason}"}


def _verify_youpi_signature(raw_body: bytes, sig_v1: str, sig_v2: str, timestamp: str, secret: str) -> bool:
    if not secret:
        return False
    if sig_v2 and timestamp:
        expected_v2 = "sha256=" + hmac.new(
            secret.encode("utf-8"),
            f"{timestamp}.".encode("utf-8") + raw_body,
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(sig_v2.strip(), expected_v2):
            return True
    if sig_v1:
        expected_v1 = "sha256=" + hmac.new(
            secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(sig_v1.strip(), expected_v1):
            return True
    return False


def _process_youpi_webhook_payload(raw_body: bytes, headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    cfg = _youpi_config()
    sig_v1 = headers.get("X-Gateway-Signature", "")
    sig_v2 = headers.get("X-Gateway-Signature-V2", "")
    timestamp = headers.get("X-Gateway-Timestamp", "")
    delivery_id = headers.get("X-Gateway-Delivery-Id", "").strip()

    if not _verify_youpi_signature(raw_body, sig_v1, sig_v2, timestamp, cfg["webhook_secret"]):
        return 401, {"error": "Invalid webhook signature"}

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, {"error": "Invalid JSON webhook payload"}

    event = str(payload.get("event", "")).strip().upper()
    order_id = str(payload.get("orderId", "")).strip().upper()
    payment_id = str(payload.get("paymentId", "")).strip()
    utr = str(payload.get("utr", "")).strip()
    completed_at = str(payload.get("completedAt") or datetime.now(timezone.utc).isoformat())

    if not order_id:
        return 400, {"error": "Missing orderId in webhook payload"}

    try:
        if payload.get("amountPaise") is not None:
            paid_paise = int(payload["amountPaise"])
        elif payload.get("amount") is not None:
            paid_paise = int(round(float(payload["amount"]) * 100))
        else:
            return 400, {"error": "Missing amount/amountPaise in webhook payload"}
    except (TypeError, ValueError):
        return 400, {"error": "Invalid amount in webhook payload"}

    with closing(get_db_connection()) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN EXCLUSIVE")
            _expire_timed_out_bookings(cursor)

            if delivery_id:
                existing_evt = cursor.execute(
                    "SELECT delivery_id FROM payment_webhook_events WHERE delivery_id = ?",
                    (delivery_id,),
                ).fetchone()
                if existing_evt is not None:
                    cursor.execute("ROLLBACK")
                    return 200, {"received": True, "duplicate": True, "orderId": order_id}

            booking = cursor.execute(
                """
                SELECT b.booking_id, b.pnr_number, b.status, b.payment_status, b.payment_expires_at, r.fare
                FROM bookings b
                JOIN routes r ON b.route_id = r.route_id
                WHERE b.pnr_number = ?
                """,
                (order_id,),
            ).fetchone()
            if booking is None:
                cursor.execute("ROLLBACK")
                return 404, {"error": f"Booking not found for orderId {order_id}"}

            if (
                booking["payment_status"] == "PENDING"
                and booking["payment_expires_at"]
                and booking["payment_expires_at"] <= datetime.now(timezone.utc).isoformat()
            ):
                cursor.execute(
                    "UPDATE bookings SET payment_status = 'EXPIRED', status = 'Cancelled' WHERE booking_id = ?",
                    (booking["booking_id"],),
                )
                cursor.execute("COMMIT")
                return 409, {"error": "Payment window expired", "orderId": order_id, "paymentStatus": "EXPIRED"}

            if booking["payment_status"] == "EXPIRED":
                cursor.execute("ROLLBACK")
                return 409, {"error": "Payment window expired", "orderId": order_id, "paymentStatus": "EXPIRED"}

            expected_paise = int(round(float(booking["fare"]) * 100))
            if event in {"SUCCESS", "OBSERVED_SUCCESS", "RECONCILED"}:
                if paid_paise < expected_paise:
                    cursor.execute("ROLLBACK")
                    return 400, {
                        "error": f"Amount mismatch: expected {expected_paise} paise, got {paid_paise} paise"
                    }
                new_payment_status = "PAID"
            elif event in {"FAILED", "EXPIRED", "CANCELLED"}:
                new_payment_status = event if booking["payment_status"] != "PAID" else "PAID"
            else:
                new_payment_status = booking["payment_status"]

            if delivery_id:
                cursor.execute(
                    """
                    INSERT INTO payment_webhook_events (
                        delivery_id, payment_id, order_id, event_type, amount_paise, utr, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        delivery_id,
                        payment_id,
                        order_id,
                        event,
                        paid_paise,
                        utr,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

            if new_payment_status == "PAID":
                cursor.execute(
                    """
                    UPDATE bookings
                    SET payment_status = 'PAID',
                        payment_id = COALESCE(NULLIF(?, ''), payment_id),
                        payment_amount = ?,
                        payment_utr = COALESCE(NULLIF(?, ''), payment_utr),
                        paid_at = ?
                    WHERE booking_id = ?
                    """,
                    (payment_id, paid_paise / 100.0, utr, completed_at, booking["booking_id"]),
                )
            elif new_payment_status in {"FAILED", "EXPIRED", "CANCELLED"}:
                cursor.execute(
                    """
                    UPDATE bookings
                    SET payment_status = ?
                    WHERE booking_id = ? AND payment_status != 'PAID'
                    """,
                    (new_payment_status, booking["booking_id"]),
                )

            cursor.execute("COMMIT")
            return 200, {
                "received": True,
                "orderId": order_id,
                "paymentStatus": new_payment_status,
                "utr": utr,
            }
        except sqlite3.Error:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            return 500, {"error": "Database error while processing payment webhook"}


@app.route("/api/payments/create", methods=["POST"])
def create_payment():
    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    pnr_number = str(data.get("pnr_number") or data.get("order_id") or "").strip().upper()
    if not pnr_number:
        return jsonify({"error": "pnr_number is required"}), 400

    with closing(get_db_connection()) as conn:
        booking = conn.execute(
            """
            SELECT b.booking_id, b.pnr_number, b.status, b.payment_status, b.payment_id,
                   b.checkout_url, b.upi_intent, b.passenger_name, b.passenger_phone,
                   u.name AS user_name, u.email AS user_email, r.fare, r.source, r.destination
            FROM bookings b
            JOIN users u ON b.user_id = u.user_id
            JOIN routes r ON b.route_id = r.route_id
            WHERE b.pnr_number = ?
            """,
            (pnr_number,),
        ).fetchone()

    if booking is None:
        return jsonify({"error": "Booking not found"}), 404
    if booking["status"] == "Cancelled":
        return jsonify({"error": "Cannot pay for a cancelled booking"}), 400
    if booking["payment_status"] == "PAID":
        return jsonify({
            "pnr_number": pnr_number,
            "booking_id": booking["booking_id"],
            "amount": round(float(booking["fare"]), 2),
            "currency": "INR",
            "payment_id": booking["payment_id"],
            "payment_status": "PAID",
            "upi_intent": booking["upi_intent"],
            "checkout_url": booking["checkout_url"],
            "youpi_connected": True,
        }), 200

    cfg = _youpi_config()
    amount = round(float(booking["fare"]), 2)
    customer_name = booking["passenger_name"] or booking["user_name"] or "Passenger"
    customer_email = booking["user_email"] or "passenger@railbus.local"
    customer_phone = booking["passenger_phone"] or "9999999999"

    youpi_payload = {
        "orderId": pnr_number,
        "amount": f"{amount:.2f}",
        "currency": "INR",
        "autoActivate": True,
        "customer": {
            "name": customer_name,
            "email": customer_email,
            "phoneNumber": customer_phone,
        },
        "description": f"RailBus Ticket {pnr_number} ({booking['source']} to {booking['destination']})",
        "returnUrl": f"{cfg['app_base_url']}/ticket.html?pnr={urllib.parse.quote(pnr_number)}",
        "metadata": {
            "booking_id": booking["booking_id"],
            "pnr_number": pnr_number,
            "webhook_url": cfg["webhook_url"],
        },
    }

    status_code, resp_data = _call_youpi_api(
        "POST",
        "/api/v1/payments",
        payload=youpi_payload,
        extra_headers={"Idempotency-Key": f"railbus-{pnr_number}"},
    )

    youpi_connected = status_code in (200, 201)
    payment_id = resp_data.get("paymentId") if youpi_connected else (booking["payment_id"] or f"local_{pnr_number}")
    checkout_url = resp_data.get("checkoutUrl", "") if youpi_connected else ""
    youpi_error = None if youpi_connected else resp_data.get("error", "YouPI-PG payment creation failed")
    upi_intent = _build_upi_intent(cfg["payee_vpa"], cfg["payee_name"], amount, pnr_number, payment_id)

    timeout_seconds = _payment_timeout_seconds()
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)).isoformat()

    with closing(get_db_connection()) as conn:
        conn.execute(
            """
            UPDATE bookings
            SET payment_id = ?,
                payment_amount = ?,
                upi_intent = ?,
                checkout_url = ?,
                payment_expires_at = CASE
                    WHEN payment_expires_at = '' THEN ?
                    ELSE payment_expires_at
                END,
                payment_status = CASE WHEN payment_status = 'PAID' THEN 'PAID' ELSE 'PENDING' END
            WHERE booking_id = ?
            """,
            (payment_id, amount, upi_intent, checkout_url, expires_at, booking["booking_id"]),
        )
        row_exp = conn.execute(
            "SELECT payment_expires_at FROM bookings WHERE booking_id = ?",
            (booking["booking_id"],),
        ).fetchone()
        effective_expires_at = row_exp["payment_expires_at"] if row_exp else expires_at

    return jsonify({
        "pnr_number": pnr_number,
        "booking_id": booking["booking_id"],
        "amount": amount,
        "currency": "INR",
        "payment_id": payment_id,
        "payment_status": "PENDING",
        "payment_expires_at": effective_expires_at,
        "timeout_seconds": timeout_seconds,
        "payee_vpa": cfg["payee_vpa"],
        "payee_name": cfg["payee_name"],
        "upi_intent": upi_intent,
        "checkout_url": checkout_url,
        "webhook_url": cfg["webhook_url"],
        "youpi_connected": youpi_connected,
        "youpi_error": youpi_error,
        "simulation_enabled": os.environ.get("ALLOW_PAYMENT_SIMULATION", "false").lower() == "true",
        "manual_utr_enabled": os.environ.get("ALLOW_MANUAL_UTR_AUTO_PAID", "false").lower() == "true",
    }), (201 if youpi_connected else 200)


@app.route("/api/payments/status/<pnr_number>", methods=["GET"])
def get_payment_status(pnr_number: str):
    clean_pnr = pnr_number.strip().upper()
    with closing(get_db_connection()) as conn:
        _expire_timed_out_bookings(conn)
        booking = conn.execute(
            """
            SELECT b.booking_id, b.pnr_number, b.payment_status, b.payment_id,
                   b.payment_utr, b.paid_at, b.payment_expires_at, b.upi_intent, b.checkout_url, r.fare
            FROM bookings b
            JOIN routes r ON b.route_id = r.route_id
            WHERE b.pnr_number = ?
            """,
            (clean_pnr,),
        ).fetchone()

    if booking is None:
        return jsonify({"error": "Booking not found"}), 404

    result = dict(booking)
    if result["payment_status"] == "PENDING" and result["payment_id"] and not result["payment_id"].startswith("local_"):
        code, gateway_data = _call_youpi_api("GET", f"/api/v1/payments/{urllib.parse.quote(result['payment_id'])}")
        gw_status = str(gateway_data.get("status", "")).upper()
        if code == 200 and gw_status in {"SUCCESS", "OBSERVED_SUCCESS", "RECONCILED"}:
            expected_paise = int(round(float(result["fare"]) * 100))
            try:
                gw_paise = int(gateway_data.get("amountPaise") if gateway_data.get("amountPaise") is not None else round(float(gateway_data.get("amount", 0)) * 100))
            except (TypeError, ValueError):
                gw_paise = 0
            if gw_paise >= expected_paise:
                utr = str(gateway_data.get("utr", "")).strip()
                completed_at = str(gateway_data.get("completedAt") or datetime.now(timezone.utc).isoformat())
                with closing(get_db_connection()) as conn:
                    conn.execute(
                        """
                        UPDATE bookings
                        SET payment_status = 'PAID',
                            payment_amount = ?,
                            payment_utr = COALESCE(NULLIF(?, ''), payment_utr),
                            paid_at = ?
                        WHERE booking_id = ?
                        """,
                        (float(result["fare"]), utr, completed_at, result["booking_id"]),
                    )
                result["payment_status"] = "PAID"
                result["payment_utr"] = utr
                result["paid_at"] = completed_at

    result["verified"] = result["payment_status"] == "PAID"
    return jsonify(result), 200


@app.route("/api/payments/webhook", methods=["POST"])
def receive_youpi_webhook():
    raw_body = request.get_data()
    headers = {
        "X-Gateway-Signature": request.headers.get("X-Gateway-Signature", ""),
        "X-Gateway-Signature-V2": request.headers.get("X-Gateway-Signature-V2", ""),
        "X-Gateway-Timestamp": request.headers.get("X-Gateway-Timestamp", ""),
        "X-Gateway-Delivery-Id": request.headers.get("X-Gateway-Delivery-Id", ""),
    }
    status_code, body = _process_youpi_webhook_payload(raw_body, headers)
    return jsonify(body), status_code


@app.route("/api/payments/confirm-utr", methods=["POST"])
def confirm_payment_with_utr():
    """Confirm a pending UPI payment using the 12-digit UTR/reference (disabled in live mode)."""
    if os.environ.get("ALLOW_MANUAL_UTR_AUTO_PAID", "false").lower() != "true":
        return jsonify({"error": "Manual UTR auto-confirmation is disabled in live mode. Awaiting real bank observer verification."}), 403
    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    pnr_number = str(data.get("pnr_number") or "").strip().upper()
    utr = str(data.get("utr") or "").strip()
    if not pnr_number:
        return jsonify({"error": "pnr_number is required"}), 400
    if not utr or len(utr) < 6 or len(utr) > 30 or not utr.isalnum():
        return jsonify({"error": "Please enter a valid 12-digit UPI UTR / Transaction Reference"}), 400

    with closing(get_db_connection()) as conn:
        _expire_timed_out_bookings(conn)
        booking = conn.execute(
            """
            SELECT b.booking_id, b.pnr_number, b.payment_id, b.payment_status, r.fare
            FROM bookings b
            JOIN routes r ON b.route_id = r.route_id
            WHERE b.pnr_number = ?
            """,
            (pnr_number,),
        ).fetchone()

    if booking is None:
        return jsonify({"error": "Booking not found"}), 404
    if booking["payment_status"] == "EXPIRED":
        return jsonify({"error": "Payment window expired. Please book again.", "paymentStatus": "EXPIRED"}), 409

    cfg = _youpi_config()
    amount = round(float(booking["fare"]), 2)
    amount_paise = int(round(amount * 100))
    timestamp = str(int(datetime.now(timezone.utc).timestamp() * 1000))
    delivery_id = f"utr_{secrets.token_hex(8)}"
    payload = {
        "event": "SUCCESS",
        "paymentId": booking["payment_id"] or f"utr_{pnr_number}",
        "orderId": pnr_number,
        "amount": f"{amount:.2f}",
        "amountPaise": amount_paise,
        "currency": "INR",
        "method": "UPI",
        "utr": utr,
        "completedAt": datetime.now(timezone.utc).isoformat(),
        "metadata": {"source": "manual_utr"},
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig_v1 = "sha256=" + hmac.new(cfg["webhook_secret"].encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    sig_v2 = "sha256=" + hmac.new(
        cfg["webhook_secret"].encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()

    status_code, body = _process_youpi_webhook_payload(
        raw_body,
        {
            "X-Gateway-Signature": sig_v1,
            "X-Gateway-Signature-V2": sig_v2,
            "X-Gateway-Timestamp": timestamp,
            "X-Gateway-Delivery-Id": delivery_id,
        },
    )
    return jsonify(body), status_code


@app.route("/api/payments/simulate", methods=["POST"])
def simulate_payment_confirmation():
    if os.environ.get("ALLOW_PAYMENT_SIMULATION", "false").lower() != "true":
        return jsonify({"error": "Payment simulation is disabled in live mode"}), 403

    data = _parse_json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    pnr_number = str(data.get("pnr_number") or "").strip().upper()
    if not pnr_number:
        return jsonify({"error": "pnr_number is required"}), 400

    with closing(get_db_connection()) as conn:
        _expire_timed_out_bookings(conn)
        booking = conn.execute(
            """
            SELECT b.booking_id, b.pnr_number, b.payment_id, b.payment_status, r.fare
            FROM bookings b
            JOIN routes r ON b.route_id = r.route_id
            WHERE b.pnr_number = ?
            """,
            (pnr_number,),
        ).fetchone()

    if booking is None:
        return jsonify({"error": "Booking not found"}), 404
    if booking["payment_status"] == "EXPIRED":
        return jsonify({"error": "Payment window expired. Please book again.", "paymentStatus": "EXPIRED"}), 409

    cfg = _youpi_config()
    amount = round(float(booking["fare"]), 2)
    amount_paise = int(round(amount * 100))
    utr = str(data.get("utr") or "".join(secrets.choice(string.digits) for _ in range(12)))
    timestamp = str(int(datetime.now(timezone.utc).timestamp() * 1000))
    delivery_id = f"sim_{secrets.token_hex(8)}"
    payload = {
        "event": "SUCCESS",
        "paymentId": booking["payment_id"] or f"sim_{pnr_number}",
        "orderId": pnr_number,
        "amount": f"{amount:.2f}",
        "amountPaise": amount_paise,
        "currency": "INR",
        "method": "UPI",
        "utr": utr,
        "completedAt": datetime.now(timezone.utc).isoformat(),
        "metadata": {"simulated": True},
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig_v1 = "sha256=" + hmac.new(cfg["webhook_secret"].encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    sig_v2 = "sha256=" + hmac.new(
        cfg["webhook_secret"].encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()

    status_code, body = _process_youpi_webhook_payload(
        raw_body,
        {
            "X-Gateway-Signature": sig_v1,
            "X-Gateway-Signature-V2": sig_v2,
            "X-Gateway-Timestamp": timestamp,
            "X-Gateway-Delivery-Id": delivery_id,
        },
    )
    return jsonify(body), status_code


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
