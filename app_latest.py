import logging
import html
import re
import os
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import streamlit as st
import extra_streamlit_components as stx
from PIL import Image, ImageFile, UnidentifiedImageError

from database import (
    add_payment,
    add_student,
    get_active_student_names,
    get_all_seats,
    get_available_seats,
    get_recent_payments,
    get_student,
    get_student_payments,
    get_students,
    initialize_database,
    update_seat,
    update_student,
    get_connection,
    get_or_create_payment_method_id,
    getCurrentMonthPaymentRemainingDetails_v1,
    get_all_students,
    DatabaseError,
)


# -------------------- Persistent Login --------------------
import hmac
import hashlib
import time

st.set_page_config(page_title="Dnyansagar Abhyasika", page_icon="🔐", layout="wide")

COOKIE_NAME = "dnyansagar_auth"
COOKIE_DAYS = 7
EXPECTED_USERNAME = os.getenv("APP_USERNAME", "admin")
EXPECTED_PASSWORD = os.getenv("APP_PASSWORD", "admin123")
# Set APP_SECRET_KEY to a long random secret on the server. The fallback keeps
# the app usable, but a server-specific secret is strongly recommended.
TOKEN_SECRET = os.getenv("APP_SECRET_KEY", EXPECTED_PASSWORD + "|DnyansagarAbhyasika|change-this-secret")


def make_auth_token(username: str) -> str:
    expires = int(time.time()) + COOKIE_DAYS * 24 * 60 * 60
    payload = f"{username}|{expires}"
    signature = hmac.new(TOKEN_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{signature}"


def valid_auth_token(token) -> bool:
    if not isinstance(token, str):
        return False
    try:
        username, expires_text, supplied_signature = token.rsplit("|", 2)
        expires = int(expires_text)
        payload = f"{username}|{expires_text}"
        expected_signature = hmac.new(TOKEN_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return (
            hmac.compare_digest(username, EXPECTED_USERNAME)
            and hmac.compare_digest(supplied_signature, expected_signature)
            and expires > int(time.time())
        )
    except (ValueError, TypeError):
        return False


def login_screen(cookie_manager):
    st.markdown("""
        <style>
        .login-title { text-align: center; font-size: 1.7rem; font-weight: 700; }
        .login-subtitle { text-align: center; color: #777; margin-bottom: 1.4rem; }
        </style>
    """, unsafe_allow_html=True)
    st.markdown('<div class="login-title">🔐 Dnyansagar Abhyasika</div>', unsafe_allow_html=True)
    st.markdown('<div class="login-subtitle">Student & Fees Management</div>', unsafe_allow_html=True)
    with st.form("login_form"):
        username = st.text_input("Username", placeholder="Enter username")
        password = st.text_input("Password", type="password", placeholder="Enter password")
        submitted = st.form_submit_button("Login", use_container_width=True)
    if submitted:
        if hmac.compare_digest(username.strip(), EXPECTED_USERNAME) and hmac.compare_digest(password, EXPECTED_PASSWORD):
            token = make_auth_token(EXPECTED_USERNAME)
            cookie_manager.set(
                COOKIE_NAME,
                token,
                expires_at=datetime.now(timezone.utc) + timedelta(days=COOKIE_DAYS),
                key="set_auth_cookie",
            )
            st.session_state["authenticated"] = True
            st.rerun()
        else:
            st.error("Invalid username or password.")


# CookieManager stores a signed, expiring token in the browser. This lets the
# login survive refreshes and browser reconnects without storing the password.
cookie_manager = stx.CookieManager(key="dnyansagar_cookie_manager")
cookies = cookie_manager.get_all()
if cookies is None:
    st.stop()  # wait for the browser cookie component to initialize

if "authenticated" not in st.session_state:
    st.session_state["authenticated"] = valid_auth_token(cookies.get(COOKIE_NAME))

if not st.session_state["authenticated"]:
    login_screen(cookie_manager)
    st.stop()

with st.sidebar:
    st.success("Logged in")
    if st.button("Logout", use_container_width=True):
        st.session_state["authenticated"] = False
        try:
            cookie_manager.delete(COOKIE_NAME, key="delete_auth_cookie")
        finally:
            st.rerun()
# ------------------ End Persistent Login ------------------


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
PHOTO_DIR = Path(os.getenv("PHOTO_STORAGE_PATH", str(BASE_DIR / "photos")))
PHOTO_DIR.mkdir(parents=True, exist_ok=True)

initialize_database()

def safe_photo(uploaded_file):
    """Convert uploaded image to a compact JPEG byte string."""
    if uploaded_file is None:
        return None
    try:
        with Image.open(BytesIO(uploaded_file.getvalue())) as image:
            image = image.convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=80, optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("Please upload a valid JPG or PNG image.") from exc

def show_table(rows, columns):
    return pd.DataFrame(rows, columns=columns)


def whatsapp_url(mobile, message=""):
    """Build a WhatsApp click-to-chat URL with an optional prefilled message."""
    digits = re.sub(r"\D", "", str(mobile or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 10:
        digits = "91" + digits
    elif len(digits) == 11 and digits.startswith("0"):
        digits = "91" + digits[1:]
    if len(digits) < 10:
        return None
    url = f"https://wa.me/{digits}"
    if message:
        url += "?text=" + quote(message, safe="")
    return url


def render_clickable_student_table(df, student_col, mobile_col, message_builder=None, row_style=None):
    """Render a compact HTML table where each student name opens WhatsApp with a prefilled message.

    row_style: optional function(row) -> CSS string (or "") applied to that row.
    """
    if df.empty:
        st.info("No records to display.")
        return
    headers = "".join(f"<th>{html.escape(str(col))}</th>" for col in df.columns)
    body_rows = []
    for _, row in df.iterrows():
        cells = []
        for col in df.columns:
            value = row[col]
            display = "—" if pd.isna(value) or str(value).strip() == "" else str(value)
            if col == student_col:
                message = message_builder(row) if message_builder else ""
                url = whatsapp_url(row[mobile_col], message)
                safe_name = html.escape(display)
                if url:
                    display = f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{safe_name}</a>'
                else:
                    display = safe_name
            else:
                display = html.escape(display)
            cells.append(f"<td>{display}</td>")
        style = row_style(row) if row_style else ""
        style_attr = f' style="{html.escape(style, quote=True)}"' if style else ""
        body_rows.append(f"<tr{style_attr}>" + "".join(cells) + "</tr>")
    table_html = (
        '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse">'
        f'<thead><tr>{headers}</tr></thead><tbody>{"".join(body_rows)}</tbody></table></div>'
        '<style>table th,table td{padding:8px 10px;text-align:left;border-bottom:1px solid #ddd;}'
        'table th{font-weight:600;} table a{text-decoration:underline;}</style>'
    )
    st.markdown(table_html, unsafe_allow_html=True)

# Keep payment editing/deletion inside app.py so only this file needs replacing.
def get_payment(payment_id):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT p.id, p."studentId" AS student_id, p.payment_date,
                   s.student_name AS name,
                   COALESCE(pm.method, CAST(p.payment_method AS TEXT)) AS method,
                   p.amount, p.payment_of_month AS payment_month, p.comment
            FROM payment_details p
            LEFT JOIN student_details s ON s.id = p."studentId"
            LEFT JOIN payment_method_master pm ON pm.id = p.payment_method
            WHERE p.id = ?
        """, (int(payment_id),)).fetchone()
        return dict(row) if row else None

def update_payment(payment_id, student_id, payment_date, method, amount, payment_month, comment):
    if float(amount) <= 0:
        raise ValueError("Payment amount must be greater than zero.")
    if not str(payment_month).strip():
        raise ValueError("Payment month is required.")
    with get_connection() as conn:
        if not conn.execute("SELECT id FROM student_details WHERE id = ?", (int(student_id),)).fetchone():
            raise ValueError("Selected student was not found.")
        method_id = get_or_create_payment_method_id(conn, method)
        cursor = conn.execute("""
            UPDATE payment_details
            SET "studentId"=?, payment_date=?, payment_method=?, amount=?,
                payment_of_month=?, comment=?
            WHERE id=?
        """, (int(student_id), payment_date.isoformat(), method_id, float(amount),
              str(payment_month).strip(), str(comment).strip(), int(payment_id)))
        if cursor.rowcount == 0:
            raise ValueError("Payment record was not found.")

def delete_payment(payment_id):
    with get_connection() as conn:
        cursor = conn.execute("DELETE FROM payment_details WHERE id = ?", (int(payment_id),))
        if cursor.rowcount == 0:
            raise ValueError("Payment record was not found.")

def render_payment_management(rows, key_prefix, title="Payment History", whatsapp_links=False):
    """Show records and provide ID-based edit/delete controls."""
    st.subheader(title)
    if not rows:
        st.info("No payments recorded yet.")
        return
    columns = ["ID", "Payment Date", "Student", "Method", "Amount", "Payment Month", "Comment"]
    payment_df = show_table(rows, columns)
    if whatsapp_links:
        # Only the payments shown, plus their students' per-month totals: 1 connection, 2 queries.
        shown_ids = [int(row[0]) for row in rows]
        id_marks = ",".join("?" for _ in shown_ids)
        with get_connection() as conn:
            mobile_rows = conn.execute(
                f"""SELECT p.id AS payment_id, p."studentId" AS student_id, s.mobile AS mobile,
                          COALESCE(p.is_message_sent, 0) AS is_message_sent
                   FROM payment_details p LEFT JOIN student_details s ON s.id = p."studentId"
                   WHERE p.id IN ({id_marks})
                """,
                shown_ids,
            ).fetchall()
            shown_student_ids = sorted({int(r["student_id"]) for r in mobile_rows if r["student_id"] is not None})
            month_totals = {}
            if shown_student_ids:
                sid_marks = ",".join("?" for _ in shown_student_ids)
                for r in conn.execute(
                    f"""SELECT "studentId" AS student_id, payment_of_month, COALESCE(SUM(amount), 0) AS total_paid
                        FROM payment_details WHERE "studentId" IN ({sid_marks})
                        GROUP BY "studentId", payment_of_month""",
                    shown_student_ids,
                ).fetchall():
                    month_totals[(int(r["student_id"]), r["payment_of_month"])] = float(r["total_paid"] or 0)
        payment_info = {
            int(r["payment_id"]): {
                "student_id": r["student_id"],
                "mobile": r["mobile"],
                "is_message_sent": int(r["is_message_sent"] or 0),
            }
            for r in mobile_rows
        }
        payment_df["Mobile"] = payment_df["ID"].map(lambda payment_id: payment_info.get(int(payment_id), {}).get("mobile"))
        payment_df["WhatsApp Message Sent"] = payment_df["ID"].map(
            lambda payment_id: "Sent" if payment_info.get(int(payment_id), {}).get("is_message_sent", 0) else "Not sent"
        )

        def fee_amount_for_payment_date(payment_date_value):
            """Apply the configured fee tier using the payment date's day of month."""
            try:
                day = pd.to_datetime(payment_date_value).day
            except (ValueError, TypeError):
                day = 1
            if day <= 3:
                return 600.0
            if day <= 10:
                return 650.0
            if day <= 15:
                return 700.0
            return 800.0

        def payment_received_message(row):
            student_name = str(row.get("Student", "")).strip()
            payment_month = str(row.get("Payment Month", "")).strip()
            if not payment_month or payment_month.lower() == "nan":
                payment_month = str(row.get("Payment Date", "")).strip()
            amount = float(row.get("Amount", 0) or 0)
            transaction_id = str(row.get("ID", "")).strip()
            info = payment_info.get(int(row.get("ID", 0)), {})
            student_id = info.get("student_id")
            total_paid = amount
            if student_id is not None and payment_month:
                try:
                    total_paid = month_totals.get((int(student_id), payment_month), 0.0)
                except (TypeError, ValueError):
                    total_paid = amount
            applicable_fee = fee_amount_for_payment_date(row.get("Payment Date"))
            outstanding = max(0.0, applicable_fee - total_paid)
            try:
                paid_date = pd.to_datetime(row.get("Payment Date")).date()
                next_payment_date = date(paid_date.year + (paid_date.month == 12), (paid_date.month % 12) + 1, 1)
                next_payment_text = next_payment_date.strftime("%d-%b-%Y").lstrip("0")
            except (ValueError, TypeError):
                today = date.today()
                next_payment_date = date(today.year + (today.month == 12), (today.month % 12) + 1, 1)
                next_payment_text = next_payment_date.strftime("%d-%b-%Y").lstrip("0")
            return (
                f"{student_name},\n"
                f"This is an automated message to inform you that we have received your {payment_month} month "
                f"{str(row.get('Method', '')).strip().lower()} payment of ₹{amount:,.0f}.\n"
                f"Your payment unique number is {transaction_id}.\n\n"
                f"Note:- Outstanding amount is ₹{outstanding:,.0f}.\n"
                f"Your next payment date will be {next_payment_text}.\n\n"
                f"Fees structure:\n"
                f"Advance or on time Fee (3 days delay): 600/-\n"
                f"After 3 days Late Fee: 650/-\n"
                f"After 10 days Late Fee: 700/-\n"
                f"After 15 days Late Fee: 800/-\n\n"
                f"For any query please contact on 9270581050, 9325211113\n\n"
                f"HAPPY STUDYING AT DNYANSAGAR ABHYASIKA🙂"
            )
        render_clickable_student_table(
            payment_df, "Student", "Mobile", message_builder=payment_received_message
        )
    else:
        st.dataframe(payment_df, use_container_width=True, hide_index=True)

    row_by_id = {int(row[0]): row for row in rows}
    labels = {
        int(row[0]): f"#{row[0]} — {row[2]} — ₹{float(row[4]):,.2f} — {row[5]}"
        for row in rows
    }
    selected_id = st.selectbox(
        "Select transaction to manage",
        list(row_by_id.keys()),
        format_func=lambda payment_id: labels[payment_id],
        key=f"{key_prefix}_payment_id",
    )
    payment = get_payment(selected_id)
    if not payment:
        st.warning("This payment no longer exists. Refresh the page.")
        return

    # In Recent Payments, manually record whether the WhatsApp message was sent.
    if whatsapp_links:
        try:
            with get_connection() as conn:
                flag_row = conn.execute(
                    "SELECT COALESCE(is_message_sent, 0) AS is_message_sent FROM payment_details WHERE id = ?",
                    (int(selected_id),),
                ).fetchone()
            current_flag = bool(flag_row["is_message_sent"]) if flag_row else False
            sent_flag = st.checkbox(
                "WhatsApp message sent for this payment",
                value=current_flag,
                key=f"{key_prefix}_message_sent_{selected_id}",
            )
            if st.button("Save WhatsApp Message Status", key=f"{key_prefix}_save_message_status_{selected_id}"):
                with get_connection() as conn:
                    conn.execute(
                        "UPDATE payment_details SET is_message_sent = ? WHERE id = ?",
                        (1 if sent_flag else 0, int(selected_id)),
                    )
                st.success("WhatsApp message status updated.")
                refresh_data()
        except DatabaseError as exc:
            logger.exception("Could not update WhatsApp message status")
            st.error(f"Could not update WhatsApp message status: {exc}")

    student_rows = get_students()
    student_labels = {int(row[0]): f"{row[1]} (ID {row[0]})" for row in student_rows}
    student_ids = list(student_labels.keys())
    if payment["student_id"] not in student_labels:
        student_labels[payment["student_id"]] = f"{payment['name']} (ID {payment['student_id']})"
        student_ids.append(payment["student_id"])

    st.markdown("**Edit selected transaction**")
    with st.form(f"{key_prefix}_edit_payment_form"):
        selected_student_id = st.selectbox(
            "Student", student_ids,
            index=student_ids.index(payment["student_id"]),
            format_func=lambda sid: student_labels[sid],
        )
        payment_date = st.date_input(
            "Payment date", value=date.fromisoformat(payment["payment_date"]),
            key=f"{key_prefix}_edit_date",
        )
        methods = ["Cash", "Online", "UPI", "Bank Transfer", "Other"]
        if payment["method"] not in methods:
            methods.append(payment["method"])
        method = st.selectbox("Payment method", methods, index=methods.index(payment["method"]))
        amount = st.number_input("Amount (₹)", min_value=1.0, value=float(payment["amount"]), step=50.0)
        payment_month = st.text_input("Payment month", value=payment["payment_month"])
        comment = st.text_input("Comment", value=payment["comment"] or "")
        save_edit = st.form_submit_button("Update Transaction")
    if save_edit:
        try:
            update_payment(selected_id, selected_student_id, payment_date, method, amount, payment_month, comment)
            st.success(f"Transaction #{selected_id} updated successfully.")
            refresh_data()
        except (DatabaseError, ValueError) as exc:
            logger.exception("Payment update failed")
            st.error(f"Could not update payment: {exc}")

    with st.form(f"{key_prefix}_delete_payment_form"):
        confirm_delete = st.checkbox(f"I confirm deletion of transaction #{selected_id}")
        delete_submit = st.form_submit_button("Delete Transaction")
    if delete_submit:
        if not confirm_delete:
            st.error("Please confirm deletion before continuing.")
        else:
            try:
                delete_payment(selected_id)
                st.success(f"Transaction #{selected_id} deleted.")
                refresh_data()
            except (DatabaseError, ValueError) as exc:
                logger.exception("Payment deletion failed")
                st.error(f"Could not delete payment: {exc}")

# -------------------- Read cache --------------------
# Streamlit re-runs this script on every click. Cache read-only queries for a
# short time so widget changes don't go back to Supabase; refresh_data() clears
# the cache right after any write so saved changes show immediately. Changes
# made outside this app show within DATA_CACHE_SECONDS.
DATA_CACHE_SECONDS = 60
_cached = st.cache_data(ttl=DATA_CACHE_SECONDS, show_spinner=False)

get_students = _cached(get_students)
get_all_students = _cached(get_all_students)
get_active_student_names = _cached(get_active_student_names)
get_student = _cached(get_student)
get_student_payments = _cached(get_student_payments)
get_recent_payments = _cached(get_recent_payments)
get_all_seats = _cached(get_all_seats)
get_available_seats = _cached(get_available_seats)
get_payment = _cached(get_payment)
getCurrentMonthPaymentRemainingDetails_v1 = _cached(getCurrentMonthPaymentRemainingDetails_v1)


@_cached
def load_directory_meta():
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT id, student_name, mobile, admission_date, "isActive"
               FROM student_details
               WHERE "isActive" IN (0, 1)
               ORDER BY admission_date ASC, student_name ASC"""
        ).fetchall()]


@_cached
def load_fee_report_data():
    with get_connection() as conn:
        fee_rows = [dict(row) for row in conn.execute(
            """SELECT id, payment_date, "studentId", payment_of_month, amount
               FROM payment_details"""
        ).fetchall()]
        status_rows = [dict(row) for row in conn.execute(
            """SELECT id, student_name, admission_date, "withdrawDate", "isActive"
               FROM student_details"""
        ).fetchall()]
    return fee_rows, status_rows


@_cached
def load_student_report_rows():
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT id, student_name AS name, mobile, admission_date,
                      gender, time_slot, "isActive" AS active
               FROM student_details
               ORDER BY admission_date, student_name"""
        ).fetchall()]


def refresh_data():
    """Call after any write: drop cached reads, then re-run the page."""
    st.cache_data.clear()
    st.rerun()


st.markdown("Dnyansagar Abhyasika — Student & Fees Management")

# Only the selected section runs, so a click only queries what is on screen
# (st.tabs would run every tab's queries on every click).
SECTIONS = ["Payment", "Students", "Admission", "Seat Allocation", "Recent Payments", "Current Month Remaining Fees", "Active Students", "Monthly Report"]
section = st.radio("Section", SECTIONS, horizontal=True, key="active_section", label_visibility="collapsed")
st.divider()

if section == "Payment":
    st.markdown("Record a Payment")
    student_names = get_active_student_names()
    if len(student_names) <= 1:
        st.info("No active students found. Add a student in the Admission tab first.")
    else:
        with st.form("payment_form", clear_on_submit=False):
            payment_date = st.date_input("Payment date", value=date.today())
            student_name = st.selectbox("Student name", student_names[1:])
            method = st.selectbox("Payment method", ["Cash", "Online", "UPI", "Bank Transfer", "Other"])
            amount = st.number_input("Amount (₹)", min_value=1.0, value=800.0, step=50.0)
            payment_month = st.text_input("Payment month (e.g. Oct-2026)", value=date.today().strftime("%b-%Y"))
            comment = st.text_input("Comment", value="")
            submitted = st.form_submit_button("Save Payment")
        if submitted:
            try:
                add_payment(payment_date, student_name, method, amount, comment, payment_month)
                st.success("Payment saved successfully.")
                refresh_data()
            except (DatabaseError, ValueError) as exc:
                logger.exception("Payment save failed")
                st.error(f"Could not save payment: {exc}")

if section == "Students":
    st.markdown("Student Details")
    students = get_students()
    if students:
        df = show_table(students, ["ID", "Name", "Mobile", "Address", "Admission Date", "Education", "Gender", "Time Slot", "Active", "Seat"])
        st.dataframe(df, use_container_width=True, hide_index=True)
        selected = st.selectbox("View student", ["-- Select --"] + [row[1] for row in students])
        if selected != "-- Select --":
            student = get_student(selected)
            if student:
                st.subheader(f"Profile: {student['name']}")
                c1, c2 = st.columns([1, 2])
                with c1:
                    if student["photo"]:
                        try:
                            ImageFile.LOAD_TRUNCATED_IMAGES = True
                            st.image(student["photo"], caption=student["name"], use_container_width=True)
                        except Exception:
                            st.info("Photo could not be displayed.")
                    else:
                        st.info("No photo saved.")
                with c2:
                    st.write(f"**Mobile:** {student['mobile'] or '—'}")
                    st.write(f"**Address:** {student['address'] or '—'}")
                    st.write(f"**Education:** {student['education'] or '—'}")
                    st.write(f"**Time slot:** {student['time_slot']}")
                    st.write(f"**Admission active:** {'Yes' if student['active'] else 'No'}")
                    payments = get_student_payments(selected)
                    render_payment_management(payments, f"student_{student['id']}", title=f"Payment History — {student['name']}")
    else:
        st.info("No students have been added yet.")

if section == "Admission":
    admission_form_tab, update_tab = st.tabs(["Admission Form", "Update Student"])
    with admission_form_tab:
        st.markdown("New Admission")
        try:
            available_seats = get_available_seats()
        except DatabaseError:
            logger.exception("Could not load available seats")
            available_seats = []
        st.caption(
            f"Available seats ({len(available_seats)}): " + (", ".join(str(s) for s in available_seats) if available_seats else "none")
        )
        with st.form("admission_form", clear_on_submit=True):
            name = st.text_input("Student name")
            mobile = st.text_input("Mobile number")
            address = st.text_area("Address")
            admission_date = st.date_input("Admission date", value=date.today())
            education = st.text_input("Education / Class")
            gender = st.radio("Gender", ["M", "F"], horizontal=True)
            time_slot = st.radio("Time slot", ["FT", "HT1", "HT2"], horizontal=True, format_func=lambda x: {"FT":"Full Time","HT1":"Half Time 1","HT2":"Half Time 2"}[x])
            seat_choice = st.selectbox("Seat (available only)", [None] + available_seats, format_func=lambda s: "No seat" if s is None else f"Seat {s}")
            photo = st.file_uploader("Student photo (optional)", type=["jpg", "jpeg", "png"])
            submit_admission = st.form_submit_button("Save Student")
        if submit_admission:
            if not name.strip():
                st.error("Please enter the student's name.")
            elif not mobile.strip():
                st.error("Please enter the mobile number.")
            else:
                try:
                    photo_bytes = safe_photo(photo) if photo else None
                    add_student(name.strip(), mobile.strip(), address.strip(), admission_date, education.strip(), gender, time_slot, photo_bytes, seat_number=seat_choice)
                    st.success("Student admission saved." + (f" Seat {seat_choice} assigned." if seat_choice is not None else ""))
                    refresh_data()
                except (DatabaseError, ValueError) as exc:
                    logger.exception("Admission save failed")
                    st.error(f"Could not save admission: {exc}")

    with update_tab:
        st.markdown("Update Student")
        all_names = get_all_students()
        if not all_names:
            st.info("No student records available.")
        else:
            name_to_update = st.selectbox("Select student", [row[1] for row in all_names], key="update_student_select")
            current = get_student(name_to_update)
            if current:
                with st.form("update_student_form"):
                    new_name = st.text_input("Name", value=current["name"])
                    new_mobile = st.text_input("Mobile", value=current["mobile"] or "")
                    new_address = st.text_area("Address", value=current["address"] or "")
                    current_admission_date = date.fromisoformat(current["admission_date"]) if current.get("admission_date") else date.today()
                    new_admission_date = st.date_input("Admission Date", value=current_admission_date)
                    new_education = st.text_input("Education / Class", value=current["education"] or "")
                    new_gender = st.radio("Gender", ["M", "F"], index=0 if current["gender"] == "M" else 1, horizontal=True)
                    slot_options = ["FT", "HT1", "HT2"]
                    new_slot = st.radio("Time slot", slot_options, index=slot_options.index(current["time_slot"]) if current["time_slot"] in slot_options else 0, horizontal=True, format_func=lambda x: {"FT":"Full Time","HT1":"Half Time 1","HT2":"Half Time 2"}[x])
                    active = st.checkbox("Admission active", value=bool(current["active"]))
                    replace_photo = st.checkbox("Update student photo")
                    new_photo = st.file_uploader("New photo", type=["jpg", "jpeg", "png"], disabled=not replace_photo)
                    update_submit = st.form_submit_button("Update Student")
                if update_submit:
                    try:
                        photo_bytes = safe_photo(new_photo) if replace_photo and new_photo else current["photo"]
                        update_student(current["id"], new_name.strip(), new_mobile.strip(), new_address.strip(), new_admission_date, new_education.strip(), new_gender, new_slot, active, photo_bytes)
                        st.success("Student details updated.")
                        refresh_data()
                    except (DatabaseError, ValueError) as exc:
                        logger.exception("Student update failed")
                        st.error(f"Could not update student: {exc}")

if section == "Seat Allocation":
    st.markdown("Seat Allocation")
    students = get_students()
    if students:
        choices = {f"{row[1]} (ID {row[0]})": row[0] for row in students}
        with st.form("seat_form"):
            selected_label = st.selectbox("Student", list(choices.keys()))
            seat_number = st.text_input("Seat number")
            seat_submit = st.form_submit_button("Allocate / Update Seat")
        if seat_submit:
            try:
                update_seat(choices[selected_label], seat_number.strip() or None)
                st.success("Seat allocation updated.")
                refresh_data()
            except DatabaseError as exc:
                logger.exception("Seat allocation failed")
                st.error(f"Could not update seat: {exc}")
    seat_rows = get_all_seats()
    if seat_rows:
        st.subheader("Current Seat Allocations")
        st.dataframe(show_table(seat_rows, ["Student ID", "Student Name", "Seat Number"]), use_container_width=True, hide_index=True)
    else:
        st.info("No seat allocations yet.")

if section == "Recent Payments":
    st.markdown("Recent Payments — Update or Delete")
    recent = get_recent_payments(10)
    render_payment_management(recent, "recent_payments", title="Last 10 Payments", whatsapp_links=True)


if section == "Current Month Remaining Fees":
    st.markdown("Current Month Remaining Payment Details")
    #st.caption("Active students whose current-month payment due date has arrived and who have no payment recorded this calendar month.")

    try:
        remaining_rows, remaining_columns = getCurrentMonthPaymentRemainingDetails_v1()
        if remaining_rows:
            remaining_df = show_table(remaining_rows, remaining_columns)
            remaining_df.columns = [
                "Student Name", "Mobile", "Admission Date", "Due Date", "Active"
            ]
            OVERDUE_HIGHLIGHT_DAYS = 3

            def days_overdue(row):
                try:
                    due_date = pd.to_datetime(row.get("Due Date")).date()
                    return max(0, (date.today() - due_date).days)
                except (ValueError, TypeError):
                    return 0

            overdue_count = sum(days_overdue(r) > OVERDUE_HIGHLIGHT_DAYS for _, r in remaining_df.iterrows())
            st.metric("Students with Remaining Payment", len(remaining_df))
            # st.markdown(
            #     f'<span style="display:inline-block;padding:2px 8px;border-radius:4px;'
            #     f'background:rgba(255,75,75,0.22);border-left:4px solid #ff4b4b;">'
            #     f'Highlighted: overdue by more than {OVERDUE_HIGHLIGHT_DAYS} days ({overdue_count})</span>',
            #     unsafe_allow_html=True,
            # )
            reminder_month = date.today().strftime("%b-%Y")

            def overdue_row_style(row):
                if days_overdue(row) > OVERDUE_HIGHLIGHT_DAYS:
                    return "background:rgba(255,75,75,0.22);box-shadow:inset 4px 0 0 #ff4b4b;font-weight:600;"
                return ""

            def pending_fee_message(row):
                student_name = str(row.get("Student Name", "")).strip()
                overdue_days = days_overdue(row)
                return (
                    f"Hi {student_name},\n"
                    f"This is a reminder that your fee payment is overdue by {overdue_days} days.\n"
                    f"It's important to settle this as soon as possible to avoid any disruptions (IN CASH).\n\n"
                    f"Kindly reply with the estimated date of payment or contact us immediately.\n"
                    f"If already paid then please ignore this message.\n\n"
                    f"Fees structure:\n"
                    f"Advance or on time Fee (3 days delay): 600/-\n"
                    f"After 3 days Late Fee: 650/-\n"
                    f"After 10 days Late Fee: 700/-\n"
                    f"After 15 days Late Fee: 800/-\n\n"
                    f"Dnyansagar Abhyasika"
                )
            render_clickable_student_table(
                remaining_df, "Student Name", "Mobile", message_builder=pending_fee_message,
                row_style=overdue_row_style,
            )
            st.caption("Click a student's name to open WhatsApp with a pre-typed message. Review it and press Send.")
            st.download_button(
                "Download Remaining Fees (CSV)",
                data=remaining_df.to_csv(index=False).encode("utf-8-sig"),
                file_name="current_month_remaining_fees.csv",
                mime="text/csv",
            )
        else:
            st.success("No remaining payments found for the current month.")
    except Exception as exc:
        logger.exception("Could not load current-month remaining payment details")
        st.error(f"Could not load current-month remaining payment details: {exc}")


if section == "Active Students":
    st.markdown("Student Directory")
    st.caption("Choose the student status and search by name. Photos are loaded only when you click 'Load Images'.")

    try:
        # IMPORTANT: Do not select the image BLOB here. This keeps the tab lightweight on startup.
        student_meta_rows = load_directory_meta()

        if not student_meta_rows:
            st.info("No student records found.")
        else:
            status_col, search_col = st.columns([1, 2])
            with status_col:
                directory_status = st.selectbox(
                    "Student Status",
                    ["Active", "Inactive", "All"],
                    key="directory_status",
                )
            with search_col:
                directory_search = st.text_input(
                    "Search by student name",
                    placeholder="Enter student name...",
                    key="directory_search",
                ).strip().lower()

            filtered_meta = []
            for row in student_meta_rows:
                is_active = int(row["isActive"] or 0) == 1
                if directory_status == "Active" and not is_active:
                    continue
                if directory_status == "Inactive" and is_active:
                    continue

                student_name = str(row["student_name"] or "")
                if directory_search and directory_search not in student_name.lower():
                    continue
                filtered_meta.append(row)

            # Explicit action: images are not fetched until this button is clicked.
            st.metric("Students Found", len(filtered_meta))
            load_images = st.button(
                "🖼️ Load Images",
                type="primary",
                use_container_width=True,
                key="load_student_directory_images",
            )

            if not filtered_meta:
                st.info("No students match the selected status/search.")
            elif load_images:
                # Fetch image BLOBs only after the user explicitly requests them.
                student_ids = [int(row["id"]) for row in filtered_meta]
                placeholders = ",".join("?" for _ in student_ids)
                with get_connection() as conn:
                    image_rows = conn.execute(
                        f"""SELECT id, student_name, mobile, admission_date, image, "isActive"
                            FROM student_details
                            WHERE id IN ({placeholders})
                            ORDER BY admission_date ASC, student_name ASC""",
                        student_ids,
                    ).fetchall()

                st.caption(f"Showing {len(image_rows)} students, ordered by admission date.")
                cols_per_row = 4
                for start in range(0, len(image_rows), cols_per_row):
                    cols = st.columns(cols_per_row)
                    for col, student in zip(cols, image_rows[start:start + cols_per_row]):
                        with col:
                            photo = student["image"]
                            if photo:
                                try:
                                    st.image(photo, width=160)
                                except Exception:
                                    st.info("Photo unavailable")
                            else:
                                st.markdown(
                                    '<div style="height:160px;display:flex;align-items:center;'
                                    'justify-content:center;border:1px solid #ddd;border-radius:8px;'
                                    'color:#888;">No Photo</div>',
                                    unsafe_allow_html=True,
                                )

                            safe_name = html.escape(str(student["student_name"] or ""))
                            st.markdown(f"**{safe_name}**", unsafe_allow_html=True)
                            st.caption(f"📱 {student['mobile'] or '—'}")
                            admission_text = str(student["admission_date"] or "—")
                            st.caption(f"Admission: {admission_text}")

                            wa_url = whatsapp_url(student["mobile"])
                            if wa_url:
                                st.markdown(
                                    f'<a href="{html.escape(wa_url, quote=True)}" target="_blank" '
                                    'rel="noopener noreferrer" style="text-decoration:none;">'
                                    '<span style="display:inline-block;padding:6px 12px;'
                                    'border-radius:6px;border:1px solid #25D366;">'
                                    '💬 WhatsApp</span></a>',
                                    unsafe_allow_html=True,
                                )
            else:
                # Lightweight preview: no image BLOBs are loaded.
                preview_df = pd.DataFrame(
                    [
                        {
                            "Student Name": row["student_name"],
                            "Mobile": row["mobile"] or "—",
                            "Admission Date": row["admission_date"] or "—",
                            "Status": "Active" if int(row["isActive"] or 0) == 1 else "Inactive",
                        }
                        for row in filtered_meta
                    ]
                )
                st.info("Images are not loaded yet. Click 'Load Images' to display student photos.")
                st.dataframe(preview_df, use_container_width=True, hide_index=True)
    except DatabaseError as exc:
        logger.exception("Could not load student directory")
        st.error(f"Could not load student directory: {exc}")


if section == "Monthly Report":
    st.markdown("Monthly Student Report")
    st.caption("Monthly counts are based on each student's admission date. Half Time includes HT1 and HT2.")

    # Monthly fee and income report
    st.subheader("Monthly Fees & Income Summary")
    st.caption(
        "Income is grouped by the month entered in each payment's 'Payment month' field. "
        "Active students are counted as of the last day of the selected month."
    )
    try:
        # Payments and student details are fetched separately to avoid JOIN parsing
        # problems on databases migrated from older SQLite/MySQL schemas.
        fee_rows, status_rows = load_fee_report_data()

        fees_df = pd.DataFrame(fee_rows)
        status_df = pd.DataFrame(status_rows)
        if not fees_df.empty:
            student_names = (
                status_df.set_index("id")["student_name"].to_dict()
                if not status_df.empty else {}
            )
            fees_df["student_name"] = fees_df["studentId"].map(student_names).fillna("Unknown")
        current_period = pd.Timestamp.today().to_period("M")

        if not fees_df.empty:
            fees_df["amount"] = pd.to_numeric(fees_df["amount"], errors="coerce").fillna(0)
            fees_df["fee_month_date"] = pd.to_datetime(fees_df["payment_of_month"], errors="coerce")
            fees_df["payment_date_parsed"] = pd.to_datetime(fees_df["payment_date"], errors="coerce")
            fees_df["fee_month_date"] = fees_df["fee_month_date"].fillna(fees_df["payment_date_parsed"])
            fees_df["Fee Month Sort"] = fees_df["fee_month_date"].dt.to_period("M").astype("string")
            fees_df = fees_df.dropna(subset=["Fee Month Sort"])
        else:
            fees_df = pd.DataFrame(columns=[
                "id", "payment_date", "payment_of_month", "amount", "student_name",
                "admission_date", "withdrawDate", "isActive", "Fee Month Sort"
            ])

        month_values = set(fees_df["Fee Month Sort"].dropna().astype(str).tolist())
        month_values.add(str(current_period))
        month_options = sorted(month_values, reverse=True)
        month_labels = {m: pd.Period(m, freq="M").strftime("%b-%Y") for m in month_options}

        month_col, _ = st.columns([1, 2])
        with month_col:
            selected_fee_month = st.selectbox(
                "Fees report month", month_options,
                format_func=lambda value: month_labels.get(value, value),
                key="monthly_fees_report_month",
            )

        selected_period = pd.Period(selected_fee_month, freq="M")
        previous_period = str(selected_period - 1)
        selected_rows = fees_df[fees_df["Fee Month Sort"] == selected_fee_month]
        total_income = float(selected_rows["amount"].sum()) if not selected_rows.empty else 0.0
        previous_income = float(
            fees_df.loc[fees_df["Fee Month Sort"] == previous_period, "amount"].sum()
        ) if not fees_df.empty else 0.0
        change_amount = total_income - previous_income
        change_percent = (change_amount / previous_income * 100) if previous_income else None

        month_end = selected_period.end_time.normalize()
        if not status_df.empty:
            status_df["admission_parsed"] = pd.to_datetime(status_df["admission_date"], errors="coerce")
            status_df["withdraw_parsed"] = pd.to_datetime(status_df["withdrawDate"], errors="coerce")
            status_df["active_flag"] = pd.to_numeric(status_df["isActive"], errors="coerce").fillna(0).astype(int)
            active_at_month_end = (
                status_df["admission_parsed"].notna()
                & (status_df["admission_parsed"] <= month_end)
                & (
                    (status_df["withdraw_parsed"].notna() & (status_df["withdraw_parsed"] > month_end))
                    | (
                        status_df["withdraw_parsed"].isna()
                        & (status_df["active_flag"] == 1)
                    )
                )
            )
            active_count = int(active_at_month_end.sum())
        else:
            active_count = 0

        paid_students = int(selected_rows["student_name"].nunique()) if not selected_rows.empty else 0
        payment_count = int(len(selected_rows))
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Active Students", active_count)
        m2.metric("Total Income", f"₹{total_income:,.0f}")
        m3.metric("Previous Month Income", f"₹{previous_income:,.0f}")
        m4.metric(
            "Month-over-Month Change", f"₹{change_amount:+,.0f}",
            delta=(f"{change_percent:+.1f}%" if change_percent is not None else "No previous-month income"),
        )
        m5, m6 = st.columns(2)
        m5.metric("Payments Recorded", payment_count)
        m6.metric("Students Who Paid", paid_students)

        if not fees_df.empty:
            income_by_month = (
                fees_df.groupby("Fee Month Sort", as_index=False)["amount"].sum()
                .sort_values("Fee Month Sort")
            )
            income_by_month["Month"] = income_by_month["Fee Month Sort"].map(month_labels)
            income_chart = income_by_month.set_index("Month")[["amount"]]
            income_chart.columns = ["Income (₹)"]
            st.caption("Month-over-month income trend")
            st.bar_chart(income_chart, use_container_width=True)

            summary = income_by_month.copy()
            summary["Previous Month Income (₹)"] = summary["Fee Month Sort"].apply(
                lambda m: float(fees_df.loc[
                    fees_df["Fee Month Sort"] == str(pd.Period(m, freq="M") - 1), "amount"
                ].sum())
            )
            summary["Change (₹)"] = summary["amount"] - summary["Previous Month Income (₹)"]
            summary = summary[["Month", "amount", "Previous Month Income (₹)", "Change (₹)"]]
            summary = summary.rename(columns={"amount": "Total Income (₹)"})
            st.dataframe(summary.sort_values("Month", ascending=False), use_container_width=True, hide_index=True)
            st.download_button(
                "Download Monthly Fees Summary (CSV)",
                data=summary.to_csv(index=False).encode("utf-8-sig"),
                file_name="dnyansagar_monthly_fees_summary.csv",
                mime="text/csv",
            )

        with st.expander("Payments included in selected month"):
            if selected_rows.empty:
                st.info("No payments found for this month.")
            else:
                detail = selected_rows[["payment_date", "payment_of_month", "student_name", "amount", "id"]].copy()
                detail.columns = ["Payment Date", "Payment Month", "Student", "Amount (₹)", "Payment ID"]
                st.dataframe(detail, use_container_width=True, hide_index=True)
    except (DatabaseError, pd.errors.DatabaseError, ValueError, TypeError) as exc:
        logger.exception("Could not load monthly fees summary")
        st.error(f"Could not load monthly fees summary: {exc}")

    try:
        report_df = pd.DataFrame(load_student_report_rows())
    except (DatabaseError, pd.errors.DatabaseError) as exc:
        logger.exception("Could not load monthly student report")
        st.error(f"Could not load report: {exc}")
        report_df = pd.DataFrame()

    if report_df.empty:
        st.info("No student records are available for the report.")
    else:
        report_df["admission_date"] = pd.to_datetime(report_df["admission_date"], errors="coerce")
        report_df = report_df.dropna(subset=["admission_date"]).copy()
        report_df["Month"] = report_df["admission_date"].dt.strftime("%b-%Y")
        report_df["Month Sort"] = report_df["admission_date"].dt.to_period("M").astype(str)
        report_df["Time Type"] = report_df["time_slot"].map(
            {"FT": "Full Time", "HT1": "Half Time", "HT2": "Half Time"}
        ).fillna("Other")
        report_df["Gender"] = report_df["gender"].map({"M": "Male", "F": "Female"}).fillna("Other")
        report_df["Status"] = report_df["active"].map({1: "Active", 0: "Closed"}).fillna("Unknown")

        available_months = (
            report_df[["Month Sort", "Month"]]
            .drop_duplicates()
            .sort_values("Month Sort", ascending=False)
        )
        month_options = ["All months"] + available_months["Month Sort"].tolist()
        month_labels = {row["Month Sort"]: row["Month"] for _, row in available_months.iterrows()}

        filter1, filter2, filter3, filter4 = st.columns(4)
        with filter1:
            selected_month = st.selectbox(
                "Month", month_options,
                format_func=lambda value: "All months" if value == "All months" else month_labels.get(value, value),
                key="monthly_report_month",
            )
        with filter2:
            selected_time = st.selectbox("Student Type", ["All", "Half Time", "Full Time"], key="monthly_report_time")
        with filter3:
            selected_gender = st.selectbox("Gender", ["All", "Male", "Female"], key="monthly_report_gender")
        with filter4:
            selected_status = st.selectbox("Admission Status", ["All", "Active", "Closed"], key="monthly_report_status")

        filtered = report_df.copy()
        if selected_month != "All months":
            filtered = filtered[filtered["Month Sort"] == selected_month]
        if selected_time != "All":
            filtered = filtered[filtered["Time Type"] == selected_time]
        if selected_gender != "All":
            filtered = filtered[filtered["Gender"] == selected_gender]
        if selected_status != "All":
            filtered = filtered[filtered["Status"] == selected_status]

        total_count = len(filtered)
        half_count = int((filtered["Time Type"] == "Half Time").sum())
        full_count = int((filtered["Time Type"] == "Full Time").sum())
        male_count = int((filtered["Gender"] == "Male").sum())
        female_count = int((filtered["Gender"] == "Female").sum())

        metric1, metric2, metric3, metric4, metric5 = st.columns(5)
        metric1.metric("Total Students", total_count)
        metric2.metric("Half Time", half_count)
        metric3.metric("Full Time", full_count)
        metric4.metric("Male", male_count)
        metric5.metric("Female", female_count)

        st.subheader("Month-wise Summary")
        if selected_month == "All months":
            summary_source = filtered.copy()
        else:
            summary_source = filtered.copy()

        if summary_source.empty:
            st.info("No students match the selected filters.")
        else:
            summary = (
                summary_source.groupby(["Month Sort", "Month"], as_index=False)
                .agg(
                    Total=("id", "count"),
                    Half_Time=("Time Type", lambda values: int((values == "Half Time").sum())),
                    Full_Time=("Time Type", lambda values: int((values == "Full Time").sum())),
                    Male=("Gender", lambda values: int((values == "Male").sum())),
                    Female=("Gender", lambda values: int((values == "Female").sum())),
                )
                .sort_values("Month Sort", ascending=False)
            )
            # Visuals: month-wise trend and gender distribution, driven by active filters.
            st.subheader("Visual Reports")
            chart_col1, chart_col2 = st.columns(2)

            with chart_col1:
                st.caption("Month-wise Half Time vs Full Time")
                time_chart = (
                    summary.sort_values("Month Sort")[["Month", "Half_Time", "Full_Time"]]
                    .set_index("Month")
                )
                time_chart.columns = ["Half Time", "Full Time"]
                st.bar_chart(time_chart, use_container_width=True)

            with chart_col2:
                st.caption("Gender Distribution")
                gender_chart = (
                    filtered["Gender"]
                    .value_counts()
                    .reindex(["Male", "Female"], fill_value=0)
                    .rename_axis("Gender")
                    .to_frame(name="Students")
                )
                st.bar_chart(gender_chart, use_container_width=True)

            st.caption("Total student admissions by month")
            total_chart = (
                summary.sort_values("Month Sort")[["Month", "Total"]]
                .set_index("Month")
            )
            total_chart.columns = ["Students"]
            st.area_chart(total_chart, use_container_width=True)

            summary = summary[["Month", "Total", "Half_Time", "Full_Time", "Male", "Female"]]
            summary.columns = ["Month", "Total Students", "Half Time", "Full Time", "Male", "Female"]
            st.dataframe(summary, use_container_width=True, hide_index=True)
            csv_data = summary.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                "Download Monthly Summary (CSV)",
                data=csv_data,
                file_name="dnyansagar_monthly_student_report.csv",
                mime="text/csv",
            )

            st.subheader("Student Details")
            detail = filtered[["id", "name", "mobile", "admission_date", "Time Type", "Gender", "Status"]].copy()
            detail["admission_date"] = detail["admission_date"].dt.strftime("%d-%b-%Y")
            detail.columns = ["Student ID", "Student Name", "Mobile", "Admission Date", "Student Type", "Gender", "Status"]
            st.dataframe(detail, use_container_width=True, hide_index=True)
            st.download_button(
                "Download Student Details (CSV)",
                data=detail.to_csv(index=False).encode("utf-8-sig"),
                file_name="dnyansagar_monthly_student_details.csv",
                mime="text/csv",
            )
