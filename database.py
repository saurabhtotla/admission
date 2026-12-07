"""Supabase (PostgreSQL) data-access layer matching the migrated Dnyansagar schema.

Drop-in replacement for the SQLite version of database.py. Public function
names, arguments and return shapes are unchanged, so the Streamlit app works
the same way.

Tables used as-is:
  student_details, payment_details, payment_method_master, master_seat_table

Configuration (environment variable OR .streamlit/secrets.toml):
  SUPABASE_DB_URL     Postgres connection string from Supabase
                      (Project Settings -> Database -> Connection string).
  SUPABASE_DB_SCHEMA  Optional, defaults to "public".
  DB_POOL_MAX_SIZE    Optional, defaults to 5.

Notes
-----
* Mixed-case column names (isActive, withdrawDate, studentId) are written as
  quoted identifiers, because the Supabase schema was created with identical
  (case-preserved) names.
* get_connection() returns an object that behaves like the old sqlite3
  connection: conn.execute(sql, params) with "?" placeholders, rows that support
  row["col"], row[0], dict(row) and tuple(row), cursor.rowcount and
  cursor.description. Date/timestamp values come back as ISO strings and
  NUMERIC values as int/float, exactly as SQLite returned them.
"""
import os
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

import psycopg
from psycopg_pool import ConnectionPool


# Exception type the app catches (replacement for sqlite3.Error).
DatabaseError = psycopg.Error


# -------------------- Configuration --------------------
def _read_setting(name, default=None):
    value = os.getenv(name)
    if value:
        return value
    try:
        import streamlit as st
        value = st.secrets.get(name)
    except Exception:
        value = None
    return value if value else default


DB_SCHEMA = _read_setting("SUPABASE_DB_SCHEMA", "public")


# -------------------- Local time zone --------------------
# The SQLite app ran on a local PC, so date.today() / datetime.now() used local
# time. Streamlit Community Cloud servers run in UTC, which would shift "today"
# (payment date defaults, current-month remaining fees, reports) around midnight.
# Pin the process time zone so the deployed app behaves like the local one.
# This module is imported by the app before any date is computed.
APP_TIMEZONE = _read_setting("APP_TIMEZONE", "Asia/Kolkata")
if APP_TIMEZONE and hasattr(time, "tzset"):  # tzset exists on Linux (Streamlit Cloud)
    os.environ["TZ"] = APP_TIMEZONE
    time.tzset()


# -------------------- sqlite3-compatible rows --------------------
def _normalize(value):
    """Return values in the same Python types the SQLite version produced."""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, memoryview):
        return bytes(value)
    return value


class Row(tuple):
    """Equivalent of sqlite3.Row: index by position or column name, dict(row) works."""

    def __new__(cls, values, keys, index):
        obj = super().__new__(cls, values)
        obj._keys = keys
        obj._index = index
        return obj

    def keys(self):
        return list(self._keys)

    def __getitem__(self, key):
        if isinstance(key, str):
            return tuple.__getitem__(self, self._index[key])
        return tuple.__getitem__(self, key)


def _row_factory(cursor):
    description = cursor.description
    if description is None:
        return tuple
    keys = [column.name for column in description]
    index = {}
    for position, key in enumerate(keys):
        index.setdefault(key, position)

    def make_row(values):
        return Row([_normalize(v) for v in values], keys, index)

    return make_row


def _to_pg(sql):
    """Convert sqlite-style "?" placeholders to psycopg "%s"."""
    return sql.replace("%", "%%").replace("?", "%s")


class _Connection:
    """Thin wrapper so existing conn.execute(...) calls keep working."""

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql, params=None):
        cursor = self._raw.cursor(row_factory=_row_factory)
        if params:
            cursor.execute(_to_pg(sql), tuple(params))
        else:
            cursor.execute(sql)
        return cursor


# -------------------- Connection pool --------------------
_POOL = None
_POOL_LOCK = threading.Lock()
_IDLE_CHECK_SECONDS = 60
_LAST_CHECKOUT = {}  # id(connection) -> monotonic time it was last handed out


def _check_if_idle(conn):
    """Ping the server only if this connection has been unused for a while."""
    now = time.monotonic()
    if now - _LAST_CHECKOUT.get(id(conn), 0.0) > _IDLE_CHECK_SECONDS:
        ConnectionPool.check_connection(conn)
    _LAST_CHECKOUT[id(conn)] = now


def _get_pool():
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                db_url = _read_setting("SUPABASE_DB_URL")
                if not db_url:
                    raise RuntimeError(
                        "SUPABASE_DB_URL is not set. Add it as an environment variable "
                        "or in .streamlit/secrets.toml."
                    )
                if not db_url.startswith(("postgresql://", "postgres://")):
                    raise RuntimeError(
                        "SUPABASE_DB_URL must be the Postgres connection string "
                        "(starts with postgresql://), not the Supabase API URL (https://...). "
                        "Get it from Supabase -> Connect -> Session pooler."
                    )
                # Test the credentials ONCE before creating the pool. The pool
                # retries failed logins in the background, and repeated
                # authentication failures make the Supabase pooler block this
                # machine (ECIRCUITBREAKER). A single test fails fast instead.
                try:
                    psycopg.connect(db_url, connect_timeout=10, prepare_threshold=None).close()
                except psycopg.Error as exc:
                    raise DatabaseError(f"Could not connect to Supabase: {exc}") from exc
                _POOL = ConnectionPool(
                    conninfo=db_url,
                    min_size=1,
                    max_size=int(_read_setting("DB_POOL_MAX_SIZE", "5")),
                    # prepare_threshold=None keeps it compatible with the
                    # Supabase transaction pooler (port 6543).
                    kwargs={"prepare_threshold": None},
                    # Health-check only connections that sat idle for a while,
                    # instead of an extra network round trip before every query.
                    check=_check_if_idle,
                    max_idle=300,
                    max_lifetime=1800,
                    timeout=30,
                    open=True,
                )
    return _POOL


@contextmanager
def get_connection():
    """Commit on success, roll back on error, return connection to the pool."""
    with _get_pool().connection() as raw:
        yield _Connection(raw)


# -------------------- Schema validation --------------------
_SCHEMA_VALIDATED = False


def initialize_database():
    """Validate the migrated schema in Supabase; do not create parallel legacy tables."""
    global _SCHEMA_VALIDATED
    if _SCHEMA_VALIDATED:
        return
    required = {
        "student_details": {"id", "student_name", "mobile", "address", "admission_date",
                            "education", "image", "gender", "time_slot", "isActive", "withdrawDate"},
        "payment_details": {"id", "payment_date", "studentId", "payment_method", "amount",
                            "payment_of_month", "comment", "is_message_sent"},
        "payment_method_master": {"id", "method"},
        "master_seat_table": {"id", "seat_no", "student_id"},
    }
    with get_connection() as conn:
        for table, expected_columns in required.items():
            rows = conn.execute(
                """SELECT column_name FROM information_schema.columns
                   WHERE table_schema = ? AND table_name = ?""",
                (DB_SCHEMA, table),
            ).fetchall()
            if not rows:
                raise DatabaseError(
                    f"Required table '{table}' is missing in Supabase schema '{DB_SCHEMA}'. "
                    "The app expects the migrated schema, not a newly-created legacy schema."
                )
            actual = {row["column_name"] for row in rows}
            missing = expected_columns - actual
            if missing:
                lowered = {c.lower() for c in actual}
                hint = ""
                if any(m.lower() in lowered for m in missing):
                    hint = (" (columns exist in lowercase - recreate them with quoted, "
                            "case-preserved names, e.g. \"isActive\")")
                raise DatabaseError(
                    f"Table '{table}' is missing columns: {', '.join(sorted(missing))}{hint}"
                )
    _SCHEMA_VALIDATED = True


# -------------------- Payment methods --------------------
def _method_id(conn, method, create=True):
    value = str(method or "").strip()
    if not value:
        raise ValueError("Please select a payment method.")
    # Accept an existing method ID as well as a display label.
    if value.isdigit():
        row = conn.execute("SELECT id FROM payment_method_master WHERE id=?", (int(value),)).fetchone()
        if row:
            return int(row["id"])
    row = conn.execute(
        "SELECT id FROM payment_method_master WHERE lower(trim(method))=lower(trim(?)) LIMIT 1",
        (value,),
    ).fetchone()
    if row:
        return int(row["id"])
    if not create:
        raise ValueError(f"Payment method '{value}' is not present in payment_method_master.")
    row = conn.execute(
        "INSERT INTO payment_method_master(method) VALUES (?) RETURNING id", (value,)
    ).fetchone()
    return int(row["id"])


def get_or_create_payment_method_id(conn, method):
    """Used by app.py when updating a payment; caller owns the connection."""
    return _method_id(conn, method, create=True)


def _method_name(conn, method_id):
    if method_id is None:
        return ""
    row = conn.execute("SELECT method FROM payment_method_master WHERE id=?", (method_id,)).fetchone()
    return str(row["method"]) if row and row["method"] is not None else str(method_id)


# -------------------- Students --------------------
def get_students():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT s.id, s.student_name, s.mobile, s.address, s.admission_date,
                   s.education, s.gender, s.time_slot, s."isActive",
                   (SELECT seat_no FROM master_seat_table m
                    WHERE m.student_id=s.id ORDER BY m.id DESC LIMIT 1) AS seat_no
            FROM student_details s WHERE s."isActive" = 1
            ORDER BY lower(s.student_name)
        """).fetchall()
        return [tuple(row) for row in rows]


def get_all_students():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT s.id, s.student_name, s.mobile, s.address, s.admission_date,
                   s.education, s.gender, s.time_slot, s."isActive",
                   (SELECT seat_no FROM master_seat_table m
                    WHERE m.student_id=s.id ORDER BY m.id DESC LIMIT 1) AS seat_no
            FROM student_details s
            ORDER BY lower(s.student_name)
        """).fetchall()
        return [tuple(row) for row in rows]


def get_active_student_names():
    with get_connection() as conn:
        names = conn.execute("""
            SELECT student_name FROM student_details
            WHERE COALESCE("isActive", 1)=1
            ORDER BY lower(student_name)
        """).fetchall()
        return ("-",) + tuple(row["student_name"] for row in names)


def get_active_student_names_mobile():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT student_name, mobile
            FROM student_details
            WHERE COALESCE("isActive", 1) = 1
            ORDER BY lower(student_name)
        """).fetchall()

        return rows


def get_student(name):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT id, student_name AS name, mobile, address, admission_date,
                   education, image AS photo, gender, time_slot,
                   COALESCE("isActive", 1) AS active, "withdrawDate"
            FROM student_details
            WHERE student_name = ?
            ORDER BY id DESC LIMIT 1
        """, (name,)).fetchone()
        return dict(row) if row else None


def add_student(name, mobile, address, admission_date, education, gender, time_slot, photo_bytes=None, seat_number=None):
    if not str(name).strip():
        raise ValueError("Student name is required.")
    with get_connection() as conn:
        if seat_number is not None:
            _assign_seat(conn, int(seat_number), str(name).strip())
        conn.execute("""
            INSERT INTO student_details
                (student_name, mobile, address, admission_date, education, image,
                 gender, time_slot, "isActive", "withdrawDate")
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL)
        """, (
            str(name).strip(), str(mobile).strip(), str(address or "").strip(),
            admission_date.isoformat() if hasattr(admission_date, "isoformat") else str(admission_date),
            str(education or "").strip(), photo_bytes, str(gender), str(time_slot),
        ))


def update_student(student_id, name, mobile, address, admission_date, education, gender, time_slot, active, photo_bytes):
    if not str(name).strip():
        raise ValueError("Student name is required.")
    with get_connection() as conn:
        existing = conn.execute("SELECT id, student_name FROM student_details WHERE id=?", (int(student_id),)).fetchone()
        if not existing:
            raise ValueError("Student record was not found.")
        withdraw_date = None if active else date.today().isoformat()
        if not active:
            _release_student_seats(conn, existing["student_name"], str(name).strip())
        conn.execute("""
            UPDATE student_details
            SET student_name=?, mobile=?, address=?, admission_date=?, education=?, gender=?, time_slot=?,
                "isActive"=?, "withdrawDate"=?, image=?
            WHERE id=?
        """, (
            str(name).strip(), str(mobile).strip(), str(address or "").strip(),
            admission_date.isoformat() if hasattr(admission_date, "isoformat") else str(admission_date),
            str(education or "").strip(), str(gender), str(time_slot),
            1 if active else 0, withdraw_date, photo_bytes, int(student_id),
        ))


# -------------------- Payments --------------------
def add_payment(payment_date, student_name, method, amount, comment, payment_month):
    if float(amount) <= 0:
        raise ValueError("Payment amount must be greater than zero.")
    if not str(payment_month).strip():
        raise ValueError("Payment month is required.")
    with get_connection() as conn:
        student = conn.execute(
            "SELECT id FROM student_details WHERE student_name=? ORDER BY id DESC LIMIT 1",
            (student_name,),
        ).fetchone()
        if not student:
            raise ValueError("Selected student was not found.")
        method_id = _method_id(conn, method, create=True)
        conn.execute("""
            INSERT INTO payment_details
                (payment_date, "studentId", payment_method, amount, payment_of_month, comment, is_message_sent)
            VALUES (?, ?, ?, ?, ?, ?, 0)
        """, (
            payment_date.isoformat() if hasattr(payment_date, "isoformat") else str(payment_date),
            int(student["id"]), method_id, int(round(float(amount))),
            str(payment_month).strip(), str(comment or "").strip(),
        ))


def _payment_rows(where_sql="", params=(), limit=None, order_sql="p.payment_date DESC, p.id DESC"):
    sql = """
        SELECT p.id, p.payment_date, COALESCE(s.student_name, '[Student not found]') AS student_name,
               COALESCE(pm.method, CAST(p.payment_method AS TEXT)) AS method,
               p.amount, p.payment_of_month, COALESCE(p.comment, '') AS comment
        FROM payment_details p
        LEFT JOIN student_details s ON s.id=p."studentId"
        LEFT JOIN payment_method_master pm ON pm.id=p.payment_method
    """
    if where_sql:
        sql += " WHERE " + where_sql
    sql += " ORDER BY " + order_sql
    if limit is not None:
        sql += " LIMIT ?"
        params = tuple(params) + (int(limit),)
    with get_connection() as conn:
        return [tuple(row) for row in conn.execute(sql, tuple(params)).fetchall()]


def get_recent_payments(limit=10):
    return _payment_rows(limit=limit, order_sql="p.id DESC")


def get_student_payments(student_name):
    return _payment_rows("s.student_name = ?", (student_name,))


# -------------------- Seats --------------------
SEAT_AVAILABLE = "Available"
SEAT_OCCUPIED = "Occupied"


def get_available_seats():
    """Seat numbers marked available in seat_status."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT seat_number FROM seat_status WHERE (trim(status))=? AND seat_number IS NOT NULL ORDER BY seat_number",
            (SEAT_AVAILABLE,),
        ).fetchall()
        return [int(row["seat_number"]) for row in rows]


def _assign_seat(conn, seat_number, student_name):
    """Mark seat occupied and assign it to student; caller owns the transaction."""
    row = conn.execute(
        "SELECT status FROM seat_status WHERE seat_number=? FOR UPDATE", (seat_number,)
    ).fetchone()
    if not row or str(row["status"] or "").strip().lower() != SEAT_AVAILABLE:
        raise ValueError(f"Seat {seat_number} is no longer available. Please pick another seat.")
    conn.execute(
        "UPDATE seat_status SET status=?, updated_at=now() WHERE seat_number=?",
        (SEAT_OCCUPIED, seat_number),
    )
    conn.execute("""
        INSERT INTO seat_assignments (seat_number, student_name, updated_at)
        VALUES (?, ?, now())
        ON CONFLICT (seat_number) DO UPDATE
        SET student_name=EXCLUDED.student_name, updated_at=EXCLUDED.updated_at
    """, (seat_number, student_name))


def _release_student_seats(conn, *student_names):
    """Clear the student's seat assignment(s) and mark those seats available."""
    names = [n for n in {str(n).strip() for n in student_names if n} if n]
    if not names:
        return
    placeholders = ", ".join("?" for _ in names)
    seats = conn.execute(
        f"UPDATE seat_assignments SET student_name=NULL, updated_at=now() "
        f"WHERE student_name IN ({placeholders}) AND seat_number IS NOT NULL RETURNING seat_number",
        tuple(names),
    ).fetchall()
    for row in seats:
        conn.execute("""
            INSERT INTO seat_status (seat_number, status, updated_at)
            VALUES (?, ?, now())
            ON CONFLICT (seat_number) DO UPDATE
            SET status=EXCLUDED.status, updated_at=EXCLUDED.updated_at
        """, (int(row["seat_number"]), SEAT_AVAILABLE))


def get_all_seats():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT m.student_id, s.student_name, m.seat_no
            FROM master_seat_table m
            LEFT JOIN student_details s ON s.id=m.student_id
            ORDER BY m.seat_no
        """).fetchall()
        return [tuple(row) for row in rows]


def update_seat(student_id, seat_number):
    with get_connection() as conn:
        conn.execute("DELETE FROM master_seat_table WHERE student_id=?", (int(student_id),))
        if seat_number is None or str(seat_number).strip() == "":
            return
        try:
            seat_no = int(str(seat_number).strip())
        except ValueError as exc:
            raise ValueError("Seat number must be a whole number.") from exc
        next_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM master_seat_table").fetchone()["next_id"]
        conn.execute(
            "INSERT INTO master_seat_table(id, seat_no, student_id) VALUES (?, ?, ?)",
            (int(next_id), seat_no, int(student_id)),
        )


# -------------------- Messaging helpers --------------------
def getAllPaymentDetails():
    """Return payments for active students whose receipt message is not sent.

    Column order matches the original procedure:
    id, payment_date, amount, method, student_name, mobile,
    is_message_sent, payment_of_month, comment, admission_date.
    """
    sql = """
        SELECT
            pd.id,
            pd.payment_date,
            pd.amount,
            pmm.method AS method,
            sd.student_name,
            sd.mobile,
            pd.is_message_sent,
            pd.payment_of_month,
            pd.comment,
            sd.admission_date
        FROM payment_details AS pd
        LEFT JOIN payment_method_master AS pmm
            ON pd.payment_method = pmm.id
        LEFT JOIN student_details AS sd
            ON sd.id = pd."studentId"
        WHERE COALESCE(sd."isActive", 0) = 1
          AND COALESCE(pd.is_message_sent, 0) = 0
        ORDER BY pd.payment_date DESC, pd.id DESC
    """
    with get_connection() as db:
        rows = db.execute(sql).fetchall()
        return [tuple(row) for row in rows]


def updateMessageSentFlagInDB(id):
    try:
        with get_connection() as conn:
            cursor = conn.execute(
                "UPDATE payment_details SET is_message_sent = 1 WHERE id = ?",
                (int(id),)
            )
            return cursor.rowcount > 0

    except Exception as e:
        print(f"Error updating message sent flag: {e}")
        return False


def send_msg(driver, message, receiver):
    # Imported lazily: selenium is only needed when this helper is run locally
    # with Chrome, so it is not installed on Streamlit Cloud.
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys

    try:
        handles = driver.window_handles
        if not handles:
            print("No Chrome window is open.")
            return 0

        driver.switch_to.window(handles[-1])
        driver.get(f"https://web.whatsapp.com/send?phone={receiver}")

        input_box = WebDriverWait(driver, 60).until(
            expected_conditions.element_to_be_clickable(
                (By.CSS_SELECTOR, 'footer [contenteditable="true"]')
            )
        )

        input_box.click()

        # Type line breaks without sending separate messages
        lines = message.splitlines()
        for i, line in enumerate(lines):
            if i > 0:
                input_box.send_keys(Keys.SHIFT, Keys.ENTER)
            if line:
                input_box.send_keys(line)

        # Send the complete message only once
        input_box.send_keys(Keys.ENTER)

        return 1

    except Exception as e:
        print(f"WhatsApp message failed: {type(e).__name__}: {e}")
        return 0


# -------------------- Current-month remaining fees --------------------
def getCurrentMonthPaymentRemainingDetails_v1():
    """Active students whose due date (admission day-of-month in the current
    month) has arrived and who have no payment dated in the current month.

    "Today" is taken from this machine's local clock (same as SQLite's
    'now','localtime'), not the database server's UTC clock. If the admission
    day does not exist in the current month (e.g. 31st in a 30-day month) the
    due date is NULL and the student is excluded, matching SQLite's date().
    """
    try:
        with get_connection() as conn:
            sql = """
                SELECT student_name, mobile, admission_date, due_date, "isActive"
                FROM (
                    SELECT
                        s.id,
                        s.student_name,
                        s.mobile,
                        s.admission_date,
                        CASE
                            WHEN EXTRACT(DAY FROM s.admission_date::date)::int
                                 <= EXTRACT(DAY FROM (date_trunc('month', ref.today)
                                                      + INTERVAL '1 month - 1 day'))::int
                            THEN make_date(EXTRACT(YEAR FROM ref.today)::int,
                                           EXTRACT(MONTH FROM ref.today)::int,
                                           EXTRACT(DAY FROM s.admission_date::date)::int)
                        END AS due_date,
                        s."isActive",
                        ref.today
                    FROM student_details s
                    CROSS JOIN (SELECT ?::date AS today) ref
                    WHERE s."isActive" = 1
                ) d
                WHERE NOT EXISTS (
                      SELECT 1
                      FROM payment_details p
                      WHERE p."studentId" = d.id
                        AND date_trunc('month', p.payment_date::date) = date_trunc('month', d.today)
                  )
                  AND d.due_date <= d.today
                ORDER BY d.due_date
            """

            cursor = conn.execute(sql, (date.today().isoformat(),))
            rows = [tuple(row) for row in cursor.fetchall()]
            column_names = [description[0] for description in cursor.description]

            return rows, column_names

    except Exception as e:
        print(f"Error fetching remaining payment details: {e}")
        return [], []