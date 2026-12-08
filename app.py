import streamlit as st
from supabase import create_client, Client
from datetime import datetime
import pandas as pd
import html as html_lib
import smtplib
from email.message import EmailMessage

st.set_page_config(page_title="Library Seat Manager", page_icon="📚", layout="wide")

def get_supabase() -> Client:
    return create_client(
        st.secrets["supabase"]["url"],
        st.secrets["supabase"]["service_role_key"]
    )

db = get_supabase()

# Table names can be overridden in secrets.toml under [tables], e.g. to point at test copies.
_tables = st.secrets.get("tables", {})
SEAT_STATUS_TABLE = _tables.get("seat_status", "seat_status")
SEAT_ASSIGNMENTS_TABLE = _tables.get("seat_assignments", "seat_assignments")


def send_issue_email(student_name: str, seat_number: str, description: str):
    """Send a student's issue to the configured library admin email."""
    email_settings = st.secrets["email"]
    submitted_at = datetime.now()

    message = EmailMessage()
    message["Subject"] = (
        "Library Issue | "
        + submitted_at.strftime("%d-%m-%Y %I:%M %p")
    )
    message["From"] = email_settings["sender_email"]
    message["To"] = email_settings["recipient_email"]

    # Use real newline characters so the email displays as readable paragraphs.
    body = (
        "New Issue Raised - Library Seat Manager\n\n"
        f"Student name: {student_name or 'Not provided'}\n"
        f"Seat number: {seat_number or 'Not specified'}\n"
        f"Submitted at: {submitted_at.strftime('%d-%m-%Y %I:%M:%S %p')}\n\n"
        "Issue description:\n"
        f"{description.strip()}"
    )
    message.set_content(body)

    with smtplib.SMTP(
        email_settings.get("smtp_host", "smtp.gmail.com"),
        int(email_settings.get("smtp_port", 587)),
    ) as smtp:
        smtp.starttls()
        smtp.login(email_settings["sender_email"], email_settings["app_password"])
        smtp.send_message(message)

def get_seats():
    result = db.table(SEAT_STATUS_TABLE).select("seat_number,status").lte("seat_number", 68).order("seat_number").execute()
    rows = result.data or []
    # Normalise case/whitespace so values like "occupied" or " BLOCKED " still match.
    for row in rows:
        row["status"] = str(row.get("status") or "Available").strip().capitalize()
    return rows

SHIFTS = ["Full day", "First half", "Second half"]
HALVES = ["First half", "Second half"]
STATUS_ORDER = ["Available", "Half occupied", "Occupied", "Blocked"]

def get_assignments():
    result = (
        db.table(SEAT_ASSIGNMENTS_TABLE)
        .select("seat_number,student_name,shift")
        .lte("seat_number", 68)
        .order("seat_number")
        .execute()
    )
    return result.data or []

def build_seat_states(seats, assignments):
    """Combine seat_status and seat_assignments into one state per seat.

    Each state has: status (one of STATUS_ORDER), shifts ({shift: name} as booked),
    full (full-day name), first / second (who sits in each half, full-day included).
    """
    status_map = {int(s["seat_number"]): s["status"] for s in seats}
    shift_map = {}
    for a in assignments:
        name = str(a.get("student_name") or "").strip()
        if name:
            shift = a.get("shift") or "Full day"
            shift_map.setdefault(int(a["seat_number"]), {})[shift] = name

    states = {}
    for n in range(1, 69):
        shifts = shift_map.get(n, {})
        full = shifts.get("Full day", "")
        first = full or shifts.get("First half", "")
        second = full or shifts.get("Second half", "")
        raw_status = status_map.get(n, "Available")
        if raw_status == "Blocked":
            status = "Blocked"
        elif full or (first and second):
            status = "Occupied"
        elif first or second:
            status = "Half occupied"
        elif raw_status == "Occupied":
            # Older rows marked occupied without a named student count as full day.
            status = "Occupied"
        else:
            status = "Available"
        states[n] = {"status": status, "shifts": shifts, "full": full, "first": first, "second": second}
    return states

def count_states(states):
    counts = {s: 0 for s in STATUS_ORDER}
    for state in states.values():
        counts[state["status"]] += 1
    return counts

def get_student_master():
    # Names are synced daily from the other student application.
    result = (
        db.table("student_details")
        .select("id,student_name")
        .eq("isActive", 1)
        .order("student_name")
        .execute()
    )
    return result.data or []

def get_seat_shifts(seat_number: int) -> dict:
    rows = (
        db.table(SEAT_ASSIGNMENTS_TABLE)
        .select("shift,student_name")
        .eq("seat_number", seat_number)
        .execute()
        .data
        or []
    )
    return {(r.get("shift") or "Full day"): r["student_name"] for r in rows}

def sync_seat_status(seat_number: int, blocked: bool = False):
    """Write the seat's overall status to seat_status, based on its bookings."""
    if blocked:
        status = "Blocked"
    else:
        shifts = get_seat_shifts(seat_number)
        if "Full day" in shifts or all(h in shifts for h in HALVES):
            status = "Occupied"
        elif shifts:
            status = "Half occupied"
        else:
            status = "Available"
    db.table(SEAT_STATUS_TABLE).upsert(
        {"seat_number": seat_number, "status": status},
        on_conflict="seat_number"
    ).execute()

def assign_shift(seat_number: int, shift: str, student_name: str):
    """Book a student for one shift of a seat. Returns an error message, or None on success."""
    shifts = get_seat_shifts(seat_number)
    if shift == "Full day":
        taken = [f"{h}: {shifts[h]}" for h in HALVES if h in shifts]
        if taken:
            return (
                "This seat has half-day bookings (" + ", ".join(taken) + "). "
                "To clear one: choose that shift, empty the student name, and click Save changes."
            )
    elif "Full day" in shifts:
        return (
            f"This seat is booked for the full day by {shifts['Full day']}. "
            "To clear it: choose Shift = Full day, empty the student name, and click Save changes."
        )

    db.table(SEAT_ASSIGNMENTS_TABLE).upsert(
        {"seat_number": seat_number, "shift": shift, "student_name": student_name.strip()},
        on_conflict="seat_number,shift"
    ).execute()
    sync_seat_status(seat_number)
    return None

def clear_shift(seat_number: int, shift: str):
    db.table(SEAT_ASSIGNMENTS_TABLE).delete().eq("seat_number", seat_number).eq("shift", shift).execute()
    sync_seat_status(seat_number)

def set_seat_blocked(seat_number: int, blocked: bool, clear_bookings: bool = False):
    if blocked and get_seat_shifts(seat_number):
        if not clear_bookings:
            return "Remove all students from this seat before blocking it."
        db.table(SEAT_ASSIGNMENTS_TABLE).delete().eq("seat_number", seat_number).execute()
    sync_seat_status(seat_number, blocked=blocked)
    return None

def run_admin_action(action, success_message: str):
    """Run a save action, show its error, or rerun with a success message."""
    try:
        error = action()
    except Exception as e:
        st.error("Could not update the seat.")
        st.exception(e)
        return
    if error:
        st.error(error)
    else:
        st.session_state.admin_flash = success_message
        st.rerun()

def initialize_seats():
    existing = {int(x["seat_number"]) for x in get_seats()}
    missing = [n for n in range(1, 69) if n not in existing]
    if missing:
        db.table(SEAT_STATUS_TABLE).insert(
            [{"seat_number": n, "status": "Available"} for n in missing]
        ).execute()

def admin_page():
    st.title("🔐 Library Admin")
    if not st.session_state.get("admin_logged_in", False):
        with st.form("admin_login"):
            password = st.text_input("Admin password", type="password")
            submitted = st.form_submit_button("Login", type="primary")
        if submitted:
            if password == st.secrets["admin"]["password"]:
                st.session_state.admin_logged_in = True
                st.rerun()
            else:
                st.error("Incorrect password.")
        return

    col1, col2 = st.columns([1, 1])
    with col1:
        if st.button("Logout"):
            st.session_state.admin_logged_in = False
            st.rerun()
    with col2:
        if st.button("Refresh"):
            st.rerun()

    try:
        initialize_seats()
        seats = get_seats()
        assignments = get_assignments()
        student_master = get_student_master()
    except Exception as e:
        st.error("Database connection failed. Check your Supabase setup and secrets.")
        st.exception(e)
        return

    flash = st.session_state.pop("admin_flash", None)
    if flash:
        st.success(flash)

    states = build_seat_states(seats, assignments)
    counts = count_states(states)
    for column, label in zip(st.columns(len(STATUS_ORDER)), STATUS_ORDER):
        column.metric(label, counts[label])

    st.subheader("Update a seat")

    # Keep the seat and shift selectors outside the form so the page reruns
    # immediately and pre-fills the student booked for that seat and shift.
    seat_no = st.selectbox("Seat number", list(range(1, 69)), key="admin_selected_seat")
    state = states[seat_no]

    if state["status"] == "Blocked":
        st.info(f"Seat {seat_no:02d} is blocked.")
        if st.button("Unblock seat", key=f"unblock_{seat_no}"):
            run_admin_action(lambda: set_seat_blocked(seat_no, False), f"Seat {seat_no:02d} unblocked.")
    else:
        if state["full"]:
            st.markdown(f"**Current booking:** Full day — {state['full']}")
        else:
            st.markdown(
                f"**Current booking:** First half — {state['first'] or 'free'} · "
                f"Second half — {state['second'] or 'free'}"
            )

        shift = st.selectbox("Shift", SHIFTS, key=f"seat_shift_{seat_no}")
        current_name = state["shifts"].get(shift, "")

        student_names = sorted({
            str(row.get("student_name", "")).strip()
            for row in student_master
            if str(row.get("student_name", "")).strip()
        }, key=str.casefold)
        student_options = [""]
        if current_name and current_name not in student_names:
            student_options.append(current_name)
        student_options.extend(name for name in student_names if name not in student_options)

        # Unique widget keys per seat and shift keep selections independent.
        with st.form(f"update_seat_form_{seat_no}_{shift}"):
            student_name = st.selectbox(
                "Student name (from synced student list)",
                options=student_options,
                index=student_options.index(current_name) if current_name in student_options else 0,
                key=f"seat_student_{seat_no}_{shift}",
                help="Start typing to search active students. Leave blank to free this shift.",
            )
            save_clicked = st.form_submit_button("Save changes", type="primary")

        if save_clicked:
            if student_name.strip():
                run_admin_action(
                    lambda: assign_shift(seat_no, shift, student_name),
                    f"Seat {seat_no:02d} ({shift}) assigned to {student_name.strip()}.",
                )
            elif current_name:
                run_admin_action(
                    lambda: clear_shift(seat_no, shift),
                    f"Seat {seat_no:02d} ({shift}) is now free.",
                )
            else:
                st.info("Nothing to change: this shift is already free.")

        st.markdown("**Block this seat**")
        booked = state["shifts"]
        confirm_clear = False
        if booked:
            booked_text = ", ".join(f"{shift}: {name}" for shift, name in booked.items())
            st.warning(f"Seat {seat_no:02d} has bookings ({booked_text}). Blocking will remove them.")
            confirm_clear = st.checkbox(
                "Remove these bookings and block the seat",
                key=f"confirm_block_{seat_no}",
            )
        if st.button("Block seat", key=f"block_{seat_no}", disabled=bool(booked) and not confirm_clear):
            run_admin_action(
                lambda: set_seat_blocked(seat_no, True, clear_bookings=confirm_clear),
                f"Seat {seat_no:02d} blocked.",
            )

    st.subheader("All seats (admin view)")
    rows = []
    for n in range(1, 69):
        s = states[n]
        rows.append({
            "Seat": f"{n:02d}",
            "Status": s["status"],
            "Full day": s["shifts"].get("Full day", ""),
            "First half": s["shifts"].get("First half", ""),
            "Second half": s["shifts"].get("Second half", ""),
        })
    df = pd.DataFrame(rows)
    search = st.text_input("Search by student name or seat number")
    if search:
        mask = df["Seat"].str.contains(search, case=False, na=False)
        for column in SHIFTS:
            mask |= df[column].str.contains(search, case=False, na=False)
        df = df[mask]
    st.dataframe(df, use_container_width=True, hide_index=True)

def student_page():
    st.title("📚 Library Seat Availability")
    st.caption(
        "Green = available · Red = occupied · Gray = blocked · "
        "Split seats: top = first half, bottom = second half"
    )
    if st.button("Refresh availability"):
        st.rerun()
    try:
        initialize_seats()
        seats = get_seats()
        assignments = get_assignments()
    except Exception as e:
        st.error("Seat availability is temporarily unavailable. Please try again.")
        st.exception(e)
        return

    states = build_seat_states(seats, assignments)
    counts = count_states(states)
    for column, label in zip(st.columns(len(STATUS_ORDER)), STATUS_ORDER):
        column.metric(label, counts[label])

    # Actual room layout from the user's latest drawing (68 seats).
    # Grid uses 19 columns to preserve the aisle and right-side seat block.
    st.markdown("""
    <style>
    .room-scroll {width:100%; overflow-x:auto; padding:6px 2px 12px;}
    .room-map {display:grid; grid-template-columns:repeat(16,minmax(56px,1fr));
       grid-template-rows:repeat(11,62px); gap:6px; min-width:1180px;
       position:relative; padding:8px; border:1px solid #dbe3ea; border-radius:14px;
       background:#f8fafc;}
    .room-seat {display:flex; flex-direction:column; align-items:center; justify-content:center;
       gap:2px; border-radius:7px; color:white; font-weight:700; font-size:13px;
       line-height:0.5; padding:4px 5px; min-width:0; overflow:hidden;
       box-shadow:0 1px 2px rgba(15,23,42,.12);}
    .seat-number {font-size:11px; font-weight:800;}
    .seat-name {font-size:09px; font-weight:600; line-height:1.12;
       text-align:center; width:100%; max-width:100%; overflow-wrap:anywhere;
       word-break:normal; white-space:normal;}
    .available {background:#16a34a;}
    .occupied {background:#dc2626;}
    .blocked {background:#64748b;}
    .room-seat.split {padding:0; gap:0; background:none;}
    .seat-half {flex:1; width:100%; display:flex; align-items:center; justify-content:center;
       gap:3px; padding:1px 3px; box-sizing:border-box; overflow:hidden; min-height:0;}
    .seat-half + .seat-half {border-top:1px dashed rgba(255,255,255,.8);}
    .half-free {background:#16a34a;}
    .half-taken {background:#dc2626;}
    .room-area {display:flex; align-items:flex-end; justify-content:center;
        text-align:center; font-size:12px; font-weight:700; line-height:1.15;
        padding:8px 4px; box-sizing:border-box; min-width:0; overflow:hidden;}
    .ladies-section-label {grid-column:1 / span 5; grid-row:9;
        display:flex; align-items:center; justify-content:center;
        background:#fce5d6; color:#111827; font-size:13px; font-weight:700;
        text-align:center; border-radius:4px;}
    .ladies-toilet {grid-column:11 / span 1; grid-row:9 / span 2;
        background:#F23DBD; color:white; border-radius:2px;align-items:center; justify-content:center;}
    .gents-toilet {grid-column:12 / span 1; grid-row:9 / span 2;
        background:#53DDF5; color:#111827; border-radius:2px;align-items:center; justify-content:center;}
    .room-entrance {grid-column:13; grid-row:9 / span 3; display:flex;
       align-items:center; justify-content:center; font-size:14px; font-weight:900;
       line-height:1.0; letter-spacing:.5px; writing-mode:vertical-rl;
       color:#075985; background:#dbeafe;
       border:2px solid #60a5fa; border-radius:8px; padding:3px;
       width:32px; max-width:32px; justify-self:center; align-self:stretch;}
    .room-entrance span {font-size:12px; letter-spacing:1.5px;}
    .room-front {grid-column:1 / -1; grid-row:1; text-align:center;
       font-size:11px; color:#475569; font-weight:600; align-self:center;}
    @media(max-width:600px){.room-map{grid-template-rows:repeat(16,56px);gap:5px}}
    </style>
    """, unsafe_allow_html=True)

    # Spreadsheet seat positions, represented as (seat number, grid column, grid row).
    # Columns/rows are 1-based. The aisle/entrance gap is intentionally compact.
    seat_positions = [
        # Row 2: seats 1-15 from left to right.
        *[(n, n + 1, 2) for n in range(1, 16)],

        # Row 3: seats 30-16 from left to right.
        *[(31 - n, n + 1, 3) for n in range(1, 16)],

        # Row 5: 31-33, 34-36, and seat 65 on the right.
        (31, 5, 5), (32, 6, 5), (33, 7, 5),
        (34, 8, 5), (35, 9, 5), (36, 10, 5),
        (65, 11, 5),

        # Far-right vertical block, top to bottom.
        (66, 16, 5), (67, 16, 6), (68, 16, 7),

        # Row 8: 44-42, then 41-37, with seat 68 at far right.
        (44, 5, 7), (43, 6, 7), (42, 7, 7),
        (41, 9, 7), (40, 10, 7), (39, 11, 7),
        (38, 12, 7), (37, 13, 7),

        # Row 9: seats 51-45 from left to right.
        (51, 1, 8), (50, 2, 8), (49, 3, 8),
        (48, 4, 8), (47, 5, 8), (46, 6, 8), (45, 7, 8),

        # Row 12: seats 52-56 and 62-64.
        (52, 1, 10), (53, 2, 10), (54, 3, 10),
        (55, 4, 10), (56, 5, 10),
        (62, 8, 10), (63, 9, 10), (64, 10, 10),

        # Row 13: seats 57-61 from left to right.
        (57, 1, 11), (58, 2, 11), (59, 3, 11),
        (60, 4, 11), (61, 5, 11),
    ]
    html = ['<div class="room-scroll"><div class="room-map">']
    html.append('<div class="room-front">FRONT / BOARD</div>')
    for n, col, row in seat_positions:
        s = states[n]
        position = f"grid-column:{col};grid-row:{row}"
        number = f'<span class="seat-number">{n:02d}</span>'

        if s["status"] != "Blocked" and not s["full"] and (s["first"] or s["second"]):
            # Half-day bookings: split the tile into first half (top) and second half (bottom).
            halves = []
            for i, name in enumerate([s["first"], s["second"]]):
                css = "half-taken" if name else "half-free"
                text = html_lib.escape(name) if name else "Free"
                prefix = number if i == 0 else ""
                halves.append(f'<div class="seat-half {css}">{prefix}<span class="seat-name">{text}</span></div>')
            title = (
                f"Seat {n:02d} — First half: {s['first'] or 'free'} · "
                f"Second half: {s['second'] or 'free'}"
            )
            html.append(
                f'<div class="room-seat split" style="{position}" '
                f'title="{html_lib.escape(title)}">{"".join(halves)}</div>'
            )
            continue

        css = {"Occupied": "occupied", "Blocked": "blocked"}.get(s["status"], "available")
        seat_content = number
        if s["full"] and s["status"] == "Occupied":
            seat_content += f'<span class="seat-name">{html_lib.escape(s["full"])}</span>'
        label = "Occupied (full day)" if s["status"] == "Occupied" else s["status"]
        html.append(
            f'<div class="room-seat {css}" style="{position}" '
            f'title="Seat {n:02d} — {label}">{seat_content}</div>'
        )
    # Facility areas positioned to match the user's marked room plan.
    html.append('<div class="ladies-section-label">LADIES SECTION</div>')
    html.append('<div class="room-area ladies-toilet">LADIES TOILET</div>')
    html.append('<div class="room-area gents-toilet">GENTS TOILET</div>')
    html.append('<div class="room-entrance">↑<span>ENTER</span></div>')
    html.append("</div></div>")
    st.markdown("".join(html), unsafe_allow_html=True)

    st.caption("Occupied seats display the assigned student name. These names are visible to anyone viewing this page.")

    st.divider()
    st.subheader("📝 Raise an issue")
    st.caption("Report a problem with a seat, the library, or this application. Your message will be emailed to the library administrator.")
    with st.form("raise_issue_form", clear_on_submit=True):
        issue_student_name = st.text_input("Your name (optional)")
        issue_seat = st.selectbox(
            "Seat number (optional)",
            options=["Not specified"] + [f"{n:02d}" for n in range(1, 69)],
        )
        issue_description = st.text_area(
            "Describe the issue",
            placeholder="Please explain the issue you are facing...",
            max_chars=2000,
        )
        issue_submitted = st.form_submit_button("Send issue", type="primary")

    if issue_submitted:
        if not issue_description.strip():
            st.error("Please enter a description before sending.")
        else:
            try:
                send_issue_email(
                    issue_student_name.strip(),
                    "" if issue_seat == "Not specified" else issue_seat,
                    issue_description,
                )
                st.success("Your issue has been sent to the library administrator.")
            except Exception:
                st.error("Could not send your issue. Please try again later or inform the library administrator.")


st.sidebar.title("Library")
page = st.sidebar.radio("Open page", ["Seat Availability", "Admin"])
if page == "Admin":
    admin_page()
else:
    student_page()
