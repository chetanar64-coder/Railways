"""
Zero-dependency Python 3 stdlib preview server for the Railways & Bus Booking System.
Serves /frontend static files and implements the exact /api/* contract against
/database/booking_system.db so the app runs live on port 3000 when Flask/pip are unavailable.
For Flask execution, run: pip install flask flask-cors && python backend/app.py
"""

import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import string
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_DIR = os.path.join(BASE_DIR, "database")
DB_PATH = os.path.join(DB_DIR, "booking_system.db")
FRONTEND_DIR = os.path.realpath(os.path.join(BASE_DIR, "frontend"))

SEAT_COUNT = 20
PNR_ALPHABET = string.ascii_uppercase + string.digits
PNR_LENGTH = 8
VALID_TRANSPORT_TYPES = {"Train", "Bus"}
VALID_ROLES = {"Passenger", "Admin"}
MAX_BODY_BYTES = 65536

SEATS_ROUTE_RE = re.compile(r"^/api/routes/(\d+)/seats$")
BOOKING_PNR_RE = re.compile(r"^/api/bookings/([A-Za-z0-9_-]+)$")


# ---------------------------------------------------------------------------
# Werkzeug-compatible scrypt password hashing (stdlib only)
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_urlsafe(12)[:16]
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=32768,
        r=8,
        p=1,
        maxmem=132 * 1024 * 1024,
        dklen=64,
    )
    return f"scrypt:32768:8:1${salt}${dk.hex()}"


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        method, salt, expected_hex = stored_hash.split("$", 2)
    except ValueError:
        return False

    if method.startswith("scrypt:"):
        parts = method.split(":")
        if len(parts) != 4:
            return False
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt.encode("utf-8"),
            n=n,
            r=r,
            p=p,
            maxmem=max(132 * 1024 * 1024, 128 * r * n * 2),
            dklen=len(bytes.fromhex(expected_hex)),
        )
        return hmac.compare_digest(dk.hex(), expected_hex)

    if method.startswith("pbkdf2:"):
        parts = method.split(":")
        algo = parts[1] if len(parts) > 1 else "sha256"
        iterations = int(parts[2]) if len(parts) > 2 else 600000
        dk = hashlib.pbkdf2_hmac(
            algo,
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        )
        return hmac.compare_digest(dk.hex(), expected_hex)

    return False


# ---------------------------------------------------------------------------
# Database Setup & Helpers
# ---------------------------------------------------------------------------
def get_db_connection() -> sqlite3.Connection:
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _create_seats_for_route(cursor: sqlite3.Cursor, route_id: int) -> None:
    seat_rows = [(route_id, f"S{i}", 0) for i in range(1, SEAT_COUNT + 1)]
    cursor.executemany(
        "INSERT INTO seats (route_id, seat_number, is_booked) VALUES (?, ?, ?)",
        seat_rows,
    )


def _generate_unique_pnr(cursor: sqlite3.Cursor) -> str:
    for _ in range(20):
        candidate = "".join(secrets.choice(PNR_ALPHABET) for _ in range(PNR_LENGTH))
        existing = cursor.execute(
            "SELECT 1 FROM bookings WHERE pnr_number = ?",
            (candidate,),
        ).fetchone()
        if existing is None:
            return candidate
    raise RuntimeError("Failed to generate a unique PNR number")


def init_db() -> None:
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
                    destination TEXT NOT NULL,
                    departure_time TEXT NOT NULL,
                    fare REAL NOT NULL
                )
                """
            )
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
                    status TEXT NOT NULL CHECK(status IN ('Confirmed', 'Cancelled')),
                    FOREIGN KEY (user_id) REFERENCES users(user_id),
                    FOREIGN KEY (route_id) REFERENCES routes(route_id)
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_seats_route_seat ON seats(route_id, seat_number)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_bookings_pnr ON bookings(pnr_number)"
            )

            user_count = cursor.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
            if user_count == 0:
                cursor.execute(
                    "INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)",
                    ("Admin", "admin@vtu.edu", hash_password("admin123"), "Admin"),
                )
                cursor.execute(
                    "INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)",
                    ("Student", "student@vtu.edu", hash_password("pass123"), "Passenger"),
                )
                cursor.execute(
                    """
                    INSERT INTO routes (transport_type, source, destination, departure_time, fare)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ("Train", "Bengaluru", "Mysuru", "08:30 AM", 250.0),
                )
                _create_seats_for_route(cursor, cursor.lastrowid)

                cursor.execute(
                    """
                    INSERT INTO routes (transport_type, source, destination, departure_time, fare)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ("Bus", "Bengaluru", "Belagavi", "10:00 PM", 850.0),
                )
                _create_seats_for_route(cursor, cursor.lastrowid)

            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------
class BookingRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-User-Id")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None, (400, "Invalid Content-Length header")

        if length > MAX_BODY_BYTES:
            return None, (413, "Payload too large")

        raw = self.rfile.read(length) if length > 0 else b""
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, (400, "Invalid JSON payload")

        if not isinstance(parsed, dict):
            return None, (400, "Invalid JSON payload")
        return parsed, None

    def _serve_static(self, rel_path: str) -> None:
        cleaned = unquote(rel_path).lstrip("/")
        if not cleaned:
            cleaned = "index.html"

        target = os.path.realpath(os.path.join(FRONTEND_DIR, cleaned))
        if target != FRONTEND_DIR and not target.startswith(FRONTEND_DIR + os.sep):
            self._send_json(403, {"error": "Forbidden"})
            return

        if not os.path.isfile(target):
            self._send_json(404, {"error": "File not found"})
            return

        mime, _ = mimetypes.guess_type(target)
        with open(target, "rb") as fh:
            data = fh.read()

        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-User-Id")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/routes":
            self._handle_get_routes(qs)
            return

        if path == "/api/admin/bookings":
            self._handle_admin_bookings()
            return

        seat_match = SEATS_ROUTE_RE.match(path)
        if seat_match:
            self._handle_get_seats(int(seat_match.group(1)))
            return

        pnr_match = BOOKING_PNR_RE.match(path)
        if pnr_match:
            self._handle_get_booking(pnr_match.group(1))
            return

        if path.startswith("/api/"):
            self._send_json(404, {"error": "Endpoint not found"})
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/register":
            self._handle_register()
        elif path == "/api/login":
            self._handle_login()
        elif path == "/api/admin/routes":
            self._handle_add_route()
        elif path == "/api/book":
            self._handle_book()
        elif path == "/api/cancel":
            self._handle_cancel()
        else:
            self._send_json(404, {"error": "Endpoint not found"})

    # -- Endpoint implementations matching backend/app.py 1:1 --
    def _handle_register(self) -> None:
        data, err = self._read_json()
        if err or data is None:
            self._send_json(err[0], {"error": err[1]})
            return

        name = str(data.get("name", "")).strip()
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        role = str(data.get("role", "Passenger")).strip() or "Passenger"

        if not name or not email or not password:
            self._send_json(400, {"error": "Name, email, and password are required"})
            return
        if "@" not in email or "." not in email.split("@")[-1]:
            self._send_json(400, {"error": "Invalid email format"})
            return
        if role not in VALID_ROLES:
            self._send_json(400, {"error": "Role must be 'Passenger' or 'Admin'"})
            return

        pw_hash = hash_password(password)
        with closing(get_db_connection()) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    "INSERT INTO users (name, email, password, role) VALUES (?, ?, ?, ?)",
                    (name, email, pw_hash, role),
                )
                user_id = cursor.lastrowid
                cursor.execute("COMMIT")
                self._send_json(201, {"user_id": user_id, "name": name, "role": role})
            except sqlite3.IntegrityError:
                if conn.in_transaction:
                    cursor.execute("ROLLBACK")
                self._send_json(409, {"error": "Email already registered"})
            except sqlite3.Error:
                if conn.in_transaction:
                    cursor.execute("ROLLBACK")
                self._send_json(500, {"error": "Database error during registration"})

    def _handle_login(self) -> None:
        data, err = self._read_json()
        if err or data is None:
            self._send_json(err[0], {"error": err[1]})
            return

        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        if not email or not password:
            self._send_json(400, {"error": "Email and password are required"})
            return

        with closing(get_db_connection()) as conn:
            user = conn.execute(
                "SELECT user_id, name, email, password, role FROM users WHERE email = ?",
                (email,),
            ).fetchone()

        if user is None or not verify_password(user["password"], password):
            self._send_json(401, {"error": "Invalid email or password"})
            return

        self._send_json(
            200,
            {"user_id": user["user_id"], "name": user["name"], "role": user["role"]},
        )

    def _require_admin(self, conn: sqlite3.Connection) -> bool:
        raw_user_id = (self.headers.get("X-User-Id") or "").strip()
        try:
            admin_user_id = int(raw_user_id)
        except (TypeError, ValueError):
            self._send_json(403, {"error": "Admin privileges required"})
            return False

        row = conn.execute(
            "SELECT role FROM users WHERE user_id = ?",
            (admin_user_id,),
        ).fetchone()
        if row is None or row["role"] != "Admin":
            self._send_json(403, {"error": "Admin privileges required"})
            return False
        return True

    def _handle_add_route(self) -> None:
        with closing(get_db_connection()) as auth_conn:
            if not self._require_admin(auth_conn):
                return

        data, err = self._read_json()
        if err or data is None:
            self._send_json(err[0], {"error": err[1]})
            return

        transport_type = str(data.get("transport_type", "")).strip().capitalize()
        source = str(data.get("source", "")).strip()
        destination = str(data.get("destination", "")).strip()
        departure_time = str(data.get("departure_time", "")).strip()
        raw_fare = data.get("fare")

        if transport_type not in VALID_TRANSPORT_TYPES:
            self._send_json(400, {"error": "transport_type must be 'Train' or 'Bus'"})
            return
        if not source or not destination or not departure_time:
            self._send_json(400, {"error": "source, destination, and departure_time are required"})
            return
        try:
            fare = float(raw_fare)
            if fare <= 0:
                raise ValueError
        except (TypeError, ValueError):
            self._send_json(400, {"error": "fare must be a positive number"})
            return

        with closing(get_db_connection()) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    """
                    INSERT INTO routes (transport_type, source, destination, departure_time, fare)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (transport_type, source, destination, departure_time, fare),
                )
                route_id = cursor.lastrowid
                _create_seats_for_route(cursor, route_id)
                cursor.execute("COMMIT")
            except sqlite3.Error:
                if conn.in_transaction:
                    cursor.execute("ROLLBACK")
                self._send_json(500, {"error": "Failed to create route"})
                return

        self._send_json(
            201,
            {
                "route_id": route_id,
                "transport_type": transport_type,
                "source": source,
                "destination": destination,
                "departure_time": departure_time,
                "fare": fare,
                "seats_created": SEAT_COUNT,
            },
        )

    def _handle_admin_bookings(self) -> None:
        with closing(get_db_connection()) as conn:
            if not self._require_admin(conn):
                return
            rows = conn.execute(
                """
                SELECT
                    b.booking_id, b.pnr_number, b.user_id,
                    u.name AS user_name, u.email AS user_email,
                    b.route_id, r.transport_type, r.source, r.destination,
                    r.departure_time, r.fare, b.seat_number, b.status
                FROM bookings b
                JOIN users u ON b.user_id = u.user_id
                JOIN routes r ON b.route_id = r.route_id
                ORDER BY b.booking_id DESC
                """
            ).fetchall()
        self._send_json(200, [dict(row) for row in rows])

    def _handle_get_routes(self, qs: Dict[str, List[str]]) -> None:
        source = (qs.get("source", [""])[0] or "").strip()
        destination = (qs.get("destination", [""])[0] or "").strip()
        transport_type = (qs.get("transport_type", [""])[0] or "").strip()

        conditions: List[str] = []
        params: List[Any] = []
        if source:
            conditions.append("LOWER(r.source) LIKE LOWER(?)")
            params.append(f"%{source}%")
        if destination:
            conditions.append("LOWER(r.destination) LIKE LOWER(?)")
            params.append(f"%{destination}%")
        if transport_type:
            conditions.append("LOWER(r.transport_type) = LOWER(?)")
            params.append(transport_type)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"""
            SELECT
                r.route_id, r.transport_type, r.source, r.destination,
                r.departure_time, r.fare,
                SUM(CASE WHEN s.is_booked = 0 THEN 1 ELSE 0 END) AS available_seats
            FROM routes r
            LEFT JOIN seats s ON r.route_id = s.route_id
            {where_clause}
            GROUP BY r.route_id
            ORDER BY r.route_id ASC
        """
        with closing(get_db_connection()) as conn:
            rows = conn.execute(query, params).fetchall()
        self._send_json(200, [dict(row) for row in rows])

    def _handle_get_seats(self, route_id: int) -> None:
        with closing(get_db_connection()) as conn:
            route = conn.execute(
                "SELECT route_id FROM routes WHERE route_id = ?", (route_id,)
            ).fetchone()
            if route is None:
                self._send_json(404, {"error": "Route not found"})
                return
            seats = conn.execute(
                """
                SELECT seat_id, route_id, seat_number, is_booked
                FROM seats
                WHERE route_id = ?
                ORDER BY CAST(SUBSTR(seat_number, 2) AS INTEGER) ASC, seat_id ASC
                """,
                (route_id,),
            ).fetchall()
        self._send_json(200, [dict(seat) for seat in seats])

    def _handle_book(self) -> None:
        data, err = self._read_json()
        if err or data is None:
            self._send_json(err[0], {"error": err[1]})
            return

        try:
            user_id = int(data.get("user_id"))
            route_id = int(data.get("route_id"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Valid integer user_id and route_id are required"})
            return

        seat_number = str(data.get("seat_number", "")).strip().upper()
        if not seat_number:
            self._send_json(400, {"error": "seat_number is required"})
            return

        with closing(get_db_connection()) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN EXCLUSIVE")

                user = cursor.execute(
                    "SELECT user_id, name FROM users WHERE user_id = ?", (user_id,)
                ).fetchone()
                if user is None:
                    cursor.execute("ROLLBACK")
                    self._send_json(404, {"error": "User not found"})
                    return

                route = cursor.execute(
                    """
                    SELECT route_id, transport_type, source, destination, departure_time, fare
                    FROM routes WHERE route_id = ?
                    """,
                    (route_id,),
                ).fetchone()
                if route is None:
                    cursor.execute("ROLLBACK")
                    self._send_json(404, {"error": "Route not found"})
                    return

                seat = cursor.execute(
                    "SELECT is_booked FROM seats WHERE route_id = ? AND seat_number = ?",
                    (route_id, seat_number),
                ).fetchone()
                if seat is None:
                    cursor.execute("ROLLBACK")
                    self._send_json(404, {"error": "Seat not found for this route"})
                    return

                if seat["is_booked"] == 1:
                    cursor.execute("ROLLBACK")
                    self._send_json(409, {"error": "Seat already booked"})
                    return

                cursor.execute(
                    "UPDATE seats SET is_booked = 1 WHERE route_id = ? AND seat_number = ?",
                    (route_id, seat_number),
                )
                pnr_number = _generate_unique_pnr(cursor)
                cursor.execute(
                    """
                    INSERT INTO bookings (pnr_number, user_id, route_id, seat_number, status)
                    VALUES (?, ?, ?, ?, 'Confirmed')
                    """,
                    (pnr_number, user_id, route_id, seat_number),
                )
                booking_id = cursor.lastrowid
                cursor.execute("COMMIT")

                self._send_json(
                    201,
                    {
                        "booking_id": booking_id,
                        "pnr_number": pnr_number,
                        "user_id": user["user_id"],
                        "user_name": user["name"],
                        "route_id": route["route_id"],
                        "transport_type": route["transport_type"],
                        "source": route["source"],
                        "destination": route["destination"],
                        "departure_time": route["departure_time"],
                        "fare": route["fare"],
                        "seat_number": seat_number,
                        "status": "Confirmed",
                    },
                )
            except sqlite3.Error:
                if conn.in_transaction:
                    cursor.execute("ROLLBACK")
                self._send_json(500, {"error": "Booking failed due to a database error"})

    def _handle_cancel(self) -> None:
        data, err = self._read_json()
        if err or data is None:
            self._send_json(err[0], {"error": err[1]})
            return

        pnr_number = str(data.get("pnr_number", "")).strip().upper()
        if not pnr_number:
            self._send_json(400, {"error": "pnr_number is required"})
            return

        with closing(get_db_connection()) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN EXCLUSIVE")
                booking = cursor.execute(
                    """
                    SELECT booking_id, pnr_number, user_id, route_id, seat_number, status
                    FROM bookings WHERE pnr_number = ?
                    """,
                    (pnr_number,),
                ).fetchone()

                if booking is None:
                    cursor.execute("ROLLBACK")
                    self._send_json(404, {"error": "Booking not found"})
                    return

                if booking["status"] == "Cancelled":
                    cursor.execute("ROLLBACK")
                    self._send_json(400, {"error": "Booking is already cancelled"})
                    return

                cursor.execute(
                    "UPDATE bookings SET status = 'Cancelled' WHERE pnr_number = ?",
                    (pnr_number,),
                )
                cursor.execute(
                    "UPDATE seats SET is_booked = 0 WHERE route_id = ? AND seat_number = ?",
                    (booking["route_id"], booking["seat_number"]),
                )
                cursor.execute("COMMIT")

                self._send_json(
                    200,
                    {
                        "message": "Booking cancelled successfully",
                        "booking_id": booking["booking_id"],
                        "pnr_number": booking["pnr_number"],
                        "route_id": booking["route_id"],
                        "seat_number": booking["seat_number"],
                        "status": "Cancelled",
                    },
                )
            except sqlite3.Error:
                if conn.in_transaction:
                    cursor.execute("ROLLBACK")
                self._send_json(500, {"error": "Cancellation failed due to a database error"})

    def _handle_get_booking(self, pnr_number: str) -> None:
        clean_pnr = pnr_number.strip().upper()
        with closing(get_db_connection()) as conn:
            booking = conn.execute(
                """
                SELECT
                    b.booking_id, b.pnr_number, b.user_id,
                    u.name AS user_name, u.email AS user_email,
                    b.route_id, r.transport_type, r.source, r.destination,
                    r.departure_time, r.fare, b.seat_number, b.status
                FROM bookings b
                JOIN users u ON b.user_id = u.user_id
                JOIN routes r ON b.route_id = r.route_id
                WHERE b.pnr_number = ?
                """,
                (clean_pnr,),
            ).fetchone()

        if booking is None:
            self._send_json(404, {"error": "Booking not found"})
            return

        self._send_json(200, dict(booking))


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def main() -> None:
    init_db()
    port = int(os.environ.get("PORT", "3000"))
    server = ReusableThreadingHTTPServer(("0.0.0.0", port), BookingRequestHandler)
    print(f"RailBus Transit preview server running on http://0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
