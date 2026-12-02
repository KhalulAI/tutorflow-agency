from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import zipfile
from datetime import date, datetime, timedelta
from http import cookies
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
DATA = Path(os.environ.get("APP_DATA_DIR") or ROOT / "data")
DB_PATH = DATA / "agency.sqlite3"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PERSONAL_WORKSPACE = os.environ.get("PERSONAL_WORKSPACE", "0") == "1"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8010"))
SESSION_COOKIE = "tutorflow_agency_session"
BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "").strip() or "SWL Education Ltd"
APP_NAME = os.environ.get("APP_NAME", "").strip() or "TutorFlow Agency"
WORKSPACE_NAME = os.environ.get("WORKSPACE_NAME", "").strip() or "Agency"
POSTMARK_FROM_NAME = os.environ.get("EMAIL_SENDER_NAME", "").strip() or "SWL Education - TutorFlow"
TIMESHEET_APPROVAL_CC = os.environ.get(
    "TIMESHEET_APPROVAL_CC", "scott@swleducation.co.uk"
).strip()
BUSINESS_FILE_PREFIX = (re.sub(r"[^a-z0-9]+", "-", BUSINESS_NAME.lower()).strip("-") or "business") if BUSINESS_NAME != "SWL Education Ltd" else "swl-education"
DEFAULT_VAT_THRESHOLD = 90_000.0
MAX_TUTOR_DOCUMENT_BYTES = 5 * 1024 * 1024
ALLOWED_TUTOR_DOCUMENT_TYPES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


def vat_threshold() -> float:
    try:
        return max(0.0, float(os.environ.get("VAT_THRESHOLD", DEFAULT_VAT_THRESHOLD)))
    except (TypeError, ValueError):
        return DEFAULT_VAT_THRESHOLD


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 180_000)
    return f"{salt}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt, expected = stored.split("$", 1)
    return hmac.compare_digest(hash_password(password, salt), stored)


class DatabaseConnection:
    """Small compatibility layer for SQLite locally and PostgreSQL on Railway."""

    def __init__(self):
        self.postgres = bool(DATABASE_URL)
        if self.postgres:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as error:
                raise RuntimeError("PostgreSQL requires the psycopg package from requirements.txt") from error
            self.connection = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        else:
            DATA.mkdir(exist_ok=True)
            self.connection = sqlite3.connect(DB_PATH)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys = ON")

    def execute(self, query, params=()):
        if self.postgres:
            query = query.replace("?", "%s")
        return self.connection.execute(query, params)

    def executescript(self, script):
        if self.postgres:
            for statement in script.split(";"):
                if statement.strip():
                    self.connection.execute(statement)
        else:
            self.connection.executescript(script)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type:
                self.connection.rollback()
            else:
                self.connection.commit()
        finally:
            self.connection.close()


def db() -> DatabaseConnection:
    return DatabaseConnection()


def rows(items):
    return [dict(item) for item in items]


def normalize_email_list(value) -> str:
    raw_values = value if isinstance(value, list) else re.split(r"[,;\n]+", str(value or ""))
    emails = []
    for raw_email in raw_values:
        email = str(raw_email).strip().lower()
        if not email:
            continue
        if not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", email):
            raise ValueError(f"Invalid parent email address: {email}")
        if email not in emails:
            emails.append(email)
    if len(emails) > 10:
        raise ValueError("Enter no more than 10 parent email addresses.")
    return ", ".join(emails)


def reporting_period(period: str, anchor_value: str = ""):
    try:
        anchor = date.fromisoformat(anchor_value) if anchor_value else date.today()
    except ValueError as error:
        raise ValueError("Choose a valid report date.") from error
    if period == "day":
        start_date, end_date = anchor, anchor + timedelta(days=1)
    elif period == "week":
        start_date = anchor - timedelta(days=anchor.weekday())
        end_date = start_date + timedelta(days=7)
    elif period == "month":
        start_date = anchor.replace(day=1)
        end_date = date(anchor.year + (anchor.month == 12), 1 if anchor.month == 12 else anchor.month + 1, 1)
    elif period == "year":
        start_date, end_date = date(anchor.year, 1, 1), date(anchor.year + 1, 1, 1)
    elif period == "ytd":
        start_date, end_date = date(anchor.year, 1, 1), anchor + timedelta(days=1)
    else:
        raise ValueError("Choose day, week, month, year, or year to date.")
    return start_date, end_date


def rolling_year_start(end_date: date) -> date:
    try:
        previous_year = end_date.replace(year=end_date.year - 1)
    except ValueError:
        previous_year = end_date.replace(year=end_date.year - 1, day=28)
    return previous_year + timedelta(days=1)


def shift_month(first_of_month: date, offset: int) -> date:
    month_index = first_of_month.year * 12 + first_of_month.month - 1 + offset
    return date(month_index // 12, month_index % 12 + 1, 1)


def calculate_finances(lessons, expenses):
    gross_income = 0.0
    tutor_costs = 0.0
    for lesson in lessons:
        hours = float(lesson.get("duration_minutes") or 0) / 60
        gross_income += hours * float(lesson.get("student_rate") or 0)
        tutor_costs += hours * float(lesson.get("tutor_rate") or 0)
    expense_total = sum(float(expense.get("amount") or 0) for expense in expenses)
    return {
        "gross_income": round(gross_income, 2),
        "tutor_costs": round(tutor_costs, 2),
        "gross_margin": round(gross_income - tutor_costs, 2),
        "expenses": round(expense_total, 2),
        "net_income": round(gross_income - tutor_costs - expense_total, 2),
        "lesson_count": len(lessons),
    }


def ensure_column(conn, table: str, column: str, definition: str) -> None:
    if conn.postgres:
        existing = {
            row["column_name"]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ?",
                (table,),
            )
        }
    else:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def safe_document_filename(value: str) -> str:
    filename = Path(str(value or "")).name.strip()
    filename = re.sub(r"[^A-Za-z0-9._ -]+", "-", filename).strip(" .-")
    return filename[:180]


def validate_tutor_document(filename: str, content_type: str, content: bytes) -> tuple[str, str]:
    filename = safe_document_filename(filename)
    content_type = str(content_type or "").lower().strip()
    if not filename or content_type not in ALLOWED_TUTOR_DOCUMENT_TYPES:
        raise ValueError("Upload a PDF, DOCX, JPG or PNG file.")
    expected_extension = ALLOWED_TUTOR_DOCUMENT_TYPES[content_type]
    suffix = Path(filename).suffix.lower()
    if content_type == "image/jpeg" and suffix == ".jpeg":
        suffix = ".jpg"
    if suffix != expected_extension:
        raise ValueError("The file extension does not match the selected file type.")
    if len(content) > MAX_TUTOR_DOCUMENT_BYTES:
        raise ValueError("Files must be no larger than 5 MB.")
    signatures = {
        "application/pdf": content.startswith(b"%PDF"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": content.startswith(b"PK"),
        "image/jpeg": content.startswith(b"\xff\xd8\xff"),
        "image/png": content.startswith(b"\x89PNG\r\n\x1a\n"),
    }
    if not signatures[content_type]:
        raise ValueError("The uploaded file contents do not match its file type.")
    if content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        try:
            with zipfile.ZipFile(BytesIO(content)) as document_archive:
                if "word/document.xml" not in document_archive.namelist():
                    raise ValueError("The DOCX file is not a valid Word document.")
        except zipfile.BadZipFile as error:
            raise ValueError("The DOCX file is not a valid Word document.") from error
    return filename, content_type


LEGACY_DUPLICATE_STUDENT_NAMES = ("Lucas Assaf", "Alexander Baker")


def _normalised_person_name(value: str) -> str:
    return " ".join(str(value or "").split()).casefold()


def _merge_distinct_values(values, separator: str = " | ") -> str:
    merged = []
    seen = set()
    for value in values:
        cleaned = str(value or "").strip()
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            merged.append(cleaned)
    return separator.join(merged)


def merge_legacy_duplicate_students(conn, student_names=LEGACY_DUPLICATE_STUDENT_NAMES):
    """Consolidate the two known pre-multi-tutor duplicate student profiles.

    The operation is deliberately narrow and idempotent. Before a duplicate profile is
    removed, its full profile and assignments are stored in student_merge_audit. Lesson
    and booking IDs are retained, and their historical rates are snapshotted before the
    student foreign key is changed.
    """
    target_names = {_normalised_person_name(name) for name in student_names}
    all_students = rows(conn.execute("SELECT * FROM students ORDER BY student_id"))
    groups = {}
    for student in all_students:
        normalised_name = _normalised_person_name(student["student_name"])
        if normalised_name in target_names:
            groups.setdefault(normalised_name, []).append(student)

    completed_merges = []
    for duplicate_group in groups.values():
        if len(duplicate_group) < 2:
            continue
        duplicate_group.sort(key=lambda item: (-int(item["active"] or 0), int(item["student_id"])))
        survivor = duplicate_group[0]
        sources = duplicate_group[1:]
        group_ids = [int(item["student_id"]) for item in duplicate_group]

        assignments_by_profile = {}
        combined_assignments = {}
        for profile in duplicate_group:
            profile_id = int(profile["student_id"])
            profile_assignments = rows(conn.execute(
                """
                SELECT sta.*, u.hourly_rate AS tutor_default_rate
                FROM student_tutor_assignments sta
                JOIN users u ON u.user_id = sta.tutor_id
                WHERE sta.student_id = ?
                ORDER BY sta.active DESC, sta.created_at, sta.tutor_id
                """,
                (profile_id,),
            ))
            assignments_by_profile[profile_id] = {}
            for assignment in profile_assignments:
                tutor_id = int(assignment["tutor_id"])
                client_rate = (
                    assignment["client_hourly_rate"]
                    if assignment["client_hourly_rate"] is not None
                    else profile["hourly_rate"]
                )
                legacy_tutor_rate = (
                    profile["tutor_hourly_rate"]
                    if tutor_id == profile["assigned_tutor_id"] else None
                )
                tutor_rate = (
                    assignment["tutor_hourly_rate"]
                    if assignment["tutor_hourly_rate"] is not None
                    else legacy_tutor_rate
                    if legacy_tutor_rate is not None
                    else assignment["tutor_default_rate"]
                )
                effective = {
                    "tutor_id": tutor_id,
                    "subject": assignment["subject"] or "",
                    "client_hourly_rate": float(client_rate or 0),
                    "tutor_hourly_rate": float(tutor_rate or 0),
                    "active": int(assignment["active"] or 0),
                    "created_at": assignment["created_at"] or profile["created_at"],
                }
                assignments_by_profile[profile_id][tutor_id] = effective
                # The survivor wins an unexpected same-tutor conflict; missing metadata
                # is filled from the duplicate without exposing either tutor to the other.
                if tutor_id not in combined_assignments:
                    combined_assignments[tutor_id] = effective
                else:
                    existing = combined_assignments[tutor_id]
                    if not existing["subject"] and effective["subject"]:
                        existing["subject"] = effective["subject"]
                    existing["active"] = max(existing["active"], effective["active"])

        booking_snapshots = {}
        for profile in duplicate_group:
            profile_id = int(profile["student_id"])
            for booking in rows(conn.execute("SELECT * FROM bookings WHERE student_id = ?", (profile_id,))):
                tutor_id = int(booking["tutor_id"])
                assignment = assignments_by_profile[profile_id].get(tutor_id)
                client_rate = booking["client_hourly_rate"]
                if client_rate is None:
                    client_rate = assignment["client_hourly_rate"] if assignment else profile["hourly_rate"]
                tutor_rate = booking["tutor_hourly_rate"]
                if tutor_rate is None:
                    if assignment:
                        tutor_rate = assignment["tutor_hourly_rate"]
                    elif tutor_id == profile["assigned_tutor_id"] and profile["tutor_hourly_rate"] is not None:
                        tutor_rate = profile["tutor_hourly_rate"]
                    else:
                        tutor = conn.execute("SELECT hourly_rate FROM users WHERE user_id = ?", (tutor_id,)).fetchone()
                        tutor_rate = tutor["hourly_rate"] if tutor else 0
                subject = booking["assignment_subject"] or (assignment["subject"] if assignment else "")
                booking_snapshots[int(booking["booking_id"])] = {
                    "duration_minutes": int(booking["duration_minutes"] or 0),
                    "client_hourly_rate": float(client_rate or 0),
                    "tutor_hourly_rate": float(tutor_rate or 0),
                }
                conn.execute(
                    """
                    UPDATE bookings
                    SET client_hourly_rate = ?, tutor_hourly_rate = ?, assignment_subject = ?
                    WHERE booking_id = ?
                    """,
                    (client_rate, tutor_rate, subject, booking["booking_id"]),
                )

            for lesson in rows(conn.execute("SELECT * FROM lesson_records WHERE student_id = ?", (profile_id,))):
                tutor_id = int(lesson["tutor_id"])
                assignment = assignments_by_profile[profile_id].get(tutor_id)
                booking = booking_snapshots.get(int(lesson["booking_id"])) if lesson["booking_id"] else None
                duration = lesson["duration_minutes"]
                if duration is None and booking:
                    duration = booking["duration_minutes"]
                client_rate = lesson["client_hourly_rate"]
                if client_rate is None:
                    client_rate = booking["client_hourly_rate"] if booking else (
                        assignment["client_hourly_rate"] if assignment else profile["hourly_rate"]
                    )
                tutor_rate = lesson["tutor_hourly_rate"]
                if tutor_rate is None:
                    tutor_rate = booking["tutor_hourly_rate"] if booking else (
                        assignment["tutor_hourly_rate"] if assignment else profile["tutor_hourly_rate"] or 0
                    )
                conn.execute(
                    """
                    UPDATE lesson_records
                    SET duration_minutes = ?, client_hourly_rate = ?, tutor_hourly_rate = ?
                    WHERE lesson_record_id = ?
                    """,
                    (duration, client_rate, tutor_rate, lesson["lesson_record_id"]),
                )

        survivor_id = int(survivor["student_id"])
        for assignment in combined_assignments.values():
            existing = conn.execute(
                "SELECT 1 FROM student_tutor_assignments WHERE student_id = ? AND tutor_id = ?",
                (survivor_id, assignment["tutor_id"]),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE student_tutor_assignments
                    SET subject = ?, client_hourly_rate = ?, tutor_hourly_rate = ?, active = ?
                    WHERE student_id = ? AND tutor_id = ?
                    """,
                    (
                        assignment["subject"], assignment["client_hourly_rate"],
                        assignment["tutor_hourly_rate"], assignment["active"],
                        survivor_id, assignment["tutor_id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO student_tutor_assignments
                      (student_id, tutor_id, subject, client_hourly_rate, tutor_hourly_rate, active, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        survivor_id, assignment["tutor_id"], assignment["subject"],
                        assignment["client_hourly_rate"], assignment["tutor_hourly_rate"],
                        assignment["active"], assignment["created_at"],
                    ),
                )

        parent_emails = []
        email_keys = set()
        for profile in duplicate_group:
            for raw_email in re.split(r"[,;\n]+", str(profile["parent_email"] or "")):
                email = raw_email.strip().lower()
                if email and email not in email_keys:
                    email_keys.add(email)
                    parent_emails.append(email)
        primary_assignment = next(
            (item for item in combined_assignments.values() if item["active"]),
            next(iter(combined_assignments.values()), None),
        )
        conn.execute(
            """
            UPDATE students
            SET parent_name = ?, parent_email = ?, year_group = ?, target_school = ?,
                assigned_tutor_id = ?, tutor_hourly_rate = ?, active = ?, created_at = ?
            WHERE student_id = ?
            """,
            (
                _merge_distinct_values(profile["parent_name"] for profile in duplicate_group),
                ", ".join(parent_emails),
                _merge_distinct_values(profile["year_group"] for profile in duplicate_group),
                _merge_distinct_values(profile["target_school"] for profile in duplicate_group),
                primary_assignment["tutor_id"] if primary_assignment else None,
                primary_assignment["tutor_hourly_rate"] if primary_assignment else None,
                max(int(profile["active"] or 0) for profile in duplicate_group),
                min(profile["created_at"] for profile in duplicate_group),
                survivor_id,
            ),
        )

        for source in sources:
            source_id = int(source["student_id"])
            source_audit = {
                "student": source,
                "assignments": list(assignments_by_profile[source_id].values()),
                "booking_ids": [
                    item["booking_id"]
                    for item in conn.execute("SELECT booking_id FROM bookings WHERE student_id = ?", (source_id,))
                ],
                "lesson_record_ids": [
                    item["lesson_record_id"]
                    for item in conn.execute("SELECT lesson_record_id FROM lesson_records WHERE student_id = ?", (source_id,))
                ],
            }
            conn.execute(
                """
                INSERT INTO student_merge_audit
                  (source_student_id, survivor_student_id, student_name, source_profile_json, merged_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source_id, survivor_id, source["student_name"], json.dumps(source_audit), now_iso()),
            )
            conn.execute("UPDATE bookings SET student_id = ? WHERE student_id = ?", (survivor_id, source_id))
            conn.execute("UPDATE lesson_records SET student_id = ? WHERE student_id = ?", (survivor_id, source_id))
            conn.execute("DELETE FROM students WHERE student_id = ?", (source_id,))

        completed_merges.append({
            "student_name": survivor["student_name"],
            "survivor_student_id": survivor_id,
            "source_student_ids": [int(item["student_id"]) for item in sources],
            "profile_ids": group_ids,
        })
    return completed_merges


def init_db() -> None:
    primary_key = "SERIAL PRIMARY KEY" if DATABASE_URL else "INTEGER PRIMARY KEY AUTOINCREMENT"
    binary_type = "BYTEA" if DATABASE_URL else "BLOB"
    with db() as conn:
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS users (
                user_id {primary_key},
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('Master', 'Tutor')),
                hourly_rate REAL NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS students (
                student_id {primary_key},
                student_name TEXT NOT NULL,
                parent_name TEXT NOT NULL DEFAULT '',
                parent_email TEXT NOT NULL DEFAULT '',
                year_group TEXT NOT NULL DEFAULT '',
                target_school TEXT NOT NULL DEFAULT '',
                assigned_tutor_id INTEGER,
                hourly_rate REAL NOT NULL DEFAULT 0,
                tutor_hourly_rate REAL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY(assigned_tutor_id) REFERENCES users(user_id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS student_tutor_assignments (
                student_id INTEGER NOT NULL,
                tutor_id INTEGER NOT NULL,
                subject TEXT NOT NULL DEFAULT '',
                client_hourly_rate REAL,
                tutor_hourly_rate REAL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                PRIMARY KEY(student_id, tutor_id),
                FOREIGN KEY(student_id) REFERENCES students(student_id) ON DELETE CASCADE,
                FOREIGN KEY(tutor_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS bookings (
                booking_id {primary_key},
                series_id TEXT,
                student_id INTEGER NOT NULL,
                tutor_id INTEGER NOT NULL,
                start_at TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL DEFAULT 60,
                status TEXT NOT NULL DEFAULT 'Booked',
                notes TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY(student_id) REFERENCES students(student_id) ON DELETE CASCADE,
                FOREIGN KEY(tutor_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY(created_by) REFERENCES users(user_id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS lesson_records (
                lesson_record_id {primary_key},
                booking_id INTEGER UNIQUE,
                student_id INTEGER NOT NULL,
                tutor_id INTEGER NOT NULL,
                completed_at TEXT NOT NULL,
                attendance_status TEXT NOT NULL DEFAULT 'Completed',
                parent_summary TEXT NOT NULL DEFAULT '',
                emailed_to_parent INTEGER NOT NULL DEFAULT 0,
                timesheet_submitted INTEGER NOT NULL DEFAULT 0,
                timesheet_status TEXT NOT NULL DEFAULT 'Draft',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(booking_id) REFERENCES bookings(booking_id) ON DELETE SET NULL,
                FOREIGN KEY(student_id) REFERENCES students(student_id) ON DELETE CASCADE,
                FOREIGN KEY(tutor_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS expenses (
                expense_id {primary_key},
                expense_date TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Other',
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                created_by INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY(created_by) REFERENCES users(user_id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS tutor_documents (
                document_id {primary_key},
                tutor_id INTEGER NOT NULL,
                document_type TEXT NOT NULL DEFAULT 'Other',
                reference TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                content_type TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                file_data {binary_type},
                notes TEXT NOT NULL DEFAULT '',
                expires_on TEXT,
                uploaded_by INTEGER,
                uploaded_at TEXT NOT NULL,
                FOREIGN KEY(tutor_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY(uploaded_by) REFERENCES users(user_id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS month_locks (
                month TEXT PRIMARY KEY,
                locked_by INTEGER,
                locked_at TEXT NOT NULL,
                FOREIGN KEY(locked_by) REFERENCES users(user_id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS student_merge_audit (
                merge_id {primary_key},
                source_student_id INTEGER NOT NULL UNIQUE,
                survivor_student_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                source_profile_json TEXT NOT NULL,
                merged_at TEXT NOT NULL
            );
            """
        )
        ensure_column(conn, "lesson_records", "timesheet_status", "TEXT NOT NULL DEFAULT 'Draft'")
        ensure_column(conn, "lesson_records", "duration_minutes", "INTEGER")
        ensure_column(conn, "lesson_records", "client_hourly_rate", "REAL")
        ensure_column(conn, "lesson_records", "tutor_hourly_rate", "REAL")
        ensure_column(conn, "students", "tutor_hourly_rate", "REAL")
        ensure_column(conn, "bookings", "series_id", "TEXT")
        ensure_column(conn, "bookings", "client_hourly_rate", "REAL")
        ensure_column(conn, "bookings", "tutor_hourly_rate", "REAL")
        ensure_column(conn, "bookings", "assignment_subject", "TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            INSERT INTO student_tutor_assignments
              (student_id, tutor_id, subject, client_hourly_rate, tutor_hourly_rate, active, created_at)
            SELECT s.student_id, s.assigned_tutor_id, '', NULL, s.tutor_hourly_rate, 1, s.created_at
            FROM students s
            WHERE s.assigned_tutor_id IS NOT NULL
              AND NOT EXISTS (
                SELECT 1 FROM student_tutor_assignments sta
                WHERE sta.student_id = s.student_id AND sta.tutor_id = s.assigned_tutor_id
              )
            """
        )
        conn.execute(
            """
            UPDATE lesson_records
            SET duration_minutes = (SELECT b.duration_minutes FROM bookings b WHERE b.booking_id = lesson_records.booking_id)
            WHERE duration_minutes IS NULL
            """
        )
        conn.execute(
            """
            UPDATE lesson_records
            SET client_hourly_rate = (SELECT s.hourly_rate FROM students s WHERE s.student_id = lesson_records.student_id)
            WHERE client_hourly_rate IS NULL
            """
        )
        conn.execute(
            """
            UPDATE lesson_records
            SET tutor_hourly_rate = (SELECT u.hourly_rate FROM users u WHERE u.user_id = lesson_records.tutor_id)
            WHERE tutor_hourly_rate IS NULL
            """
        )
        # A permanently deleted calendar entry must not continue contributing to
        # finance reports or timesheets. Older versions left the completion row
        # behind because the booking foreign key used ON DELETE SET NULL.
        conn.execute("DELETE FROM lesson_records WHERE booking_id IS NULL")
        if not PERSONAL_WORKSPACE:
            merge_legacy_duplicate_students(conn)


def optional_nonnegative_rate(value, label: str):
    if value in (None, ""):
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Enter a valid {label}.") from error
    if rate < 0:
        raise ValueError(f"{label.capitalize()} cannot be negative.")
    return rate


def validate_student_assignments(conn, payload):
    raw_assignments = payload.get("tutor_assignments")
    if raw_assignments is None:
        legacy_tutor_id = payload.get("assigned_tutor_id")
        raw_assignments = ([{
            "tutor_id": legacy_tutor_id,
            "tutor_hourly_rate": payload.get("tutor_hourly_rate"),
        }] if legacy_tutor_id else [])
    if not isinstance(raw_assignments, list):
        raise ValueError("Tutor assignments must be a list.")
    assignments = []
    tutor_ids = set()
    for item in raw_assignments:
        if not isinstance(item, dict) or not item.get("tutor_id"):
            raise ValueError("Choose a tutor for every assignment.")
        try:
            tutor_id = int(item["tutor_id"])
        except (TypeError, ValueError) as error:
            raise ValueError("Choose a valid tutor.") from error
        if tutor_id in tutor_ids:
            raise ValueError("Each tutor can only be assigned to a student once.")
        tutor_ids.add(tutor_id)
        tutor = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ? AND role = 'Tutor' AND active = 1",
            (tutor_id,),
        ).fetchone()
        if not tutor:
            raise ValueError("Choose an active tutor or leave the student unassigned.")
        assignments.append({
            "tutor_id": tutor_id,
            "subject": str(item.get("subject", "")).strip()[:120],
            "client_hourly_rate": optional_nonnegative_rate(item.get("client_hourly_rate"), "client hourly rate"),
            "tutor_hourly_rate": optional_nonnegative_rate(item.get("tutor_hourly_rate"), "tutor hourly rate"),
        })
    return assignments


def sync_student_assignments(conn, student_id: int, assignments):
    conn.execute("UPDATE student_tutor_assignments SET active = 0 WHERE student_id = ?", (student_id,))
    for assignment in assignments:
        existing = conn.execute(
            "SELECT student_id FROM student_tutor_assignments WHERE student_id = ? AND tutor_id = ?",
            (student_id, assignment["tutor_id"]),
        ).fetchone()
        values = (
            assignment["subject"], assignment["client_hourly_rate"],
            assignment["tutor_hourly_rate"], student_id, assignment["tutor_id"],
        )
        if existing:
            conn.execute(
                """
                UPDATE student_tutor_assignments
                SET subject = ?, client_hourly_rate = ?, tutor_hourly_rate = ?, active = 1
                WHERE student_id = ? AND tutor_id = ?
                """,
                values,
            )
        else:
            conn.execute(
                """
                INSERT INTO student_tutor_assignments
                  (subject, client_hourly_rate, tutor_hourly_rate, active, created_at, student_id, tutor_id)
                VALUES (?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    assignment["subject"], assignment["client_hourly_rate"],
                    assignment["tutor_hourly_rate"], now_iso(), student_id, assignment["tutor_id"],
                ),
            )
    primary = assignments[0] if assignments else None
    conn.execute(
        "UPDATE students SET assigned_tutor_id = ?, tutor_hourly_rate = ? WHERE student_id = ?",
        (
            primary["tutor_id"] if primary else None,
            primary["tutor_hourly_rate"] if primary else None,
            student_id,
        ),
    )


def postmark_configured() -> bool:
    return bool(os.environ.get("POSTMARK_SERVER_TOKEN") and os.environ.get("POSTMARK_FROM_EMAIL"))


def send_postmark_email(
    recipient: str,
    subject: str,
    body: str,
    reply_to: str = "",
    attachments: list[dict] | None = None,
    cc: str = "",
) -> str:
    token = os.environ.get("POSTMARK_SERVER_TOKEN", "").strip()
    from_email = os.environ.get("POSTMARK_FROM_EMAIL", "").strip()
    from_name = POSTMARK_FROM_NAME
    if not token or not from_email:
        raise RuntimeError("Postmark is not configured. Set POSTMARK_SERVER_TOKEN and POSTMARK_FROM_EMAIL.")
    if not recipient:
        raise ValueError("A recipient email address is required.")

    message = {
        "From": f"{from_name} <{from_email}>" if from_name else from_email,
        "To": recipient,
        "Subject": subject,
        "TextBody": body,
        "MessageStream": os.environ.get("POSTMARK_MESSAGE_STREAM", "outbound"),
    }
    if reply_to:
        message["ReplyTo"] = reply_to
    if cc:
        message["Cc"] = cc
    if attachments:
        message["Attachments"] = attachments
    request = Request(
        "https://api.postmarkapp.com/email",
        data=json.dumps(message).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Postmark-Server-Token": token,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        try:
            details = json.loads(details).get("Message", details)
        except json.JSONDecodeError:
            pass
        raise RuntimeError(f"Postmark rejected the email: {details}") from error
    except (URLError, TimeoutError) as error:
        reason = getattr(error, "reason", str(error))
        raise RuntimeError(f"Could not reach Postmark: {reason}") from error
    if result.get("ErrorCode"):
        raise RuntimeError(f"Postmark rejected the email: {result.get('Message', 'Unknown error')}")
    return result.get("MessageID", "")


def send_lesson_email(recipient: str, student_name: str, summary: str, reply_to: str = "") -> str:
    if not recipient:
        raise ValueError("The student does not have a parent email address.")
    body = f"""Student: {student_name}

{summary}

Kind regards,
{BUSINESS_NAME}
"""
    return send_postmark_email(
        recipient,
        f"Lesson Notes - {student_name}",
        body,
        reply_to,
    )


def send_timesheet_email(recipient: str, tutor_name: str, month: str, pdf: bytes) -> str:
    if not recipient:
        raise ValueError("The tutor does not have an email address.")
    try:
        period_label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        period_label = str(month or "selected period")
    safe_tutor = re.sub(r"[^a-z0-9]+", "-", tutor_name.lower()).strip("-") or "tutor"
    filename = f"{BUSINESS_FILE_PREFIX}-timesheet-{month}-{safe_tutor}.pdf"
    body = f"""Hello {tutor_name},

Your {period_label} timesheet has been approved. A copy is attached for your records.

Kind regards,
{BUSINESS_NAME}
"""
    return send_postmark_email(
        recipient,
        f"Approved timesheet - {period_label}",
        body,
        attachments=[{
            "Name": filename,
            "Content": base64.b64encode(pdf).decode("ascii"),
            "ContentType": "application/pdf",
        }],
        cc=TIMESHEET_APPROVAL_CC,
    )


def app_url() -> str:
    configured = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    return f"https://{railway_domain}" if railway_domain else f"the {APP_NAME} website"


def send_tutor_credentials_email(
    recipient: str,
    tutor_name: str,
    temporary_password: str,
    reply_to: str = "",
    reset: bool = False,
) -> str:
    action = "reset" if reset else "created"
    subject = f"Your {APP_NAME} password was reset" if reset else f"Your {APP_NAME} account"
    body = f"""Hello {tutor_name},

Your {APP_NAME} account has been {action}.

Sign in: {app_url()}
Email: {recipient}
Temporary password: {temporary_password}

Please sign in and change this temporary password from Settings as soon as possible.
If you were not expecting this email, contact your account administrator.
"""
    return send_postmark_email(recipient, subject, body, reply_to)


def send_password_reset_email(recipient: str, account_name: str, reset_token: str) -> str:
    reset_url = f"{app_url()}/?reset_token={reset_token}"
    body = f"""Hello {account_name},

A password reset was requested for your {APP_NAME} account.

Choose a new password using this link:
{reset_url}

The link expires in one hour and can only be used once. If you did not request
this reset, you can ignore this email and your current password will continue to work.

Kind regards,
{BUSINESS_NAME}
"""
    return send_postmark_email(recipient, "Reset your TutorFlow password", body)


def query_period(query):
    month = query.get("month", [""])[0]
    start = query.get("start", [""])[0]
    end = query.get("end", [""])[0]
    if month:
        year, month_num = [int(part) for part in month.split("-")]
        start_dt = datetime(year, month_num, 1)
        end_dt = datetime(year + (month_num == 12), 1 if month_num == 12 else month_num + 1, 1)
        return start_dt.isoformat(), end_dt.isoformat()
    if start and end:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
        if end_date < start_date:
            raise ValueError("The end date cannot be before the start date.")
        return f"{start_date.isoformat()}T00:00:00", f"{(end_date + timedelta(days=1)).isoformat()}T00:00:00"
    today = datetime.now()
    start_dt = datetime(today.year, today.month, 1)
    end_dt = datetime(today.year + (today.month == 12), 1 if today.month == 12 else today.month + 1, 1)
    return start_dt.isoformat(), end_dt.isoformat()


def normalize_month(value: str) -> str:
    month = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Choose a valid calendar month.")
    return month


def month_is_locked(conn, value: str) -> bool:
    month = normalize_month(str(value)[:7])
    return bool(conn.execute("SELECT 1 FROM month_locks WHERE month = ?", (month,)).fetchone())


def locked_month_message(value: str) -> str:
    month = normalize_month(str(value)[:7])
    label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    return f"{label} is locked for invoicing. Unlock the month from the Calendar before making changes."


def overlapping_booking(conn, student_id: int, tutor_id: int, start_at: datetime,
                        duration_minutes: int, exclude_booking_id: int | None = None):
    """Return the first active lesson that overlaps for either the student or tutor."""
    candidates = rows(conn.execute(
        """
        SELECT b.booking_id, b.student_id, b.tutor_id, b.start_at, b.duration_minutes,
               s.student_name, u.name AS tutor_name
        FROM bookings b
        JOIN students s ON s.student_id = b.student_id
        JOIN users u ON u.user_id = b.tutor_id
        WHERE b.status != 'Cancelled' AND (b.student_id = ? OR b.tutor_id = ?)
        ORDER BY b.start_at
        """,
        (student_id, tutor_id),
    ))
    proposed_end = start_at + timedelta(minutes=duration_minutes)
    for candidate in candidates:
        if exclude_booking_id is not None and candidate["booking_id"] == exclude_booking_id:
            continue
        existing_start = datetime.fromisoformat(candidate["start_at"])
        existing_end = existing_start + timedelta(minutes=int(candidate["duration_minutes"] or 0))
        if start_at < existing_end and proposed_end > existing_start:
            return candidate
    return None


def overlap_message(conflict) -> str:
    start = datetime.fromisoformat(conflict["start_at"])
    end = start + timedelta(minutes=int(conflict["duration_minutes"] or 0))
    return (
        f"This lesson overlaps with {conflict['student_name']} on "
        f"{start.strftime('%d %B %Y')} from {start.strftime('%H:%M')} to {end.strftime('%H:%M')}. "
        "Choose a different time."
    )


def financial_lessons(conn, start_date: date, end_date: date):
    return rows(conn.execute(
        """
        SELECT lr.completed_at,
               COALESCE(lr.duration_minutes, b.duration_minutes, 0) AS duration_minutes,
               COALESCE(lr.client_hourly_rate, s.hourly_rate, 0) AS student_rate,
               COALESCE(lr.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate, 0) AS tutor_rate
        FROM lesson_records lr
        LEFT JOIN bookings b ON b.booking_id = lr.booking_id
        JOIN students s ON s.student_id = lr.student_id
        JOIN users u ON u.user_id = lr.tutor_id
        WHERE lr.completed_at >= ? AND lr.completed_at < ?
        """,
        (f"{start_date.isoformat()}T00:00:00", f"{end_date.isoformat()}T00:00:00"),
    ))


def projected_booked_lessons(conn, start_date: date, end_date: date):
    """Return scheduled, unfinished lessons that contribute to the period forecast."""
    return rows(conn.execute(
        """
        SELECT b.start_at,
               COALESCE(b.duration_minutes, 0) AS duration_minutes,
               COALESCE(b.client_hourly_rate, sta.client_hourly_rate, s.hourly_rate, 0) AS student_rate,
               COALESCE(b.tutor_hourly_rate, sta.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate, 0) AS tutor_rate
        FROM bookings b
        JOIN students s ON s.student_id = b.student_id
        JOIN users u ON u.user_id = b.tutor_id
        LEFT JOIN student_tutor_assignments sta
          ON sta.student_id = b.student_id AND sta.tutor_id = b.tutor_id
        WHERE b.status = 'Booked' AND b.start_at >= ? AND b.start_at < ?
        """,
        (f"{start_date.isoformat()}T00:00:00", f"{end_date.isoformat()}T00:00:00"),
    ))


def period_expenses(conn, start_date: date, end_date: date):
    return rows(conn.execute(
        """
        SELECT expense_id, expense_date, category, description, amount, created_at
        FROM expenses
        WHERE expense_date >= ? AND expense_date < ?
        ORDER BY expense_date DESC, expense_id DESC
        """,
        (start_date.isoformat(), end_date.isoformat()),
    ))


def finance_csv(summary, projection, expenses, period_label: str) -> str:
    from io import StringIO

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow([f"{BUSINESS_NAME} - Internal Finance Report"])
    writer.writerow(["Period", period_label])
    writer.writerow([])
    writer.writerow(["Metric", "Amount (GBP)"])
    writer.writerow(["Gross income", summary["gross_income"]])
    if not PERSONAL_WORKSPACE:
        writer.writerow(["Tutor costs", summary["tutor_costs"]])
        writer.writerow(["Gross margin", summary["gross_margin"]])
    writer.writerow(["Other expenses", summary["expenses"]])
    writer.writerow(["Net income", summary["net_income"]])
    writer.writerow([])
    writer.writerow(["Projection based on completed and currently booked lessons"])
    writer.writerow(["Projected gross income", projection["gross_income"]])
    if not PERSONAL_WORKSPACE:
        writer.writerow(["Projected tutor costs", projection["tutor_costs"]])
        writer.writerow(["Projected net commission", projection["gross_margin"]])
    writer.writerow(["Remaining booked lessons", projection["remaining_booked_count"]])
    writer.writerow([])
    writer.writerow(["Expense date", "Category", "Description", "Amount (GBP)"])
    for expense in expenses:
        writer.writerow([
            expense.get("expense_date", ""),
            expense.get("category", ""),
            expense.get("description", ""),
            expense.get("amount", 0),
        ])
    return output.getvalue()


def build_timesheet_pdf(lessons, tutor, month: str) -> bytes:
    """Build a monthly teaching record or agency tutor timesheet."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    deep_green = colors.HexColor("#123F42")
    teal = colors.HexColor("#16877C")
    gold = colors.HexColor("#D8B164")
    paper = colors.HexColor("#FBF7EF")
    ink = colors.HexColor("#203238")
    muted = colors.HexColor("#617278")
    line = colors.HexColor("#D8DED9")

    try:
        period_label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        period_label = str(month or "Selected period")

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TimesheetTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=20,
        leading=23,
        textColor=deep_green,
        spaceAfter=2 * mm,
    )
    company_style = ParagraphStyle(
        "Company",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=11,
        textColor=teal,
        spaceAfter=1 * mm,
    )
    meta_label = ParagraphStyle(
        "MetaLabel",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=9,
        textColor=muted,
        spaceAfter=1,
    )
    meta_value = ParagraphStyle(
        "MetaValue",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=12,
        textColor=ink,
    )
    cell_style = ParagraphStyle(
        "Cell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=ink,
    )
    cell_right = ParagraphStyle("CellRight", parent=cell_style, alignment=TA_RIGHT)
    cell_center = ParagraphStyle("CellCenter", parent=cell_style, alignment=TA_CENTER)
    header_style = ParagraphStyle(
        "TableHeader",
        parent=cell_style,
        fontName="Helvetica-Bold",
        fontSize=7.2,
        leading=9,
        textColor=colors.white,
        alignment=TA_CENTER,
    )
    small_style = ParagraphStyle(
        "Small",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=10,
        textColor=muted,
    )

    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=13 * mm,
        bottomMargin=15 * mm,
        title=f"{BUSINESS_NAME} - {period_label} {'Teaching Record' if PERSONAL_WORKSPACE else 'Tutor Timesheet'}",
        author=BUSINESS_NAME,
        subject="Monthly teaching record" if PERSONAL_WORKSPACE else "Monthly tutor timesheet",
    )

    def add_footer(canvas, doc):
        canvas.saveState()
        width, _height = landscape(A4)
        canvas.setStrokeColor(line)
        canvas.line(doc.leftMargin, 10 * mm, width - doc.rightMargin, 10 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(muted)
        canvas.drawString(doc.leftMargin, 6.5 * mm, f"{BUSINESS_NAME} | {'Teaching record' if PERSONAL_WORKSPACE else 'Tutor timesheet'}")
        canvas.drawRightString(width - doc.rightMargin, 6.5 * mm, f"Page {doc.page}")
        canvas.restoreState()

    story = [
        Table(
            [[
                Paragraph(escape(BUSINESS_NAME.upper()), company_style),
                Paragraph("PERSONAL TEACHING RECORD" if PERSONAL_WORKSPACE else "OFFICIAL TUTOR RECORD", ParagraphStyle("Record", parent=company_style, alignment=TA_RIGHT, textColor=gold)),
            ]],
            colWidths=[125 * mm, 132 * mm],
            style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), paper),
                ("LINEBELOW", (0, 0), (-1, -1), 2.5, gold),
                ("LEFTPADDING", (0, 0), (-1, -1), 4 * mm),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4 * mm),
                ("TOPPADDING", (0, 0), (-1, -1), 3 * mm),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3 * mm),
            ]),
        ),
        Spacer(1, 6 * mm),
        Paragraph("Monthly Teaching Record" if PERSONAL_WORKSPACE else "Monthly Tutor Timesheet", title_style),
        Spacer(1, 2 * mm),
    ]

    tutor_name = escape(str(tutor.get("name") or "Tutor"))
    tutor_email = escape(str(tutor.get("email") or ""))
    prepared = datetime.now().strftime("%d %B %Y")
    metadata = Table(
        [[
            Paragraph("NAME" if PERSONAL_WORKSPACE else "TUTOR", meta_label),
            Paragraph("EMAIL", meta_label),
            Paragraph("PERIOD", meta_label),
            Paragraph("PREPARED", meta_label),
        ], [
            Paragraph(tutor_name, meta_value),
            Paragraph(tutor_email, meta_value),
            Paragraph(escape(period_label), meta_value),
            Paragraph(prepared, meta_value),
        ]],
        colWidths=[64 * mm, 82 * mm, 58 * mm, 53 * mm],
        style=TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), paper),
            ("BOX", (0, 0), (-1, -1), 0.7, line),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3 * mm),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3 * mm),
            ("TOPPADDING", (0, 0), (-1, 0), 2.5 * mm),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 0),
            ("TOPPADDING", (0, 1), (-1, 1), 0),
            ("BOTTOMPADDING", (0, 1), (-1, 1), 3 * mm),
        ]),
    )
    story.extend([metadata, Spacer(1, 6 * mm)])

    table_rows = [[
        Paragraph("DATE", header_style),
        Paragraph("STUDENT", header_style),
        Paragraph("DURATION", header_style),
        Paragraph("HOURLY FEE", header_style),
        Paragraph("AMOUNT", header_style),
        Paragraph("ATTENDANCE", header_style),
        Paragraph("RECORD STATUS" if PERSONAL_WORKSPACE else "TIMESHEET STATUS", header_style),
    ]]
    total_minutes = 0
    total_amount = 0.0
    for lesson in lessons:
        minutes = int(lesson.get("duration_minutes") or 0)
        rate = float(lesson.get("tutor_rate") or 0)
        amount = (minutes / 60) * rate
        total_minutes += minutes
        total_amount += amount
        raw_date = lesson.get("start_at") or lesson.get("completed_at") or ""
        try:
            lesson_date = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00")).strftime("%d %b %Y")
        except ValueError:
            lesson_date = str(raw_date)[:10]
        timesheet_status = lesson.get("timesheet_status") or ("Submitted" if lesson.get("timesheet_submitted") else "Draft")
        table_rows.append([
            Paragraph(escape(lesson_date), cell_center),
            Paragraph(escape(str(lesson.get("student_name") or "")), cell_style),
            Paragraph(f"{minutes} min", cell_center),
            Paragraph(f"GBP {rate:,.2f}", cell_right),
            Paragraph(f"GBP {amount:,.2f}", cell_right),
            Paragraph(escape(str(lesson.get("attendance_status") or "Completed")), cell_center),
            Paragraph(escape(str(timesheet_status)), cell_center),
        ])

    if lessons:
        table_rows.append([
            Paragraph("TOTAL", ParagraphStyle("TotalLabel", parent=header_style, alignment=TA_RIGHT)),
            "",
            Paragraph(f"{total_minutes / 60:.2f} hours", ParagraphStyle("TotalHours", parent=header_style, alignment=TA_CENTER)),
            "",
            Paragraph(f"GBP {total_amount:,.2f}", ParagraphStyle("TotalAmount", parent=header_style, alignment=TA_RIGHT)),
            "",
            "",
        ])
    else:
        table_rows.append([Paragraph("No completed lessons recorded for this period.", cell_style), "", "", "", "", "", ""])

    lesson_table = Table(
        table_rows,
        colWidths=[27 * mm, 57 * mm, 27 * mm, 31 * mm, 31 * mm, 39 * mm, 45 * mm],
        repeatRows=1,
        style=TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), deep_green),
            ("GRID", (0, 0), (-1, -2 if lessons else -1), 0.45, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2.2 * mm),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2.2 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 2.2 * mm),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2 * mm),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2 if lessons else -1), [colors.white, paper]),
            ("SPAN", (0, -1), (1, -1)) if lessons else ("SPAN", (0, 1), (-1, 1)),
            ("BACKGROUND", (0, -1), (-1, -1), teal if lessons else paper),
            ("TEXTCOLOR", (0, -1), (-1, -1), colors.white if lessons else ink),
            ("LINEABOVE", (0, -1), (-1, -1), 1, gold if lessons else line),
        ]),
    )
    story.extend([lesson_table, Spacer(1, 6 * mm)])

    summary = Table(
        [[
            Paragraph(f"<b>{len(lessons)}</b><br/><font size='7'>LESSONS</font>", ParagraphStyle("Summary", parent=meta_value, alignment=TA_CENTER)),
            Paragraph(f"<b>{total_minutes / 60:.2f}</b><br/><font size='7'>TOTAL HOURS</font>", ParagraphStyle("Summary2", parent=meta_value, alignment=TA_CENTER)),
            Paragraph(f"<b>GBP {total_amount:,.2f}</b><br/><font size='7'>{'TOTAL INCOME' if PERSONAL_WORKSPACE else 'TOTAL PAYABLE'}</font>", ParagraphStyle("Summary3", parent=meta_value, alignment=TA_CENTER)),
            Paragraph("I confirm that the lessons listed above are a true and accurate record.", small_style),
        ]],
        colWidths=[38 * mm, 45 * mm, 52 * mm, 122 * mm],
        style=TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.7, line),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, line),
            ("BACKGROUND", (0, 0), (2, 0), paper),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3 * mm),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3 * mm),
            ("TOPPADDING", (0, 0), (-1, -1), 3 * mm),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3 * mm),
        ]),
    )
    story.extend([summary, Spacer(1, 8 * mm)])

    signatures = Table(
        [[
            Paragraph(("Prepared by: " if PERSONAL_WORKSPACE else "Tutor signature: ") + "____________________________________", small_style),
            Paragraph("" if PERSONAL_WORKSPACE else "Approved by: ____________________________________", small_style),
            Paragraph("Date: ____________________", small_style),
        ]],
        colWidths=[96 * mm, 96 * mm, 65 * mm],
        style=TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3 * mm),
        ]),
    )
    story.append(signatures)
    document.build(story, onFirstPage=add_footer, onLaterPages=add_footer)
    return output.getvalue()


def build_invoicing_workbook(lessons, period_label: str, group_by: str = "date") -> bytes:
    """Build the master-only agency invoicing workbook."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.table import Table, TableStyleInfo

    if group_by not in {"date", "student", "tutor"}:
        raise ValueError("Report grouping must be date, student, or tutor.")

    def lesson_datetime(lesson):
        raw = lesson.get("start_at") or lesson.get("completed_at") or ""
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
        except (TypeError, ValueError):
            return datetime.min

    sort_keys = {
        "date": lambda lesson: (lesson_datetime(lesson), str(lesson.get("student_name", "")).lower()),
        "student": lambda lesson: (str(lesson.get("student_name", "")).lower(), lesson_datetime(lesson)),
        "tutor": lambda lesson: (str(lesson.get("tutor_name", "")).lower(), lesson_datetime(lesson)),
    }
    ordered_lessons = sorted(lessons, key=sort_keys[group_by])

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Lessons"
    sheet.sheet_view.showGridLines = False

    dark_green = "123F42"
    teal = "16877C"
    pale_gold = "F5E9CC"
    pale_green = "EAF3EE"
    white = "FFFFFF"
    muted = "617278"
    thin_line = Side(style="thin", color="D8DED9")

    sheet.merge_cells("A1:K1")
    sheet["A1"] = f"{BUSINESS_NAME} - Completed Lesson Invoice Report"
    sheet["A1"].font = Font(size=18, bold=True, color=white)
    sheet["A1"].fill = PatternFill("solid", fgColor=dark_green)
    sheet["A1"].alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 30

    sheet["A2"] = "Period"
    sheet["B2"] = period_label
    sheet["D2"] = "Ordered by"
    sheet["E2"] = group_by.title()
    for cell in (sheet["A2"], sheet["D2"]):
        cell.font = Font(bold=True, color=muted)

    summary = (
        ("Completed lessons", len(ordered_lessons)),
        ("Client invoiced", None),
        ("Tutor pay", None),
        ("Agency commission", None),
    )
    for index, (label, value) in enumerate(summary):
        column = 1 + index * 2
        label_cell = sheet.cell(row=4, column=column, value=label)
        value_cell = sheet.cell(row=5, column=column, value=value)
        label_cell.font = Font(bold=True, color=dark_green)
        label_cell.fill = PatternFill("solid", fgColor=pale_gold)
        value_cell.font = Font(size=14, bold=True, color=teal)
        value_cell.fill = PatternFill("solid", fgColor=pale_green)
        label_cell.border = value_cell.border = Border(bottom=thin_line)

    headers = [
        "Date", "Start time", "Student", "Tutor", "Lesson length (minutes)",
        "Client hourly rate", "Client invoice amount", "Tutor hourly rate",
        "Tutor pay", "Agency commission", "Attendance",
    ]
    header_row = 7
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(row=header_row, column=column, value=header)
        cell.font = Font(bold=True, color=white)
        cell.fill = PatternFill("solid", fgColor=teal)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=thin_line)
    sheet.row_dimensions[header_row].height = 34

    first_data_row = header_row + 1
    for row_number, lesson in enumerate(ordered_lessons, start=first_data_row):
        when = lesson_datetime(lesson)
        if when == datetime.min:
            lesson_date, lesson_time = None, None
        else:
            lesson_date, lesson_time = when.date(), when.time().replace(second=0, microsecond=0)
        minutes = int(lesson.get("duration_minutes") or 0)
        client_rate = float(lesson.get("student_rate") or 0)
        tutor_rate = float(lesson.get("tutor_rate") or 0)
        values = [
            lesson_date,
            lesson_time,
            lesson.get("student_name", ""),
            lesson.get("tutor_name", ""),
            minutes,
            client_rate,
            f"=ROUND(E{row_number}*F{row_number}/60,2)",
            tutor_rate,
            f"=ROUND(E{row_number}*H{row_number}/60,2)",
            f"=G{row_number}-I{row_number}",
            lesson.get("attendance_status", ""),
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_number, column=column, value=value)
            cell.border = Border(bottom=thin_line)
            if row_number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F7FAF8")

    last_data_row = max(first_data_row, header_row + len(ordered_lessons))
    if ordered_lessons:
        sheet["A5"] = len(ordered_lessons)
        sheet["C5"] = f"=SUM(G{first_data_row}:G{last_data_row})"
        sheet["E5"] = f"=SUM(I{first_data_row}:I{last_data_row})"
        sheet["G5"] = f"=SUM(J{first_data_row}:J{last_data_row})"
        table = Table(displayName="CompletedLessons", ref=f"A{header_row}:K{last_data_row}")
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showFirstColumn=False, showLastColumn=False,
            showRowStripes=False, showColumnStripes=False,
        )
        sheet.add_table(table)
    else:
        sheet["A5"] = 0
        sheet["C5"] = sheet["E5"] = sheet["G5"] = 0

    for cell in (sheet["C5"], sheet["E5"], sheet["G5"]):
        cell.number_format = '£#,##0.00'
    for row_number in range(first_data_row, last_data_row + 1):
        sheet.cell(row=row_number, column=1).number_format = "dd/mm/yyyy"
        sheet.cell(row=row_number, column=2).number_format = "hh:mm"
        for column in (6, 7, 8, 9, 10):
            sheet.cell(row=row_number, column=column).number_format = '£#,##0.00'

    widths = {"A": 13, "B": 12, "C": 24, "D": 24, "E": 20, "F": 18,
              "G": 20, "H": 18, "I": 15, "J": 19, "K": 16}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = f"A{first_data_row}"
    sheet.auto_filter.ref = f"A{header_row}:K{last_data_row}"
    sheet.print_title_rows = f"1:{header_row}"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def build_simple_invoice_list_workbook(lessons, period_label: str, group_by: str = "date") -> bytes:
    """Build a concise master-only lesson list for client invoicing."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.table import Table, TableStyleInfo

    if group_by not in {"date", "student"}:
        raise ValueError("Simple invoice list ordering must be date or student.")

    def lesson_datetime(lesson):
        raw = lesson.get("start_at") or lesson.get("completed_at") or ""
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
        except (TypeError, ValueError):
            return datetime.min

    sort_key = (
        (lambda lesson: (str(lesson.get("student_name", "")).lower(), lesson_datetime(lesson)))
        if group_by == "student"
        else (lambda lesson: (lesson_datetime(lesson), str(lesson.get("student_name", "")).lower()))
    )
    ordered_lessons = sorted(lessons, key=sort_key)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Invoice list"
    sheet.sheet_view.showGridLines = False

    dark_green = "123F42"
    teal = "16877C"
    pale_gold = "F5E9CC"
    white = "FFFFFF"
    muted = "617278"
    thin_line = Side(style="thin", color="D8DED9")

    sheet["A2"] = f"{BUSINESS_NAME} - Monthly Lesson Invoice List"
    sheet["A2"].font = Font(name="Arial", size=14, bold=True, color=dark_green)
    sheet["A3"] = "Period"
    sheet["B3"] = period_label
    sheet["D3"] = "Ordered by"
    sheet["E3"] = group_by.title()
    for cell in (sheet["A3"], sheet["D3"]):
        cell.font = Font(name="Arial", size=10, bold=True, color=muted)

    sheet["A5"] = "Lessons"
    sheet["B5"] = len(ordered_lessons)
    sheet["D5"] = "Total lesson cost"
    sheet["E5"] = 0
    for cell in (sheet["A5"], sheet["D5"]):
        cell.font = Font(name="Arial", size=10, bold=True, color=dark_green)
        cell.fill = PatternFill("solid", fgColor=pale_gold)
    for cell in (sheet["B5"], sheet["E5"]):
        cell.font = Font(name="Arial", size=12, bold=True, color=teal)
        cell.border = Border(bottom=thin_line)

    headers = ["Date", "Student", "Tutor", "Lesson length (minutes)", "Time", "Lesson cost"]
    header_row = 7
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(row=header_row, column=column, value=header)
        cell.font = Font(name="Arial", size=10, bold=True, color=white)
        cell.fill = PatternFill("solid", fgColor=teal)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.row_dimensions[header_row].height = 32

    first_data_row = header_row + 1
    for row_number, lesson in enumerate(ordered_lessons, start=first_data_row):
        when = lesson_datetime(lesson)
        lesson_date = None if when == datetime.min else when.date()
        lesson_time = None if when == datetime.min else when.time().replace(second=0, microsecond=0)
        minutes = int(lesson.get("duration_minutes") or 0)
        client_rate = float(lesson.get("student_rate") or 0)
        lesson_cost = round(minutes * client_rate / 60, 2)
        values = [
            lesson_date,
            lesson.get("student_name", ""),
            lesson.get("tutor_name", ""),
            minutes,
            lesson_time,
            lesson_cost,
        ]
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_number, column=column, value=value)
            cell.font = Font(name="Arial", size=10, color="203238")
            cell.border = Border(bottom=thin_line)
            if row_number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F7FAF8")

    if ordered_lessons:
        last_data_row = header_row + len(ordered_lessons)
        sheet["E5"] = f"=SUM(F{first_data_row}:F{last_data_row})"
        table = Table(displayName="MonthlyInvoiceLessons", ref=f"A{header_row}:F{last_data_row}")
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showFirstColumn=False, showLastColumn=False,
            showRowStripes=False, showColumnStripes=False,
        )
        sheet.add_table(table)
    else:
        last_data_row = header_row

    sheet["E5"].number_format = '£#,##0.00'
    for row_number in range(first_data_row, last_data_row + 1):
        sheet.cell(row=row_number, column=1).number_format = "dd/mm/yyyy"
        sheet.cell(row=row_number, column=5).number_format = "hh:mm"
        sheet.cell(row=row_number, column=6).number_format = '£#,##0.00'

    widths = {"A": 13, "B": 26, "C": 24, "D": 22, "E": 12, "F": 16}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = f"A{first_data_row}"
    sheet.auto_filter.ref = f"A{header_row}:F{last_data_row}"
    sheet.print_title_rows = f"1:{header_row}"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        rel = unquote(urlparse(path).path).lstrip("/") or "index.html"
        requested = (PUBLIC / rel).resolve()
        try:
            requested.relative_to(PUBLIC.resolve())
        except ValueError:
            return str(PUBLIC / "__not_found__")
        return str(requested)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def send_json(self, data, status=200):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_csv(self, filename: str, content: str):
        payload = content.encode("utf-8-sig")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_file(self, path: Path, filename: str, content_type: str):
        payload = path.read_bytes()
        return self.send_bytes(payload, filename, content_type)

    def send_bytes(self, payload: bytes, filename: str, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def current_user(self):
        raw = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie(raw)
        morsel = jar.get(SESSION_COOKIE)
        if not morsel:
            return None
        with db() as conn:
            row = conn.execute(
                """
                SELECT u.user_id, u.name, u.email, u.role, u.hourly_rate
                FROM sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.token = ? AND u.active = 1
                """,
                (morsel.value,),
            ).fetchone()
        return dict(row) if row else None

    def require_user(self):
        user = self.current_user()
        if not user:
            self.send_json({"error": "Please sign in."}, 401)
            return None
        return user

    def require_master(self):
        user = self.require_user()
        if not user:
            return None
        if user["role"] != "Master":
            self.send_json({"error": "Master access required."}, 403)
            return None
        return user

    def visible_student_filter(self, user):
        if user["role"] == "Master":
            return "", []
        return "WHERE s.assigned_tutor_id = ?", [user["user_id"]]

    def visible_booking_filter(self, user, prefix="WHERE"):
        if user["role"] == "Master":
            return "", []
        return f"{prefix} b.tutor_id = ?", [user["user_id"]]

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith("/api/"):
            return self.route_get(path, query)
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self.route_post(parsed.path)
        return self.send_json({"error": "Not found"}, 404)

    def route_get(self, path, query):
        if path == "/api/business":
            return self.send_json({"business_name": BUSINESS_NAME, "app_name": APP_NAME,
                                   "workspace_name": WORKSPACE_NAME,
                                   "personal_workspace": PERSONAL_WORKSPACE})

        if path == "/api/health":
            try:
                with db() as conn:
                    conn.execute("SELECT 1").fetchone()
                return self.send_json(
                    {
                        "status": "ok",
                        "database": "postgresql" if DATABASE_URL else "sqlite",
                        "postmark": postmark_configured(),
                    }
                )
            except Exception as error:
                print(f"Health check database error: {error}", flush=True)
                return self.send_json({"status": "error", "database": "unavailable"}, 503)

        if path == "/api/setup-status":
            with db() as conn:
                has_master = bool(conn.execute("SELECT 1 FROM users WHERE role = 'Master' LIMIT 1").fetchone())
            return self.send_json({"has_master": has_master})

        if path == "/api/session":
            return self.send_json({"user": self.current_user()})

        user = self.require_user()
        if not user:
            return

        if path == "/api/users":
            if not self.require_master():
                return
            with db() as conn:
                tutors = rows(conn.execute(
                    """
                    SELECT u.user_id, u.name, u.email, u.role, u.hourly_rate, u.active,
                           (SELECT COUNT(*) FROM tutor_documents td WHERE td.tutor_id = u.user_id) AS document_count
                    FROM users u
                    WHERE (? = 0 OR u.user_id = ?)
                    ORDER BY u.role, u.name
                    """
                    , (int(PERSONAL_WORKSPACE), user["user_id"])
                ))
            return self.send_json({"users": tutors})

        if path == "/api/tutor-documents":
            if not self.require_master():
                return
            try:
                tutor_id = int(query.get("tutor_id", [""])[0])
            except (TypeError, ValueError):
                return self.send_json({"error": "Choose a tutor."}, 400)
            with db() as conn:
                tutor = conn.execute(
                    "SELECT user_id, name FROM users WHERE user_id = ? AND role = 'Tutor'",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Tutor not found."}, 404)
                documents = rows(conn.execute(
                    """
                    SELECT td.document_id, td.tutor_id, td.document_type, td.reference,
                           td.filename, td.content_type, td.file_size, td.notes,
                           td.expires_on, td.uploaded_at, u.name AS uploaded_by_name,
                           CASE WHEN td.file_data IS NULL THEN 0 ELSE 1 END AS has_file
                    FROM tutor_documents td
                    LEFT JOIN users u ON u.user_id = td.uploaded_by
                    WHERE td.tutor_id = ?
                    ORDER BY CASE WHEN td.expires_on IS NULL OR td.expires_on = '' THEN 1 ELSE 0 END,
                             td.expires_on, td.uploaded_at DESC
                    """,
                    (tutor_id,),
                ))
            return self.send_json({"tutor": dict(tutor), "documents": documents})

        if path.startswith("/api/tutor-documents/") and path.endswith("/download"):
            if not self.require_master():
                return
            try:
                document_id = int(path.split("/")[3])
            except (IndexError, ValueError):
                return self.send_json({"error": "Document not found."}, 404)
            with db() as conn:
                document = conn.execute(
                    """
                    SELECT filename, content_type, file_data
                    FROM tutor_documents
                    WHERE document_id = ?
                    """,
                    (document_id,),
                ).fetchone()
            if not document or document["file_data"] is None:
                return self.send_json({"error": "No file is stored for this record."}, 404)
            content = document["file_data"]
            if isinstance(content, memoryview):
                content = content.tobytes()
            return self.send_bytes(
                bytes(content),
                safe_document_filename(document["filename"]) or "tutor-document",
                document["content_type"] or "application/octet-stream",
            )

        if path == "/api/students":
            with db() as conn:
                if user["role"] == "Master":
                    students = rows(conn.execute(
                        """
                        SELECT s.*
                        FROM students s
                        ORDER BY s.active DESC, s.student_name
                        """
                    ))
                    assignment_rows = rows(conn.execute(
                        """
                        SELECT sta.student_id, sta.tutor_id, sta.subject,
                               sta.client_hourly_rate, sta.tutor_hourly_rate,
                               sta.active AS assignment_active,
                               u.name AS tutor_name, u.active AS tutor_active,
                               u.hourly_rate AS tutor_default_rate,
                               COALESCE(sta.client_hourly_rate, s.hourly_rate, 0) AS effective_client_rate,
                               COALESCE(sta.tutor_hourly_rate, u.hourly_rate, 0) AS effective_tutor_rate
                        FROM student_tutor_assignments sta
                        JOIN students s ON s.student_id = sta.student_id
                        JOIN users u ON u.user_id = sta.tutor_id
                        WHERE sta.active = 1
                        ORDER BY u.name
                        """
                    ))
                    by_student = {}
                    for assignment in assignment_rows:
                        by_student.setdefault(assignment["student_id"], []).append(assignment)
                    for student in students:
                        student["assignments"] = by_student.get(student["student_id"], [])
                        student["tutor_name"] = ", ".join(
                            assignment["tutor_name"] for assignment in student["assignments"]
                        )
                else:
                    students = rows(conn.execute(
                        """
                        SELECT s.student_id, s.student_name, s.parent_name, s.parent_email,
                               s.year_group, s.target_school, sta.tutor_id AS assigned_tutor_id,
                               COALESCE(sta.tutor_hourly_rate, u.hourly_rate, 0) AS tutor_rate,
                               s.active, s.created_at, u.name AS tutor_name,
                               sta.subject AS assignment_subject
                        FROM students s
                        JOIN student_tutor_assignments sta ON sta.student_id = s.student_id
                        JOIN users u ON u.user_id = sta.tutor_id
                        WHERE sta.tutor_id = ? AND sta.active = 1
                        ORDER BY s.active DESC, s.student_name
                        """,
                        (user["user_id"],),
                    ))
            return self.send_json({"students": students})

        if path == "/api/bookings":
            overdue_only = query.get("overdue", ["0"])[0] == "1"
            month = query.get("month", [datetime.now().strftime("%Y-%m")])[0]
            if overdue_only:
                date_filter = "b.start_at < ? AND b.status NOT IN ('Completed', 'Cancelled')"
                date_params = [now_iso()]
            else:
                start, end = query_period({"month": [month]})
                date_filter = "b.start_at >= ? AND b.start_at < ?"
                date_params = [start, end]
            where, params = self.visible_booking_filter(user, "AND")
            booking_columns = (
                "b.*" if user["role"] == "Master"
                else "b.booking_id, b.series_id, b.student_id, b.tutor_id, b.start_at, "
                     "b.duration_minutes, b.status, b.notes, b.tutor_hourly_rate, "
                     "b.assignment_subject, b.created_by, b.created_at"
            )
            with db() as conn:
                month_lock = None if overdue_only else conn.execute(
                    """
                    SELECT ml.month, ml.locked_at, u.name AS locked_by_name
                    FROM month_locks ml
                    LEFT JOIN users u ON u.user_id = ml.locked_by
                    WHERE ml.month = ?
                    """,
                    (normalize_month(month),),
                ).fetchone()
                bookings = rows(conn.execute(
                    f"""
                    SELECT {booking_columns}, s.student_name, s.parent_email, u.name AS tutor_name,
                           CASE WHEN EXISTS (
                             SELECT 1 FROM month_locks ml WHERE ml.month = SUBSTR(b.start_at, 1, 7)
                           ) THEN 1 ELSE 0 END AS month_locked,
                           lr.parent_summary, lr.attendance_status, lr.emailed_to_parent
                    FROM bookings b
                    JOIN students s ON s.student_id = b.student_id
                    JOIN users u ON u.user_id = b.tutor_id
                    LEFT JOIN lesson_records lr ON lr.booking_id = b.booking_id
                    WHERE {date_filter} {where}
                    ORDER BY b.start_at
                    """,
                    [*date_params, *params],
                ))
            return self.send_json({
                "bookings": bookings,
                "month_locked": bool(month_lock),
                "month_lock": dict(month_lock) if month_lock else None,
            })

        if path == "/api/reports/tutor-monthly-summary":
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Tutor billing summaries are only available in the agency workspace."}, 404)
            if user["role"] != "Master":
                return self.send_json({"error": "Master access required."}, 403)
            try:
                month = normalize_month(query.get("month", [datetime.now().strftime("%Y-%m")])[0])
                if month < "2026-04":
                    raise ValueError("Tutor billing history begins in April 2026.")
                if month > datetime.now().strftime("%Y-%m"):
                    raise ValueError("Choose the current month or an earlier month.")
                start, end = query_period({"month": [month]})
            except (TypeError, ValueError) as error:
                return self.send_json({"error": str(error)}, 400)

            with db() as conn:
                completed = rows(conn.execute(
                    """
                    SELECT lr.tutor_id, u.name AS tutor_name,
                           COALESCE(lr.duration_minutes, b.duration_minutes, 0) AS duration_minutes,
                           COALESCE(lr.client_hourly_rate, s.hourly_rate, 0) AS client_hourly_rate,
                           COALESCE(lr.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate, 0) AS tutor_hourly_rate
                    FROM lesson_records lr
                    LEFT JOIN bookings b ON b.booking_id = lr.booking_id
                    JOIN students s ON s.student_id = lr.student_id
                    JOIN users u ON u.user_id = lr.tutor_id
                    WHERE lr.completed_at >= ? AND lr.completed_at < ?
                    ORDER BY LOWER(u.name), lr.completed_at, lr.lesson_record_id
                    """,
                    (start, end),
                ))

            tutor_totals = {}
            for lesson in completed:
                tutor_id = int(lesson["tutor_id"])
                tutor = tutor_totals.setdefault(tutor_id, {
                    "tutor_id": tutor_id,
                    "tutor_name": lesson["tutor_name"],
                    "lesson_count": 0,
                    "gross_billed": 0.0,
                    "tutor_net": 0.0,
                })
                hours = float(lesson.get("duration_minutes") or 0) / 60
                tutor["lesson_count"] += 1
                tutor["gross_billed"] += hours * float(lesson.get("client_hourly_rate") or 0)
                tutor["tutor_net"] += hours * float(lesson.get("tutor_hourly_rate") or 0)

            tutors = []
            for tutor in tutor_totals.values():
                tutor["gross_billed"] = round(tutor["gross_billed"], 2)
                tutor["tutor_net"] = round(tutor["tutor_net"], 2)
                tutor["commission"] = round(tutor["gross_billed"] - tutor["tutor_net"], 2)
                tutors.append(tutor)
            tutors.sort(key=lambda item: item["tutor_name"].casefold())

            totals = {
                "lesson_count": sum(item["lesson_count"] for item in tutors),
                "gross_billed": round(sum(item["gross_billed"] for item in tutors), 2),
                "commission": round(sum(item["commission"] for item in tutors), 2),
                "tutor_net": round(sum(item["tutor_net"] for item in tutors), 2),
            }
            return self.send_json({
                "month": month,
                "period_label": datetime.strptime(month, "%Y-%m").strftime("%B %Y"),
                "tutors": tutors,
                "totals": totals,
            })

        if path == "/api/reports/lessons":
            try:
                start, end = query_period(query)
            except ValueError as error:
                return self.send_json({"error": str(error)}, 400)
            report_format = query.get("format", [""])[0].lower()
            group_by = query.get("group_by", ["date"])[0].lower()
            if group_by not in {"date", "student", "tutor"}:
                return self.send_json({"error": "Report grouping must be date, student, or tutor."}, 400)
            if report_format in {"xlsx", "invoice_list_xlsx"} and (PERSONAL_WORKSPACE or user["role"] != "Master"):
                return self.send_json({"error": "Agency invoicing workbooks are available to the master account only."}, 403)
            if report_format == "invoice_list_xlsx" and group_by not in {"date", "student"}:
                return self.send_json({"error": "Simple invoice lists can be ordered by date or student."}, 400)
            clauses = ["lr.completed_at >= ?", "lr.completed_at < ?"]
            params = [start, end]
            if user["role"] != "Master" or PERSONAL_WORKSPACE:
                clauses.append("lr.tutor_id = ?")
                params.append(user["user_id"])
            elif not PERSONAL_WORKSPACE and query.get("tutor_id", [""])[0]:
                clauses.append("lr.tutor_id = ?")
                params.append(query["tutor_id"][0])
            if query.get("student_id", [""])[0]:
                clauses.append("lr.student_id = ?")
                params.append(query["student_id"][0])
            rate_columns = (
                "COALESCE(lr.client_hourly_rate, s.hourly_rate) AS student_rate, COALESCE(lr.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate) AS tutor_rate"
                if user["role"] == "Master"
                else "COALESCE(lr.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate) AS tutor_rate"
            )
            lesson_record_columns = (
                "lr.*" if user["role"] == "Master"
                else "lr.lesson_record_id, lr.booking_id, lr.student_id, lr.tutor_id, "
                     "lr.completed_at, lr.attendance_status, lr.parent_summary, "
                     "lr.emailed_to_parent, lr.timesheet_submitted, lr.timesheet_status, "
                     "lr.created_at, lr.updated_at"
            )
            with db() as conn:
                lessons = rows(conn.execute(
                    f"""
                    SELECT {lesson_record_columns}, b.start_at, COALESCE(lr.duration_minutes, b.duration_minutes) AS duration_minutes,
                           s.student_name, s.parent_email,
                           {rate_columns}, u.name AS tutor_name
                    FROM lesson_records lr
                    LEFT JOIN bookings b ON b.booking_id = lr.booking_id
                    JOIN students s ON s.student_id = lr.student_id
                    JOIN users u ON u.user_id = lr.tutor_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY lr.completed_at DESC
                    """,
                    params,
                ))
            if report_format in {"xlsx", "invoice_list_xlsx"}:
                month_value = query.get("month", [""])[0]
                if month_value:
                    period_label = datetime.strptime(month_value, "%Y-%m").strftime("%B %Y")
                    safe_period = month_value
                else:
                    start_value = query.get("start", [start[:10]])[0]
                    end_value = query.get("end", [(datetime.fromisoformat(end) - timedelta(days=1)).date().isoformat()])[0]
                    period_label = f"{date.fromisoformat(start_value).strftime('%d %B %Y')} to {date.fromisoformat(end_value).strftime('%d %B %Y')}"
                    safe_period = f"{start_value}-to-{end_value}"
                safe_period = re.sub(r"[^0-9a-z-]+", "-", safe_period.lower()).strip("-") or "report"
                if report_format == "invoice_list_xlsx":
                    return self.send_bytes(
                        build_simple_invoice_list_workbook(lessons, period_label, group_by),
                        f"{BUSINESS_FILE_PREFIX}-invoice-list-{safe_period}.xlsx",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                return self.send_bytes(
                    build_invoicing_workbook(lessons, period_label, group_by),
                    f"{BUSINESS_FILE_PREFIX}-invoicing-{safe_period}.xlsx",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            if report_format == "csv":
                if PERSONAL_WORKSPACE:
                    return self.export_personal_lessons_csv(lessons, query.get("month", [start[:7]])[0])
                if user["role"] == "Master":
                    month = query.get("month", [start[:7]])[0]
                    return self.export_invoicing_csv(lessons, month)
                return self.export_lessons_csv(lessons, "tutor_rate")
            return self.send_json({"lessons": lessons})

        if path == "/api/timesheet":
            start, end = query_period(query)
            month = query.get("month", [datetime.now().strftime("%Y-%m")])[0]
            lesson_order = query.get("order", ["date"])[0].lower()
            if lesson_order not in {"date", "student"}:
                return self.send_json({"error": "Timesheet order must be 'date' or 'student'."}, 400)
            order_clause = (
                "LOWER(s.student_name), COALESCE(b.start_at, lr.completed_at), lr.lesson_record_id"
                if lesson_order == "student" else
                "COALESCE(b.start_at, lr.completed_at), LOWER(s.student_name), lr.lesson_record_id"
            )
            tutor_id = user["user_id"] if user["role"] != "Master" or PERSONAL_WORKSPACE else int(query.get("tutor_id", [user["user_id"]])[0] or user["user_id"])
            lesson_record_columns = (
                "lr.*" if user["role"] == "Master"
                else "lr.lesson_record_id, lr.booking_id, lr.student_id, lr.tutor_id, "
                     "lr.completed_at, lr.attendance_status, lr.parent_summary, "
                     "lr.emailed_to_parent, lr.timesheet_submitted, lr.timesheet_status, "
                     "lr.created_at, lr.updated_at"
            )
            with db() as conn:
                tutor_record = conn.execute(
                    "SELECT user_id, name, email, hourly_rate FROM users WHERE user_id = ?",
                    (tutor_id,),
                ).fetchone()
                tutor = dict(tutor_record) if tutor_record else None
                rate_expression = (
                    "COALESCE(lr.client_hourly_rate, s.hourly_rate, 0)"
                    if PERSONAL_WORKSPACE else
                    "COALESCE(lr.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate)"
                )
                lessons = rows(conn.execute(
                    f"""
                    SELECT {lesson_record_columns}, b.start_at, COALESCE(lr.duration_minutes, b.duration_minutes) AS duration_minutes,
                           s.student_name, {rate_expression} AS tutor_rate,
                           u.name AS tutor_name
                    FROM lesson_records lr
                    LEFT JOIN bookings b ON b.booking_id = lr.booking_id
                    JOIN students s ON s.student_id = lr.student_id
                    JOIN users u ON u.user_id = lr.tutor_id
                    WHERE lr.tutor_id = ? AND lr.completed_at >= ? AND lr.completed_at < ?
                    ORDER BY {order_clause}
                    """,
                    (tutor_id, start, end),
                ))
            if not tutor:
                return self.send_json({"error": "Tutor not found"}, 404)
            download_format = query.get("format", [""])[0].lower()
            if download_format == "csv":
                return self.export_timesheet_csv(lessons, tutor, month)
            if download_format == "pdf":
                filename_name = re.sub(r"[^a-z0-9]+", "-", tutor["name"].lower()).strip("-") or "tutor"
                filename_month = re.sub(r"[^0-9-]+", "", month) or datetime.now().strftime("%Y-%m")
                return self.send_bytes(
                    build_timesheet_pdf(lessons, tutor, month),
                    f"{BUSINESS_FILE_PREFIX}-timesheet-{filename_month}-{filename_name}.pdf",
                    "application/pdf",
                )
            return self.send_json({"lessons": lessons})

        if path == "/api/finance/summary":
            if not self.require_master():
                return
            period = query.get("period", ["month"])[0].lower()
            anchor_value = query.get("anchor", [date.today().isoformat()])[0]
            try:
                start_date, end_date = reporting_period(period, anchor_value)
                anchor = date.fromisoformat(anchor_value)
            except (TypeError, ValueError) as error:
                return self.send_json({"error": str(error)}, 400)
            with db() as conn:
                expenses = period_expenses(conn, start_date, end_date)
                completed_lessons = financial_lessons(conn, start_date, end_date)
                remaining_bookings = projected_booked_lessons(conn, start_date, end_date)
                summary = calculate_finances(completed_lessons, expenses)
                projection = calculate_finances(completed_lessons + remaining_bookings, expenses)
                projection["completed_lesson_count"] = len(completed_lessons)
                projection["remaining_booked_count"] = len(remaining_bookings)
                vat_start = rolling_year_start(anchor)
                rolling_turnover = calculate_finances(
                    financial_lessons(conn, vat_start, anchor + timedelta(days=1)),
                    [],
                )["gross_income"]
                rolling_series = []
                current_month = anchor.replace(day=1)
                for offset in range(-11, 1):
                    point_month = shift_month(current_month, offset)
                    point_end = anchor if offset == 0 else shift_month(point_month, 1) - timedelta(days=1)
                    point_start = rolling_year_start(point_end)
                    point_total = calculate_finances(
                        financial_lessons(conn, point_start, point_end + timedelta(days=1)),
                        [],
                    )["gross_income"]
                    rolling_series.append({"month": point_end.strftime("%Y-%m"), "turnover": point_total})
            threshold = vat_threshold()
            period_label = f"{start_date.strftime('%d %b %Y')} to {(end_date - timedelta(days=1)).strftime('%d %b %Y')}"
            vat = {
                "rolling_start": vat_start.isoformat(),
                "rolling_end": anchor.isoformat(),
                "turnover": rolling_turnover,
                "threshold": threshold,
                "headroom": round(threshold - rolling_turnover, 2),
                "percent": round((rolling_turnover / threshold * 100) if threshold else 0, 1),
                "over_threshold": rolling_turnover > threshold,
                "series": rolling_series,
            }
            if query.get("format", [""])[0].lower() == "csv":
                filename = f"{BUSINESS_FILE_PREFIX}-finance-{period}-{anchor.isoformat()}.csv"
                return self.send_csv(filename, finance_csv(summary, projection, expenses, period_label))
            return self.send_json({
                "period": period,
                "period_label": period_label,
                "summary": summary,
                "projection": projection,
                "expenses": expenses,
                "vat": vat,
            })

        if path == "/api/expenses":
            if not self.require_master():
                return
            period = query.get("period", ["month"])[0].lower()
            anchor_value = query.get("anchor", [date.today().isoformat()])[0]
            try:
                start_date, end_date = reporting_period(period, anchor_value)
            except (TypeError, ValueError) as error:
                return self.send_json({"error": str(error)}, 400)
            with db() as conn:
                expenses = period_expenses(conn, start_date, end_date)
            return self.send_json({"expenses": expenses})

        if path == "/api/backup":
            if not self.require_master():
                return
            filename = f"{BUSINESS_FILE_PREFIX}-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
            payload = BytesIO()
            with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
                if not DATABASE_URL and DB_PATH.exists():
                    archive.write(DB_PATH, "agency.sqlite3")
                with db() as conn:
                    for table in (
                        "users", "students", "student_tutor_assignments", "bookings", "lesson_records",
                        "expenses", "month_locks", "student_merge_audit",
                    ):
                        archive.writestr(
                            f"{table}.json",
                            json.dumps(rows(conn.execute(f"SELECT * FROM {table}")), indent=2),
                        )
                    document_rows = rows(conn.execute(
                        """
                        SELECT document_id, tutor_id, document_type, reference, filename,
                               content_type, file_size, notes, expires_on, uploaded_by, uploaded_at
                        FROM tutor_documents
                        ORDER BY document_id
                        """
                    ))
                    archive.writestr("tutor_documents.json", json.dumps(document_rows, indent=2))
                    for document in conn.execute(
                        "SELECT document_id, filename, file_data FROM tutor_documents WHERE file_data IS NOT NULL"
                    ):
                        content = document["file_data"]
                        if isinstance(content, memoryview):
                            content = content.tobytes()
                        filename_part = safe_document_filename(document["filename"]) or "document.bin"
                        archive.writestr(
                            f"tutor-documents/{document['document_id']}-{filename_part}",
                            bytes(content),
                        )
                archive.writestr("created_at.txt", now_iso())
            return self.send_bytes(payload.getvalue(), filename, "application/zip")

        return self.send_json({"error": "Not found"}, 404)

    def route_post(self, path):
        payload = self.read_json()

        if path == "/api/setup":
            with db() as conn:
                if conn.execute("SELECT 1 FROM users WHERE role = 'Master' LIMIT 1").fetchone():
                    return self.send_json({"error": "Master account already exists."}, 400)
                conn.execute(
                    "INSERT INTO users (name, email, password_hash, role, created_at) VALUES (?, ?, ?, 'Master', ?)",
                    (payload["name"], payload["email"].lower(), hash_password(payload["password"]), now_iso()),
                )
            return self.send_json({"ok": True})

        if path == "/api/login":
            with db() as conn:
                row = conn.execute("SELECT * FROM users WHERE email = ? AND active = 1", (payload["email"].lower(),)).fetchone()
                if not row or not check_password(payload["password"], row["password_hash"]):
                    return self.send_json({"error": "Invalid login details."}, 401)
                token = secrets.token_urlsafe(32)
                conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, row["user_id"], now_iso()))
                user = {"user_id": row["user_id"], "name": row["name"], "email": row["email"], "role": row["role"], "hourly_rate": row["hourly_rate"]}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            secure = "; Secure" if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("COOKIE_SECURE") == "1" else ""
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax{secure}")
            self.end_headers()
            self.wfile.write(json.dumps({"user": user}).encode("utf-8"))
            return

        if path == "/api/password-reset/request":
            email = str(payload.get("email", "")).strip().lower()
            generic_message = "If an active TutorFlow account uses that email, a reset link has been sent."
            with db() as conn:
                account = conn.execute(
                    "SELECT user_id, name, email FROM users WHERE email = ? AND active = 1",
                    (email,),
                ).fetchone()
                if account:
                    reset_token = secrets.token_urlsafe(32)
                    token_hash = hashlib.sha256(reset_token.encode("utf-8")).hexdigest()
                    created_at = now_iso()
                    expires_at = (datetime.now() + timedelta(hours=1)).replace(microsecond=0).isoformat()
                    conn.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (account["user_id"],))
                    conn.execute(
                        "INSERT INTO password_reset_tokens (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                        (token_hash, account["user_id"], expires_at, created_at),
                    )
            if account:
                try:
                    send_password_reset_email(account["email"], account["name"], reset_token)
                except (RuntimeError, ValueError) as error:
                    print(f"Password reset email failed for user {account['user_id']}: {error}", flush=True)
                    with db() as conn:
                        conn.execute("DELETE FROM password_reset_tokens WHERE token_hash = ?", (token_hash,))
            return self.send_json({"ok": True, "message": generic_message})

        if path == "/api/password-reset/complete":
            reset_token = str(payload.get("token", ""))
            new_password = str(payload.get("new_password", ""))
            if len(new_password) < 10:
                return self.send_json({"error": "Use a password containing at least 10 characters."}, 400)
            token_hash = hashlib.sha256(reset_token.encode("utf-8")).hexdigest()
            with db() as conn:
                token_record = conn.execute(
                    "SELECT token_hash, user_id, expires_at, used_at FROM password_reset_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                if not token_record or token_record["used_at"] or datetime.fromisoformat(token_record["expires_at"]) < datetime.now():
                    return self.send_json({"error": "This password reset link is invalid or has expired."}, 400)
                conn.execute(
                    "UPDATE users SET password_hash = ? WHERE user_id = ?",
                    (hash_password(new_password), token_record["user_id"]),
                )
                conn.execute(
                    "UPDATE password_reset_tokens SET used_at = ? WHERE token_hash = ?",
                    (now_iso(), token_hash),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (token_record["user_id"],))
            return self.send_json({"ok": True})

        user = self.require_user()
        if not user:
            return

        if path == "/api/logout":
            raw = self.headers.get("Cookie", "")
            jar = cookies.SimpleCookie(raw)
            token = jar.get(SESSION_COOKIE)
            if token:
                with db() as conn:
                    conn.execute("DELETE FROM sessions WHERE token = ?", (token.value,))
            self.send_response(200)
            secure = "; Secure" if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("COOKIE_SECURE") == "1" else ""
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return

        if path == "/api/account/password":
            if not payload.get("new_password"):
                return self.send_json({"error": "Enter a new password."}, 400)
            with db() as conn:
                row = conn.execute("SELECT password_hash FROM users WHERE user_id = ?", (user["user_id"],)).fetchone()
                if not row or not check_password(payload.get("current_password", ""), row["password_hash"]):
                    return self.send_json({"error": "Current password is incorrect."}, 400)
                conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (hash_password(payload["new_password"]), user["user_id"]))
            return self.send_json({"ok": True})

        if path == "/api/tutor-documents":
            if not self.require_master():
                return
            allowed_categories = {
                "DBS check record",
                "Signed terms",
                "Insurance",
                "Qualification",
                "Identity / right to work",
                "Other",
            }
            document_type = str(payload.get("document_type") or "Other").strip()
            reference = str(payload.get("reference") or "").strip()[:160]
            notes = str(payload.get("notes") or "").strip()[:1000]
            expires_on = str(payload.get("expires_on") or "").strip() or None
            if document_type not in allowed_categories:
                return self.send_json({"error": "Choose a valid document category."}, 400)
            if expires_on:
                try:
                    date.fromisoformat(expires_on)
                except ValueError:
                    return self.send_json({"error": "Choose a valid review or expiry date."}, 400)
            try:
                tutor_id = int(payload.get("tutor_id"))
            except (TypeError, ValueError):
                return self.send_json({"error": "Choose a tutor."}, 400)

            encoded_file = str(payload.get("file_data") or "").strip()
            filename = ""
            content_type = ""
            file_content = None
            if encoded_file:
                if document_type == "DBS check record":
                    return self.send_json(
                        {"error": "For data minimisation, record the DBS check details rather than uploading a certificate copy."},
                        400,
                    )
                if len(encoded_file) > (MAX_TUTOR_DOCUMENT_BYTES * 4 // 3) + 16:
                    return self.send_json({"error": "Files must be no larger than 5 MB."}, 400)
                try:
                    file_content = base64.b64decode(encoded_file, validate=True)
                except (binascii.Error, ValueError):
                    return self.send_json({"error": "The uploaded file could not be read."}, 400)
                try:
                    filename, content_type = validate_tutor_document(
                        payload.get("filename", ""),
                        payload.get("content_type", ""),
                        file_content,
                    )
                except ValueError as error:
                    return self.send_json({"error": str(error)}, 400)
            elif not reference and not notes:
                return self.send_json(
                    {"error": "Attach a file or save a reference/note for this record."},
                    400,
                )

            with db() as conn:
                tutor = conn.execute(
                    "SELECT user_id FROM users WHERE user_id = ? AND role = 'Tutor'",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Tutor not found."}, 404)
                conn.execute(
                    """
                    INSERT INTO tutor_documents (
                        tutor_id, document_type, reference, filename, content_type,
                        file_size, file_data, notes, expires_on, uploaded_by, uploaded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tutor_id,
                        document_type,
                        reference,
                        filename,
                        content_type,
                        len(file_content or b""),
                        file_content,
                        notes,
                        expires_on,
                        user["user_id"],
                        now_iso(),
                    ),
                )
            return self.send_json({"ok": True})

        if path.startswith("/api/tutor-documents/") and path.endswith("/delete"):
            if not self.require_master():
                return
            try:
                document_id = int(path.split("/")[3])
            except (IndexError, ValueError):
                return self.send_json({"error": "Document not found."}, 404)
            with db() as conn:
                document = conn.execute(
                    "SELECT document_id FROM tutor_documents WHERE document_id = ?",
                    (document_id,),
                ).fetchone()
                if not document:
                    return self.send_json({"error": "Document not found."}, 404)
                conn.execute("DELETE FROM tutor_documents WHERE document_id = ?", (document_id,))
            return self.send_json({"ok": True})

        if path == "/api/users":
            if not self.require_master():
                return
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Tutor accounts are disabled in this personal workspace."}, 404)
            temp_password = payload.get("password") or f"Tutor-{secrets.token_urlsafe(5)}"
            tutor_email = payload["email"].strip().lower()
            with db() as conn:
                conn.execute(
                    """
                    INSERT INTO users (name, email, password_hash, role, hourly_rate, active, created_at)
                    VALUES (?, ?, ?, 'Tutor', ?, 1, ?)
                    """,
                    (payload["name"], tutor_email, hash_password(temp_password), float(payload.get("hourly_rate") or 0), now_iso()),
                )
            email_sent = False
            email_error = ""
            try:
                send_tutor_credentials_email(
                    tutor_email,
                    payload["name"],
                    temp_password,
                    user.get("email", ""),
                )
                email_sent = True
            except (RuntimeError, ValueError) as error:
                email_error = str(error)
            return self.send_json(
                {
                    "ok": True,
                    "temporary_password": temp_password,
                    "email": tutor_email,
                    "email_sent": email_sent,
                    "email_error": email_error,
                }
            )

        if path.startswith("/api/users/") and path.endswith("/reset-password"):
            if not self.require_master():
                return
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Tutor accounts are disabled in this personal workspace."}, 404)
            tutor_id = int(path.split("/")[3])
            temp_password = f"Tutor-{secrets.token_urlsafe(5)}"
            with db() as conn:
                tutor = conn.execute(
                    "SELECT name, email FROM users WHERE user_id = ? AND role = 'Tutor'",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Tutor not found."}, 404)
                conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ? AND role = 'Tutor'", (hash_password(temp_password), tutor_id))
            email_sent = False
            email_error = ""
            try:
                send_tutor_credentials_email(
                    tutor["email"],
                    tutor["name"],
                    temp_password,
                    user.get("email", ""),
                    reset=True,
                )
                email_sent = True
            except (RuntimeError, ValueError) as error:
                email_error = str(error)
            return self.send_json(
                {
                    "ok": True,
                    "temporary_password": temp_password,
                    "email": tutor["email"],
                    "email_sent": email_sent,
                    "email_error": email_error,
                }
            )

        if path.startswith("/api/users/") and path.endswith("/update"):
            if not self.require_master():
                return
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Tutor accounts are disabled in this personal workspace."}, 404)
            tutor_id = int(path.split("/")[3])
            with db() as conn:
                conn.execute(
                    """
                    UPDATE users
                    SET name = ?, email = ?, hourly_rate = ?
                    WHERE user_id = ? AND role = 'Tutor'
                    """,
                    (
                        payload["name"],
                        payload["email"].lower(),
                        float(payload.get("hourly_rate") or 0),
                        tutor_id,
                    ),
                )
            return self.send_json({"ok": True})

        if path.startswith("/api/users/") and path.endswith("/status"):
            if not self.require_master():
                return
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Tutor accounts are disabled in this personal workspace."}, 404)
            tutor_id = int(path.split("/")[3])
            active = 1 if payload.get("active") else 0
            with db() as conn:
                tutor = conn.execute(
                    "SELECT user_id FROM users WHERE user_id = ? AND role = 'Tutor'",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Tutor not found."}, 404)
                conn.execute("UPDATE users SET active = ? WHERE user_id = ?", (active, tutor_id))
                if not active:
                    conn.execute("DELETE FROM sessions WHERE user_id = ?", (tutor_id,))
            return self.send_json({"ok": True, "active": bool(active)})

        if path.startswith("/api/users/") and path.endswith("/delete"):
            if not self.require_master():
                return
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Tutor accounts are disabled in this personal workspace."}, 404)
            tutor_id = int(path.split("/")[3])
            with db() as conn:
                tutor = conn.execute(
                    "SELECT name FROM users WHERE user_id = ? AND role = 'Tutor'",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Tutor not found."}, 404)
                usage = conn.execute(
                    """
                    SELECT
                      (SELECT COUNT(*) FROM bookings WHERE tutor_id = ?) AS booking_count,
                      (SELECT COUNT(*) FROM lesson_records WHERE tutor_id = ?) AS lesson_count,
                      (SELECT COUNT(*) FROM student_tutor_assignments WHERE tutor_id = ? AND active = 1) AS student_count
                    """,
                    (tutor_id, tutor_id, tutor_id),
                ).fetchone()
                if usage["booking_count"] or usage["lesson_count"]:
                    return self.send_json(
                        {
                            "error": "This tutor has booking or lesson history and cannot be removed. Make the account inactive instead."
                        },
                        409,
                    )
                conn.execute("DELETE FROM users WHERE user_id = ?", (tutor_id,))
            return self.send_json(
                {"ok": True, "unassigned_students": usage["student_count"]}
            )

        if path == "/api/students":
            if not self.require_master():
                return
            try:
                parent_emails = normalize_email_list(payload.get("parent_email", ""))
                client_rate = float(payload.get("hourly_rate") or 0)
            except (TypeError, ValueError) as error:
                return self.send_json({"error": str(error)}, 400)
            if client_rate < 0:
                return self.send_json({"error": "Hourly rates cannot be negative."}, 400)
            with db() as conn:
                if PERSONAL_WORKSPACE:
                    assigned_tutor_id = user["user_id"]
                    tutor_rate = 0
                    assignments = []
                else:
                    try:
                        assignments = validate_student_assignments(conn, payload)
                        primary = assignments[0] if assignments else None
                        assigned_tutor_id = primary["tutor_id"] if primary else None
                        tutor_rate = (
                            primary["tutor_hourly_rate"] if primary
                            else optional_nonnegative_rate(payload.get("tutor_hourly_rate"), "tutor hourly rate")
                        )
                    except ValueError as error:
                        return self.send_json({"error": str(error)}, 400)
                created = conn.execute(
                    """
                    INSERT INTO students
                      (student_name, parent_name, parent_email, year_group, target_school,
                       assigned_tutor_id, hourly_rate, tutor_hourly_rate, active, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    RETURNING student_id
                    """,
                    (
                        payload["student_name"],
                        payload.get("parent_name", ""),
                        parent_emails,
                        payload.get("year_group", ""),
                        payload.get("target_school", ""),
                        assigned_tutor_id,
                        client_rate,
                        tutor_rate,
                        now_iso(),
                    ),
                ).fetchone()
                student_id = created["student_id"]
                if not PERSONAL_WORKSPACE:
                    sync_student_assignments(conn, student_id, assignments)
                    if not assignments and tutor_rate is not None:
                        conn.execute(
                            "UPDATE students SET tutor_hourly_rate = ? WHERE student_id = ?",
                            (tutor_rate, student_id),
                        )
            return self.send_json({"ok": True, "student_id": student_id})

        if path.startswith("/api/students/") and path.endswith("/assign"):
            if not self.require_master():
                return
            student_id = int(path.split("/")[3])
            with db() as conn:
                if PERSONAL_WORKSPACE:
                    conn.execute(
                        "UPDATE students SET assigned_tutor_id = ?, tutor_hourly_rate = 0 WHERE student_id = ?",
                        (user["user_id"], student_id),
                    )
                else:
                    try:
                        assignments = validate_student_assignments(conn, payload)
                    except ValueError as error:
                        return self.send_json({"error": str(error)}, 400)
                    sync_student_assignments(conn, student_id, assignments)
            return self.send_json({"ok": True})

        if path.startswith("/api/students/") and path.endswith("/update"):
            if not self.require_master():
                return
            student_id = int(path.split("/")[3])
            try:
                parent_emails = normalize_email_list(payload.get("parent_email", ""))
                client_rate = float(payload.get("hourly_rate") or 0)
            except (TypeError, ValueError) as error:
                return self.send_json({"error": str(error)}, 400)
            if client_rate < 0:
                return self.send_json({"error": "Hourly rates cannot be negative."}, 400)
            with db() as conn:
                if PERSONAL_WORKSPACE:
                    assigned_tutor_id = user["user_id"]
                    tutor_rate = 0
                    assignments = []
                else:
                    try:
                        assignments = validate_student_assignments(conn, payload)
                        primary = assignments[0] if assignments else None
                        assigned_tutor_id = primary["tutor_id"] if primary else None
                        tutor_rate = (
                            primary["tutor_hourly_rate"] if primary
                            else optional_nonnegative_rate(payload.get("tutor_hourly_rate"), "tutor hourly rate")
                        )
                    except ValueError as error:
                        return self.send_json({"error": str(error)}, 400)
                conn.execute(
                    """
                    UPDATE students
                    SET student_name = ?, parent_name = ?, parent_email = ?, year_group = ?,
                        target_school = ?, assigned_tutor_id = ?, hourly_rate = ?,
                        tutor_hourly_rate = ?, active = ?
                    WHERE student_id = ?
                    """,
                    (
                        payload["student_name"],
                        payload.get("parent_name", ""),
                        parent_emails,
                        payload.get("year_group", ""),
                        payload.get("target_school", ""),
                        assigned_tutor_id,
                        client_rate,
                        tutor_rate,
                        1 if payload.get("active", True) else 0,
                        student_id,
                    ),
                )
                if not PERSONAL_WORKSPACE:
                    sync_student_assignments(conn, student_id, assignments)
                    if not assignments and tutor_rate is not None:
                        conn.execute(
                            "UPDATE students SET tutor_hourly_rate = ? WHERE student_id = ?",
                            (tutor_rate, student_id),
                        )
            return self.send_json({"ok": True})

        if path.startswith("/api/students/") and path.endswith("/remove"):
            if not self.require_master():
                return
            student_id = int(path.split("/")[3])
            mode = payload.get("mode", "")
            if mode not in {"unassign", "archive", "delete"}:
                return self.send_json({"error": "Choose unassign, archive, or delete."}, 400)
            if PERSONAL_WORKSPACE and mode == "unassign":
                return self.send_json(
                    {"error": "Students in your personal workspace remain assigned to you. Archive the student instead."},
                    400,
                )
            with db() as conn:
                student = conn.execute(
                    "SELECT student_id, student_name FROM students WHERE student_id = ?",
                    (student_id,),
                ).fetchone()
                if not student:
                    return self.send_json({"error": "Student not found."}, 404)
                counts = conn.execute(
                    """
                    SELECT
                      (SELECT COUNT(*) FROM bookings WHERE student_id = ?) AS booking_count,
                      (SELECT COUNT(*) FROM lesson_records WHERE student_id = ?) AS lesson_count
                    """,
                    (student_id, student_id),
                ).fetchone()
                if mode == "delete" and conn.execute(
                    """
                    SELECT 1
                    FROM bookings b
                    JOIN month_locks ml ON ml.month = SUBSTR(b.start_at, 1, 7)
                    WHERE b.student_id = ?
                    LIMIT 1
                    """,
                    (student_id,),
                ).fetchone():
                    return self.send_json(
                        {"error": "This student has lessons in a locked invoicing month. Unlock the affected month before deleting the student and their records."},
                        423,
                    )
                if mode == "unassign":
                    conn.execute("UPDATE students SET assigned_tutor_id = NULL WHERE student_id = ?", (student_id,))
                    conn.execute("UPDATE student_tutor_assignments SET active = 0 WHERE student_id = ?", (student_id,))
                elif mode == "archive":
                    conn.execute("UPDATE students SET assigned_tutor_id = NULL, active = 0 WHERE student_id = ?", (student_id,))
                    conn.execute("UPDATE student_tutor_assignments SET active = 0 WHERE student_id = ?", (student_id,))
                else:
                    conn.execute("DELETE FROM students WHERE student_id = ?", (student_id,))
            return self.send_json({
                "ok": True,
                "mode": mode,
                "deleted_bookings": counts["booking_count"] if mode == "delete" else 0,
                "deleted_lesson_records": counts["lesson_count"] if mode == "delete" else 0,
            })

        if path == "/api/expenses":
            if not self.require_master():
                return
            description = str(payload.get("description", "")).strip()
            category = str(payload.get("category", "Other")).strip() or "Other"
            try:
                expense_date = date.fromisoformat(str(payload.get("expense_date", ""))).isoformat()
                amount = round(float(payload.get("amount")), 2)
            except (TypeError, ValueError):
                return self.send_json({"error": "Enter a valid expense date and amount."}, 400)
            if not description:
                return self.send_json({"error": "Enter an expense description."}, 400)
            if amount <= 0:
                return self.send_json({"error": "Expense amount must be greater than zero."}, 400)
            with db() as conn:
                conn.execute(
                    """
                    INSERT INTO expenses (expense_date, category, description, amount, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (expense_date, category, description, amount, user["user_id"], now_iso()),
                )
            return self.send_json({"ok": True})

        if path.startswith("/api/expenses/") and path.endswith("/delete"):
            if not self.require_master():
                return
            expense_id = int(path.split("/")[3])
            with db() as conn:
                existing = conn.execute("SELECT expense_id FROM expenses WHERE expense_id = ?", (expense_id,)).fetchone()
                if not existing:
                    return self.send_json({"error": "Expense not found."}, 404)
                conn.execute("DELETE FROM expenses WHERE expense_id = ?", (expense_id,))
            return self.send_json({"ok": True})

        if path == "/api/month-locks":
            if not self.require_master():
                return
            try:
                month = normalize_month(payload.get("month", ""))
            except ValueError as error:
                return self.send_json({"error": str(error)}, 400)
            locked = bool(payload.get("locked"))
            with db() as conn:
                if locked:
                    conn.execute(
                        """
                        INSERT INTO month_locks (month, locked_by, locked_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(month) DO UPDATE SET
                          locked_by = excluded.locked_by,
                          locked_at = excluded.locked_at
                        """,
                        (month, user["user_id"], now_iso()),
                    )
                else:
                    conn.execute("DELETE FROM month_locks WHERE month = ?", (month,))
            return self.send_json({"ok": True, "month": month, "locked": locked})

        if path == "/api/bookings":
            tutor_id = user["user_id"] if PERSONAL_WORKSPACE else int(payload.get("tutor_id") or user["user_id"])
            if user["role"] != "Master" and tutor_id != user["user_id"]:
                return self.send_json({"error": "Tutors can only book their own lessons."}, 403)
            repeat = int(payload.get("repeat_weeks") or 1)
            if repeat not in {1, 4, 8, 12, 24}:
                return self.send_json({"error": "Choose one-off, 4, 8, 12, or 24 weeks."}, 400)
            start = datetime.fromisoformat(payload["start_at"])
            duration_minutes = int(payload.get("duration_minutes") or 60)
            if duration_minutes < 15 or duration_minutes > 24 * 60:
                return self.send_json({"error": "Lesson duration must be between 15 minutes and 24 hours."}, 400)
            item_starts = [start + timedelta(days=7 * week) for week in range(max(1, repeat))]
            series_id = secrets.token_urlsafe(12)
            with db() as conn:
                locked_start = next((item for item in item_starts if month_is_locked(conn, item.isoformat())), None)
                if locked_start:
                    return self.send_json({"error": locked_month_message(locked_start.isoformat())}, 423)
                student = conn.execute(
                    "SELECT student_id, assigned_tutor_id, hourly_rate, tutor_hourly_rate, active FROM students WHERE student_id = ?",
                    (int(payload["student_id"]),),
                ).fetchone()
                if not student or not student["active"]:
                    return self.send_json({"error": "Choose an active student for this booking."}, 400)
                tutor = conn.execute(
                    "SELECT user_id, hourly_rate FROM users WHERE user_id = ? AND role IN ('Master', 'Tutor') AND active = 1",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Choose an active tutor for this booking."}, 400)
                if PERSONAL_WORKSPACE:
                    client_hourly_rate = float(student["hourly_rate"] or 0)
                    tutor_hourly_rate = 0
                    assignment_subject = ""
                else:
                    assignment = conn.execute(
                        """
                        SELECT subject, client_hourly_rate, tutor_hourly_rate
                        FROM student_tutor_assignments
                        WHERE student_id = ? AND tutor_id = ? AND active = 1
                        """,
                        (student["student_id"], tutor_id),
                    ).fetchone()
                    if not assignment and tutor_id == user["user_id"] and tutor["user_id"] == user["user_id"] and user["role"] == "Master":
                        client_hourly_rate = float(student["hourly_rate"] or 0)
                        tutor_hourly_rate = float(student["tutor_hourly_rate"] or tutor["hourly_rate"] or 0)
                        assignment_subject = ""
                    elif not assignment:
                        return self.send_json({"error": "Assign this tutor to the student before adding their lesson."}, 400)
                    else:
                        client_hourly_rate = float(
                            assignment["client_hourly_rate"]
                            if assignment["client_hourly_rate"] is not None else student["hourly_rate"] or 0
                        )
                        tutor_hourly_rate = float(
                            assignment["tutor_hourly_rate"]
                            if assignment["tutor_hourly_rate"] is not None else tutor["hourly_rate"] or 0
                        )
                        assignment_subject = assignment["subject"] or ""
                for item_start in item_starts:
                    conflict = overlapping_booking(
                        conn, int(payload["student_id"]), tutor_id, item_start, duration_minutes
                    )
                    if conflict:
                        return self.send_json({"error": overlap_message(conflict)}, 409)
                for item_start in item_starts:
                    conn.execute(
                        """
                        INSERT INTO bookings
                          (series_id, student_id, tutor_id, start_at, duration_minutes, notes,
                           client_hourly_rate, tutor_hourly_rate, assignment_subject, created_by, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            series_id,
                            int(payload["student_id"]),
                            tutor_id,
                            item_start.replace(microsecond=0).isoformat(),
                            duration_minutes,
                            payload.get("notes", ""),
                            client_hourly_rate,
                            tutor_hourly_rate,
                            assignment_subject,
                            user["user_id"],
                            now_iso(),
                        ),
                    )
            return self.send_json({"ok": True})

        if path.startswith("/api/bookings/") and path.endswith("/complete"):
            booking_id = int(path.split("/")[3])
            wants_email = bool(payload.get("emailed_to_parent"))
            with db() as conn:
                booking = conn.execute(
                    """
                    SELECT b.*, u.role AS teacher_role, s.parent_email, s.student_name,
                           COALESCE(b.client_hourly_rate, sta.client_hourly_rate, s.hourly_rate, 0) AS effective_client_hourly_rate,
                           COALESCE(b.tutor_hourly_rate, sta.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate, 0) AS effective_tutor_hourly_rate
                    FROM bookings b
                    JOIN students s ON s.student_id = b.student_id
                    JOIN users u ON u.user_id = b.tutor_id
                    LEFT JOIN student_tutor_assignments sta
                      ON sta.student_id = b.student_id AND sta.tutor_id = b.tutor_id
                    WHERE b.booking_id = ?
                    """,
                    (booking_id,),
                ).fetchone()
                if not booking:
                    return self.send_json({"error": "Booking not found."}, 404)
                if user["role"] != "Master" and booking["tutor_id"] != user["user_id"]:
                    return self.send_json({"error": "You can only complete your own lessons."}, 403)
                if month_is_locked(conn, booking["start_at"]):
                    return self.send_json({"error": locked_month_message(booking["start_at"])}, 423)
                conn.execute("UPDATE bookings SET status = 'Completed' WHERE booking_id = ?", (booking_id,))
                conn.execute(
                    """
                    INSERT INTO lesson_records
                      (booking_id, student_id, tutor_id, completed_at, attendance_status, parent_summary,
                       emailed_to_parent, duration_minutes, client_hourly_rate, tutor_hourly_rate,
                       created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(booking_id) DO UPDATE SET
                      completed_at = excluded.completed_at,
                      attendance_status = excluded.attendance_status,
                      parent_summary = excluded.parent_summary,
                      emailed_to_parent = excluded.emailed_to_parent,
                      updated_at = excluded.updated_at
                    """,
                    (
                        booking_id,
                        booking["student_id"],
                        booking["tutor_id"],
                        booking["start_at"],
                        payload.get("attendance_status", "Completed"),
                        payload.get("parent_summary", ""),
                        0,
                        booking["duration_minutes"],
                        booking["effective_client_hourly_rate"],
                        0 if PERSONAL_WORKSPACE and booking["teacher_role"] == "Master" else booking["effective_tutor_hourly_rate"],
                        now_iso(),
                        now_iso(),
                    ),
                )
            email_sent = False
            email_error = ""
            message_id = ""
            if wants_email:
                try:
                    message_id = send_lesson_email(
                        booking["parent_email"],
                        booking["student_name"],
                        payload.get("parent_summary", ""),
                        user.get("email", ""),
                    )
                    email_sent = True
                    with db() as conn:
                        conn.execute(
                            "UPDATE lesson_records SET emailed_to_parent = 1, updated_at = ? WHERE booking_id = ?",
                            (now_iso(), booking_id),
                        )
                except (RuntimeError, ValueError) as error:
                    email_error = str(error)
            return self.send_json(
                {
                    "ok": True,
                    "parent_email": booking["parent_email"],
                    "student_name": booking["student_name"],
                    "email_sent": email_sent,
                    "email_error": email_error,
                    "postmark_message_id": message_id,
                }
            )

        if path.startswith("/api/bookings/") and path.endswith("/update"):
            booking_id = int(path.split("/")[3])
            with db() as conn:
                booking = conn.execute("SELECT * FROM bookings WHERE booking_id = ?", (booking_id,)).fetchone()
                if not booking:
                    return self.send_json({"error": "Booking not found."}, 404)
                if user["role"] != "Master" and booking["tutor_id"] != user["user_id"]:
                    return self.send_json({"error": "You can only edit your own lessons."}, 403)
                new_start = datetime.fromisoformat(payload["start_at"]).replace(microsecond=0).isoformat()
                if month_is_locked(conn, booking["start_at"]):
                    return self.send_json({"error": locked_month_message(booking["start_at"])}, 423)
                if month_is_locked(conn, new_start):
                    return self.send_json({"error": locked_month_message(new_start)}, 423)
                tutor_id = user["user_id"] if PERSONAL_WORKSPACE else int(payload.get("tutor_id") or booking["tutor_id"])
                if user["role"] != "Master" and tutor_id != user["user_id"]:
                    return self.send_json({"error": "Tutors can only keep lessons assigned to themselves."}, 403)
                tutor = conn.execute(
                    "SELECT user_id, hourly_rate FROM users WHERE user_id = ? AND role IN ('Master', 'Tutor') AND active = 1",
                    (tutor_id,),
                ).fetchone()
                if not tutor:
                    return self.send_json({"error": "Choose an active tutor for this booking."}, 400)
                student = conn.execute(
                    "SELECT student_id, hourly_rate, tutor_hourly_rate, active FROM students WHERE student_id = ?",
                    (int(payload["student_id"]),),
                ).fetchone()
                if not student or not student["active"]:
                    return self.send_json({"error": "Choose an active student for this booking."}, 400)
                if PERSONAL_WORKSPACE:
                    client_hourly_rate = float(student["hourly_rate"] or 0)
                    tutor_hourly_rate = 0
                    assignment_subject = ""
                else:
                    assignment = conn.execute(
                        """
                        SELECT subject, client_hourly_rate, tutor_hourly_rate
                        FROM student_tutor_assignments
                        WHERE student_id = ? AND tutor_id = ? AND active = 1
                        """,
                        (student["student_id"], tutor_id),
                    ).fetchone()
                    if not assignment and tutor_id == user["user_id"] and tutor["user_id"] == user["user_id"] and user["role"] == "Master":
                        client_hourly_rate = float(student["hourly_rate"] or 0)
                        tutor_hourly_rate = float(student["tutor_hourly_rate"] or tutor["hourly_rate"] or 0)
                        assignment_subject = ""
                    elif not assignment:
                        return self.send_json({"error": "Assign this tutor to the student before moving their lesson."}, 400)
                    else:
                        client_hourly_rate = float(
                            assignment["client_hourly_rate"]
                            if assignment["client_hourly_rate"] is not None else student["hourly_rate"] or 0
                        )
                        tutor_hourly_rate = float(
                            assignment["tutor_hourly_rate"]
                            if assignment["tutor_hourly_rate"] is not None else tutor["hourly_rate"] or 0
                        )
                        assignment_subject = assignment["subject"] or ""
                duration_minutes = int(payload.get("duration_minutes") or 60)
                if duration_minutes < 15 or duration_minutes > 24 * 60:
                    return self.send_json({"error": "Lesson duration must be between 15 minutes and 24 hours."}, 400)
                conflict = overlapping_booking(
                    conn, int(payload["student_id"]), tutor_id,
                    datetime.fromisoformat(new_start), duration_minutes, booking_id
                )
                if conflict:
                    return self.send_json({"error": overlap_message(conflict)}, 409)
                conn.execute(
                    """
                    UPDATE bookings
                    SET student_id = ?, tutor_id = ?, start_at = ?, duration_minutes = ?, notes = ?,
                        client_hourly_rate = ?, tutor_hourly_rate = ?, assignment_subject = ?
                    WHERE booking_id = ?
                    """,
                    (
                        int(payload["student_id"]),
                        tutor_id,
                        new_start,
                        duration_minutes,
                        payload.get("notes", ""),
                        client_hourly_rate,
                        tutor_hourly_rate,
                        assignment_subject,
                        booking_id,
                    ),
                )
                # A completed booking has a separate immutable-looking lesson row
                # used by timesheets and reports.  Keep its ownership and rate
                # snapshot aligned when the master corrects the booking's student,
                # tutor or duration; otherwise the calendar and tutor timesheet can
                # disagree about who taught the lesson.
                conn.execute(
                    """
                    UPDATE lesson_records
                    SET student_id = ?, tutor_id = ?, duration_minutes = ?,
                        client_hourly_rate = ?, tutor_hourly_rate = ?, updated_at = ?
                    WHERE booking_id = ?
                    """,
                    (
                        int(payload["student_id"]),
                        tutor_id,
                        duration_minutes,
                        client_hourly_rate,
                        tutor_hourly_rate,
                        now_iso(),
                        booking_id,
                    ),
                )
            return self.send_json({"ok": True})

        if path.startswith("/api/bookings/") and path.endswith("/cancel"):
            booking_id = int(path.split("/")[3])
            with db() as conn:
                booking = conn.execute("SELECT * FROM bookings WHERE booking_id = ?", (booking_id,)).fetchone()
                if not booking:
                    return self.send_json({"error": "Booking not found."}, 404)
                if user["role"] != "Master" and booking["tutor_id"] != user["user_id"]:
                    return self.send_json({"error": "You can only cancel your own lessons."}, 403)
                if month_is_locked(conn, booking["start_at"]):
                    return self.send_json({"error": locked_month_message(booking["start_at"])}, 423)
                conn.execute("UPDATE bookings SET status = 'Cancelled' WHERE booking_id = ?", (booking_id,))
            return self.send_json({"ok": True})

        if path.startswith("/api/bookings/") and path.endswith("/delete"):
            booking_id = int(path.split("/")[3])
            scope = payload.get("scope", "single")
            if scope not in {"single", "following"}:
                return self.send_json({"error": "Choose a valid deletion option."}, 400)
            if scope == "following" and user["role"] != "Master":
                return self.send_json({"error": "Only the master account can delete a series of lessons."}, 403)
            with db() as conn:
                booking = conn.execute(
                    """
                    SELECT b.*, CASE WHEN lr.lesson_record_id IS NULL THEN 0 ELSE 1 END AS has_lesson_record
                    FROM bookings b
                    LEFT JOIN lesson_records lr ON lr.booking_id = b.booking_id
                    WHERE b.booking_id = ?
                    """,
                    (booking_id,),
                ).fetchone()
                if not booking:
                    return self.send_json({"error": "Booking not found."}, 404)
                if user["role"] != "Master" and booking["tutor_id"] != user["user_id"]:
                    return self.send_json({"error": "You can only delete your own lessons."}, 403)
                booking = dict(booking)
                targets = [booking]
                if scope == "following":
                    if booking.get("series_id"):
                        targets = rows(conn.execute(
                            """
                            SELECT b.*, CASE WHEN lr.lesson_record_id IS NULL THEN 0 ELSE 1 END AS has_lesson_record
                            FROM bookings b
                            LEFT JOIN lesson_records lr ON lr.booking_id = b.booking_id
                            WHERE b.series_id = ? AND b.start_at >= ?
                            ORDER BY b.start_at
                            """,
                            (booking["series_id"], booking["start_at"]),
                        ))
                    else:
                        # Series created before series IDs were introduced share a creation timestamp.
                        candidates = rows(conn.execute(
                            """
                            SELECT b.*, CASE WHEN lr.lesson_record_id IS NULL THEN 0 ELSE 1 END AS has_lesson_record
                            FROM bookings b
                            LEFT JOIN lesson_records lr ON lr.booking_id = b.booking_id
                            WHERE b.student_id = ? AND b.tutor_id = ? AND b.created_at = ? AND b.start_at >= ?
                            ORDER BY b.start_at
                            """,
                            (booking["student_id"], booking["tutor_id"], booking["created_at"], booking["start_at"]),
                        ))
                        anchor = datetime.fromisoformat(booking["start_at"])
                        targets = [
                            item for item in candidates
                            if datetime.fromisoformat(item["start_at"]).weekday() == anchor.weekday()
                            and datetime.fromisoformat(item["start_at"]).time() == anchor.time()
                        ]
                locked_target = next((item for item in targets if month_is_locked(conn, item["start_at"])), None)
                if locked_target:
                    return self.send_json({"error": locked_month_message(locked_target["start_at"])}, 423)
                if user["role"] != "Master" and any(
                    item["status"] == "Completed" or item["has_lesson_record"] for item in targets
                ):
                    return self.send_json(
                        {"error": "A completed lesson cannot be deleted by a tutor because it has a lesson record. Ask the master account to correct it."},
                        409,
                    )
                if payload.get("preview"):
                    return self.send_json({"ok": True, "count": len(targets)})
                placeholders = ", ".join("?" for _item in targets)
                target_ids = tuple(item["booking_id"] for item in targets)
                deleted_lesson_records = conn.execute(
                    f"SELECT COUNT(*) AS count FROM lesson_records WHERE booking_id IN ({placeholders})",
                    target_ids,
                ).fetchone()["count"]
                conn.execute(
                    f"DELETE FROM lesson_records WHERE booking_id IN ({placeholders})",
                    target_ids,
                )
                conn.execute(
                    f"DELETE FROM bookings WHERE booking_id IN ({placeholders})",
                    target_ids,
                )
            return self.send_json({
                "ok": True,
                "deleted_bookings": len(targets),
                "deleted_lesson_records": deleted_lesson_records,
            })

        if path == "/api/timesheet/submit":
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Timesheet submission is not used in the personal workspace."}, 404)
            month = normalize_month(payload.get("month", datetime.now().strftime("%Y-%m")))
            start, end = query_period({"month": [month]})
            with db() as conn:
                if month_is_locked(conn, month):
                    return self.send_json({"error": locked_month_message(month)}, 423)
                conn.execute(
                    "UPDATE lesson_records SET timesheet_submitted = 1, timesheet_status = 'Submitted' WHERE tutor_id = ? AND completed_at >= ? AND completed_at < ?",
                    (user["user_id"], start, end),
                )
            return self.send_json({"ok": True})

        if path == "/api/timesheet/status":
            if PERSONAL_WORKSPACE:
                return self.send_json({"error": "Timesheet approval is not used in the personal workspace."}, 404)
            if not self.require_master():
                return
            month = normalize_month(payload.get("month", datetime.now().strftime("%Y-%m")))
            start, end = query_period({"month": [month]})
            status = payload.get("status", "Submitted")
            if status not in {"Submitted", "Approved", "Queried"}:
                return self.send_json({"error": "Choose Submitted, Approved, or Queried."}, 400)
            tutor_id = int(payload["tutor_id"])
            with db() as conn:
                if month_is_locked(conn, month):
                    return self.send_json({"error": locked_month_message(month)}, 423)
                tutor_row = conn.execute(
                    "SELECT user_id, name, email, hourly_rate FROM users WHERE user_id = ? AND role = 'Tutor'",
                    (tutor_id,),
                ).fetchone()
                tutor = dict(tutor_row) if tutor_row else None
                lessons = rows(conn.execute(
                    """
                    SELECT lr.lesson_record_id, lr.completed_at, lr.attendance_status,
                           lr.timesheet_submitted, lr.timesheet_status,
                           b.start_at, COALESCE(lr.duration_minutes, b.duration_minutes) AS duration_minutes,
                           s.student_name,
                           COALESCE(lr.tutor_hourly_rate, s.tutor_hourly_rate, u.hourly_rate) AS tutor_rate,
                           u.name AS tutor_name
                    FROM lesson_records lr
                    LEFT JOIN bookings b ON b.booking_id = lr.booking_id
                    JOIN students s ON s.student_id = lr.student_id
                    JOIN users u ON u.user_id = lr.tutor_id
                    WHERE lr.tutor_id = ? AND lr.completed_at >= ? AND lr.completed_at < ?
                    ORDER BY COALESCE(b.start_at, lr.completed_at), LOWER(s.student_name), lr.lesson_record_id
                    """,
                    (tutor_id, start, end),
                ))
            if not tutor:
                return self.send_json({"error": "Tutor not found."}, 404)
            if not lessons:
                return self.send_json({"error": "There are no completed lessons to approve for this tutor and month."}, 400)
            message_id = ""
            if status == "Approved":
                pdf = build_timesheet_pdf(lessons, tutor, month)
                try:
                    message_id = send_timesheet_email(tutor.get("email", ""), tutor["name"], month, pdf)
                except (RuntimeError, ValueError) as error:
                    return self.send_json({"error": f"The timesheet was not approved because the email could not be sent: {error}"}, 502)
            with db() as conn:
                conn.execute(
                    "UPDATE lesson_records SET timesheet_status = ?, timesheet_submitted = 1 WHERE tutor_id = ? AND completed_at >= ? AND completed_at < ?",
                    (status, tutor_id, start, end),
                )
            return self.send_json({
                "ok": True,
                "email_sent": status == "Approved",
                "postmark_message_id": message_id,
                "tutor_email": tutor.get("email", "") if status == "Approved" else "",
                "cc_email": TIMESHEET_APPROVAL_CC if status == "Approved" else "",
            })

        return self.send_json({"error": "Not found"}, 404)

    def export_lessons_csv(self, lessons, rate_key="student_rate"):
        return self.send_csv(
            "lesson-report.csv",
            self.csv_for_lessons(lessons, include_notes=True, rate_key=rate_key),
        )

    def export_invoicing_csv(self, lessons, month):
        safe_month = "".join(character for character in str(month) if character.isdigit() or character == "-")
        return self.send_csv(
            f"{BUSINESS_FILE_PREFIX}-month-end-{safe_month or 'report'}.csv",
            self.csv_for_invoicing(lessons),
        )

    def export_personal_lessons_csv(self, lessons, month):
        from io import StringIO

        output = StringIO()
        writer = csv.DictWriter(output, fieldnames=["Date", "Student", "Duration (minutes)",
                                                    "Hourly Rate", "Income", "Status", "Lesson Notes"])
        writer.writeheader()
        total = 0.0
        for lesson in lessons:
            minutes = int(lesson.get("duration_minutes") or 0)
            rate = float(lesson.get("student_rate") or 0)
            income = round(minutes * rate / 60, 2)
            total += income
            writer.writerow({
                "Date": lesson.get("start_at") or lesson.get("completed_at"),
                "Student": lesson.get("student_name", ""),
                "Duration (minutes)": minutes,
                "Hourly Rate": rate,
                "Income": income,
                "Status": lesson.get("attendance_status", ""),
                "Lesson Notes": lesson.get("parent_summary", ""),
            })
        writer.writerow({"Date": "MONTH TOTAL", "Income": round(total, 2)})
        safe_month = "".join(character for character in str(month) if character.isdigit() or character == "-")
        return self.send_csv(f"{BUSINESS_FILE_PREFIX}-teaching-income-{safe_month or 'report'}.csv", output.getvalue())

    def export_timesheet_csv(self, lessons, tutor, month):
        safe_month = re.sub(r"[^0-9-]+", "", str(month)) or datetime.now().strftime("%Y-%m")
        safe_tutor = re.sub(r"[^a-z0-9]+", "-", tutor["name"].lower()).strip("-") or "tutor"
        return self.send_csv(
            f"{BUSINESS_FILE_PREFIX}-timesheet-{safe_month}-{safe_tutor}.csv",
            self.csv_for_timesheet(lessons),
        )

    def csv_for_timesheet(self, lessons):
        from io import StringIO

        output = StringIO()
        fields = ["Date", "Student", "Lesson length", "Time", "Amount (£)"]
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for lesson in lessons:
            lesson_at = lesson.get("start_at") or lesson.get("completed_at") or ""
            try:
                lesson_datetime = datetime.fromisoformat(str(lesson_at).replace("Z", "+00:00"))
                lesson_date = lesson_datetime.strftime("%d/%m/%Y")
                lesson_time = lesson_datetime.strftime("%H:%M")
            except (TypeError, ValueError):
                lesson_date = str(lesson_at)
                lesson_time = ""
            minutes = int(lesson.get("duration_minutes") or 0)
            rate = float(lesson.get("tutor_rate") or 0)
            writer.writerow({
                "Date": lesson_date,
                "Student": lesson.get("student_name", ""),
                "Lesson length": f"{minutes} minutes",
                "Time": lesson_time,
                "Amount (£)": f"{minutes * rate / 60:.2f}",
            })
        return output.getvalue()

    def csv_for_lessons(self, lessons, include_notes: bool, rate_key: str):
        from io import StringIO

        output = StringIO()
        fields = ["Date", "Student", "Tutor", "Duration", "Rate", "Fee", "Status", "Timesheet Status"]
        if include_notes:
            fields.append("Parent Notes")
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for lesson in lessons:
            minutes = int(lesson.get("duration_minutes") or 0)
            rate = float(lesson.get(rate_key) or 0)
            row = {
                "Date": lesson.get("start_at") or lesson.get("completed_at"),
                "Student": lesson.get("student_name", ""),
                "Tutor": lesson.get("tutor_name", ""),
                "Duration": minutes,
                "Rate": rate,
                "Fee": round((minutes / 60) * rate, 2),
                "Status": lesson.get("attendance_status", ""),
                "Timesheet Status": lesson.get("timesheet_status") or ("Submitted" if lesson.get("timesheet_submitted") else "Draft"),
            }
            if include_notes:
                row["Parent Notes"] = lesson.get("parent_summary", "")
            writer.writerow(row)
        return output.getvalue()

    def csv_for_invoicing(self, lessons):
        from io import StringIO

        output = StringIO()
        fields = [
            "Date",
            "Student",
            "Tutor",
            "Duration (minutes)",
            "Client Hourly Rate",
            "Amount Charged",
            "Tutor Hourly Rate",
            "Tutor Pay",
            "Agency Gross Margin",
            "Status",
            "Timesheet Status",
            "Parent Notes",
        ]
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        total_charged = 0.0
        total_tutor_pay = 0.0
        for lesson in lessons:
            minutes = int(lesson.get("duration_minutes") or 0)
            client_rate = float(lesson.get("student_rate") or 0)
            tutor_rate = float(lesson.get("tutor_rate") or 0)
            amount_charged = round((minutes / 60) * client_rate, 2)
            tutor_pay = round((minutes / 60) * tutor_rate, 2)
            total_charged += amount_charged
            total_tutor_pay += tutor_pay
            writer.writerow({
                "Date": lesson.get("start_at") or lesson.get("completed_at"),
                "Student": lesson.get("student_name", ""),
                "Tutor": lesson.get("tutor_name", ""),
                "Duration (minutes)": minutes,
                "Client Hourly Rate": round(client_rate, 2),
                "Amount Charged": amount_charged,
                "Tutor Hourly Rate": round(tutor_rate, 2),
                "Tutor Pay": tutor_pay,
                "Agency Gross Margin": round(amount_charged - tutor_pay, 2),
                "Status": lesson.get("attendance_status", ""),
                "Timesheet Status": lesson.get("timesheet_status") or ("Submitted" if lesson.get("timesheet_submitted") else "Draft"),
                "Parent Notes": lesson.get("parent_summary", ""),
            })
        writer.writerow({
            "Date": "MONTH TOTAL",
            "Amount Charged": round(total_charged, 2),
            "Tutor Pay": round(total_tutor_pay, 2),
            "Agency Gross Margin": round(total_charged - total_tutor_pay, 2),
        })
        return output.getvalue()


def main():
    attempts = 10 if DATABASE_URL else 1
    for attempt in range(1, attempts + 1):
        try:
            init_db()
            break
        except Exception:
            if attempt == attempts:
                raise
            print(f"Database unavailable; retrying startup ({attempt}/{attempts})...", flush=True)
            time.sleep(2)
    PUBLIC.mkdir(exist_ok=True)
    print(f"{APP_NAME} running at http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
