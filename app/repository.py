"""SQLite и атомарные операции записи. Одно короткое соединение на операцию."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from app import models
from app.errors import (
    ConflictError,
    DepartmentIssue,
    NotFoundError,
    ScheduleConflictError,
    ScheduleValidationError,
)
from app.models import (
    LOCAL_TIMEZONE,
    SCHEDULE_START_IN_PAST,
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
    AssignedSlot,
    Assignment,
    AssignmentCreate,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetail,
    Doctor,
    DoctorSlots,
    Hours,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomCreate,
    RoomDoctor,
    RoomView,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    local_today,
)

SLOT_SELECT = """
    SELECT s.id, s.doctor_id, d.full_name AS doctor_name, d.specialty,
           d.clinic_id, c.name AS clinic_name, s.starts_at, s.ends_at,
           a.id AS appointment_id
    FROM slots s
    JOIN doctors d ON d.id = s.doctor_id
    JOIN clinics c ON c.id = d.clinic_id
    LEFT JOIN appointments a ON a.slot_id = s.id AND a.status != 'cancelled'
"""

APPOINTMENT_SELECT = """
    SELECT a.*, p.full_name AS patient_name, d.full_name AS doctor_name,
           d.specialty, d.clinic_id, c.name AS clinic_name, s.starts_at, s.ends_at
    FROM appointments a
    JOIN patients p ON p.id = a.patient_id
    JOIN slots s ON s.id = a.slot_id
    JOIN doctors d ON d.id = s.doctor_id
    JOIN clinics c ON c.id = d.clinic_id
"""

SCHEMA = """
    CREATE TABLE IF NOT EXISTS clinics (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) BETWEEN 1 AND 120),
        address TEXT NOT NULL CHECK (length(trim(address)) BETWEEN 1 AND 240)
    );
    CREATE TABLE IF NOT EXISTS doctors (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        full_name TEXT NOT NULL CHECK (length(trim(full_name)) BETWEEN 1 AND 120),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120)
    );
    CREATE TABLE IF NOT EXISTS patients (
        id INTEGER PRIMARY KEY,
        full_name TEXT NOT NULL CHECK (length(trim(full_name)) BETWEEN 1 AND 120),
        birth_date TEXT NOT NULL,
        phone TEXT NOT NULL DEFAULT '' CHECK (length(phone) <= 30),
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS slots (
        id INTEGER PRIMARY KEY,
        doctor_id INTEGER NOT NULL REFERENCES doctors(id),
        starts_at TEXT NOT NULL,
        ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
        UNIQUE (doctor_id, starts_at)
    );
    CREATE TABLE IF NOT EXISTS appointments (
        id INTEGER PRIMARY KEY,
        slot_id INTEGER NOT NULL REFERENCES slots(id),
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        status TEXT NOT NULL DEFAULT 'scheduled'
            CHECK (status IN ('scheduled', 'completed', 'cancelled')),
        note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 4000),
        created_at TEXT NOT NULL,
        completed_at TEXT,
        CHECK (
            (status = 'completed' AND length(trim(note)) >= 1 AND completed_at IS NOT NULL)
            OR (status != 'completed' AND note = '' AND completed_at IS NULL)
        )
    );
    CREATE UNIQUE INDEX IF NOT EXISTS one_active_appointment_per_slot
        ON appointments (slot_id) WHERE status != 'cancelled';
    CREATE INDEX IF NOT EXISTS appointments_by_patient ON appointments (patient_id);
    CREATE INDEX IF NOT EXISTS doctors_by_clinic ON doctors (clinic_id);
    CREATE TABLE IF NOT EXISTS lab_results (
        id INTEGER PRIMARY KEY,
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        study_name TEXT NOT NULL CHECK (length(trim(study_name)) BETWEEN 1 AND 120),
        result TEXT NOT NULL CHECK (length(trim(result)) BETWEEN 1 AND 4000),
        received_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS lab_results_by_patient ON lab_results (patient_id);
"""

SCHEDULE_INTERVALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS schedule_intervals (
        doctor_id INTEGER NOT NULL REFERENCES doctors(id),
        starts_at TEXT NOT NULL,
        ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
        PRIMARY KEY (doctor_id, starts_at)
    );
"""


DEPARTMENT_MIGRATION = (
    """ALTER TABLE clinics ADD COLUMN opens_at TEXT NOT NULL DEFAULT '08:00'
    CHECK (opens_at GLOB '[0-2][0-9]:[03]0' AND opens_at < '24:00')""",
    """ALTER TABLE clinics ADD COLUMN closes_at TEXT NOT NULL DEFAULT '20:00'
    CHECK (closes_at GLOB '[0-2][0-9]:[03]0' AND closes_at < '24:00'
           AND opens_at < closes_at)""",
    """CREATE TABLE IF NOT EXISTS departments (
    id INTEGER PRIMARY KEY,
    clinic_id INTEGER NOT NULL REFERENCES clinics(id),
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
    UNIQUE (clinic_id, name)
)""",
    """CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY,
    department_id INTEGER NOT NULL REFERENCES departments(id),
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
    UNIQUE (department_id, name)
)""",
    """CREATE TABLE IF NOT EXISTS room_specialties (
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
    PRIMARY KEY (room_id, specialty)
)""",
    """CREATE TABLE IF NOT EXISTS room_assignments (
    slot_id INTEGER PRIMARY KEY REFERENCES slots(id),
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    created_at TEXT NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS room_assignments_by_room
    ON room_assignments (room_id)""",
)


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


class ClinicRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] == 0:
                # executescript завершает прежнюю транзакцию, поэтому BEGIN входит в скрипт.
                connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            else:
                connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 4:
                raise RuntimeError("Эта база создана более новой версией приложения.")
            if version < 2:
                connection.execute(SCHEDULE_INTERVALS_SCHEMA)
                connection.execute("PRAGMA user_version = 2")
            if version < 3:
                for statement in DEPARTMENT_MIGRATION:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version = 3")
            if version < 4:
                # В версии 3 границы пакетов не сохранялись. Каждый старый слот
                # получает собственный адрес, без группировки по времени записи.
                connection.execute("""ALTER TABLE room_assignments ADD COLUMN
                    assignment_id INTEGER REFERENCES room_assignments(slot_id)""")
                connection.execute("UPDATE room_assignments SET assignment_id=slot_id")
                connection.execute("CREATE INDEX by_assignment ON room_assignments(assignment_id)")
                connection.execute("PRAGMA user_version = 4")

    def list_clinics(self) -> list[Clinic]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM clinics ORDER BY id").fetchall()
        return [Clinic.model_validate(dict(row)) for row in rows]

    def get_clinic(self, clinic_id: int) -> Clinic:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
        if row is None:
            raise NotFoundError("Поликлиника не найдена.")
        return Clinic.model_validate(dict(row))

    def list_doctors(self, clinic_id: int) -> list[Doctor]:
        self.get_clinic(clinic_id)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM doctors WHERE clinic_id = ? ORDER BY full_name, id", (clinic_id,)
            ).fetchall()
        return [Doctor.model_validate(dict(row)) for row in rows]

    def list_slots(self, clinic_id: int, day: date) -> list[Slot]:
        self.get_clinic(clinic_id)
        start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
        end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
        # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
        start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
        with self._connect() as connection:
            rows = connection.execute(
                SLOT_SELECT
                + " WHERE d.clinic_id = ? AND s.starts_at >= ? AND s.starts_at < ?"
                + " ORDER BY s.starts_at, d.full_name, s.id",
                (clinic_id, timestamp(start_utc), timestamp(end)),
            ).fetchall()
        return [Slot.model_validate(dict(row)) for row in rows]

    def get_slot(self, slot_id: int) -> Slot:
        with self._connect() as connection:
            row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (slot_id,)).fetchone()
        if row is None:
            raise NotFoundError("Время приёма не найдено.")
        return Slot.model_validate(dict(row))

    def create_schedule_interval(self, data: ScheduleIntervalCreate) -> None:
        self.create_schedule(data)

    def create_schedule(self, data: ScheduleIntervalCreate) -> int:
        start_local, end_local = data.starts_at, data.ends_at
        slots = [
            (data.doctor_id, timestamp(start), timestamp(end)) for start, end in data.slot_bounds()
        ]
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if (
                    connection.execute(
                        "SELECT 1 FROM clinics WHERE id = ?", (data.clinic_id,)
                    ).fetchone()
                    is None
                ):
                    raise NotFoundError("Поликлиника не найдена.")
                doctor_row = connection.execute(
                    "SELECT clinic_id FROM doctors WHERE id = ?", (data.doctor_id,)
                ).fetchone()
                if doctor_row is None:
                    raise NotFoundError("Врач не найден.")
                if doctor_row["clinic_id"] != data.clinic_id:
                    raise ScheduleValidationError(
                        "doctor_id", "Выберите врача из выбранной поликлиники."
                    )
                if start_local <= models.now_utc():
                    raise ConflictError(SCHEDULE_START_IN_PAST)
                conflict_rows = connection.execute(
                    """
                    SELECT starts_at, ends_at FROM slots
                    WHERE doctor_id = ? AND starts_at < ? AND ends_at > ?
                    ORDER BY starts_at, id
                    """,
                    (data.doctor_id, timestamp(end_local), timestamp(start_local)),
                ).fetchall()
                if conflict_rows:
                    intervals = [
                        (
                            datetime.fromisoformat(row["starts_at"]),
                            datetime.fromisoformat(row["ends_at"]),
                        )
                        for row in conflict_rows
                    ]
                    raise ScheduleConflictError(intervals)
                # Проверяем весь рабочий интервал, включая перерывы без слотов.
                if connection.execute(
                    """SELECT 1 FROM schedule_intervals
                    WHERE doctor_id=? AND starts_at<? AND ends_at>? LIMIT 1""",
                    (data.doctor_id, timestamp(end_local), timestamp(start_local)),
                ).fetchone():
                    raise ConflictError(
                        "Рабочий интервал пересекается с расписанием врача. Выберите другое время с учётом перерыва."
                    )
                connection.execute(
                    "INSERT INTO schedule_intervals(doctor_id,starts_at,ends_at) VALUES (?,?,?)",
                    (data.doctor_id, timestamp(start_local), timestamp(end_local)),
                )
                connection.executemany(
                    "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
                    slots,
                )
        except sqlite3.IntegrityError as error:
            raise ConflictError(
                "Не удалось добавить расписание из-за одновременного изменения. "
                "Обновите страницу и повторите."
            ) from error
        except sqlite3.OperationalError as error:
            if "locked" in str(error).lower():
                raise ConflictError(
                    "Не удалось добавить расписание из-за одновременного изменения. "
                    "Обновите страницу и повторите."
                ) from error
            raise
        return len(slots)

    def list_patients(self) -> list[Patient]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM patients ORDER BY full_name, id").fetchall()
        return [Patient.model_validate(dict(row)) for row in rows]

    def get_patient(self, patient_id: int) -> Patient:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM patients WHERE id = ?", (patient_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Пациент не найден.")
        return Patient.model_validate(dict(row))

    def create_patient(self, data: PatientCreate) -> Patient:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO patients (full_name, birth_date, phone, created_at) VALUES (?, ?, ?, ?)",
                (
                    data.full_name,
                    data.birth_date.isoformat(),
                    data.phone,
                    timestamp(datetime.now(UTC)),
                ),
            )
            patient_id = cursor.lastrowid
            assert patient_id is not None
        return self.get_patient(patient_id)

    def list_appointments(self, *, patient_id: int | None = None) -> list[Appointment]:
        query = APPOINTMENT_SELECT
        parameters: tuple[int, ...] = ()
        if patient_id is not None:
            query += " WHERE a.patient_id = ?"
            parameters = (patient_id,)
        query += " ORDER BY s.starts_at DESC, a.id DESC"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [Appointment.model_validate(dict(row)) for row in rows]

    def get_appointment(self, appointment_id: int) -> Appointment:
        with self._connect() as connection:
            row = connection.execute(
                APPOINTMENT_SELECT + " WHERE a.id = ?", (appointment_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Запись на приём не найдена.")
        return Appointment.model_validate(dict(row))

    def book(self, data: AppointmentCreate) -> Appointment:
        with self._connect() as connection:
            # Все проверки и вставка под одной блокировкой: два запроса не займут одно время.
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute(
                    "SELECT 1 FROM patients WHERE id = ?", (data.patient_id,)
                ).fetchone()
                is None
            ):
                raise NotFoundError("Пациент не найден.")
            row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (data.slot_id,)).fetchone()
            if row is None:
                raise NotFoundError("Время приёма не найдено.")
            slot = Slot.model_validate(dict(row))
            if slot.starts_at <= datetime.now(UTC):
                raise ConflictError("Нельзя записаться на приём в прошлом или после его начала.")
            if slot.appointment_id is not None:
                raise ConflictError("Это время уже занято. Выберите другой приём.")
            overlap = connection.execute(
                """
                SELECT 1 FROM appointments a JOIN slots s ON s.id = a.slot_id
                WHERE a.patient_id = ? AND a.status != 'cancelled'
                    AND s.starts_at < ? AND s.ends_at > ? LIMIT 1
                """,
                (data.patient_id, timestamp(slot.ends_at), timestamp(slot.starts_at)),
            ).fetchone()
            if overlap:
                raise ConflictError("У пациента уже есть запись на пересекающееся время.")
            cursor = connection.execute(
                "INSERT INTO appointments (slot_id, patient_id, created_at) VALUES (?, ?, ?)",
                (data.slot_id, data.patient_id, timestamp(datetime.now(UTC))),
            )
            appointment_id = cursor.lastrowid
            assert appointment_id is not None
        return self.get_appointment(appointment_id)

    def cancel(self, appointment_id: int) -> Appointment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM appointments WHERE id = ?", (appointment_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Запись на приём не найдена.")
            if row["status"] == AppointmentStatus.COMPLETED:
                raise ConflictError("Завершённый приём нельзя отменить.")
            connection.execute(
                "UPDATE appointments SET status = 'cancelled' WHERE id = ?", (appointment_id,)
            )
        return self.get_appointment(appointment_id)

    def complete(self, appointment_id: int, data: VisitComplete) -> Appointment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                APPOINTMENT_SELECT + " WHERE a.id = ?", (appointment_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Запись на приём не найдена.")
            appointment = Appointment.model_validate(dict(row))
            if appointment.status != AppointmentStatus.SCHEDULED:
                raise ConflictError("Завершить можно только запланированный приём.")
            if appointment.starts_at > datetime.now(UTC):
                raise ConflictError("Завершить приём можно только после его начала.")
            connection.execute(
                "UPDATE appointments SET status = 'completed', note = ?, completed_at = ?"
                " WHERE id = ?",
                (data.note, timestamp(datetime.now(UTC)), appointment_id),
            )
        return self.get_appointment(appointment_id)

    def list_lab_results(self, patient_id: int) -> list[LabResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM lab_results WHERE patient_id = ? ORDER BY received_at DESC, id DESC",
                (patient_id,),
            ).fetchall()
        return [LabResult.model_validate(dict(row)) for row in rows]

    def seed_demo(self) -> bool:
        from app.demo import populate_demo, populate_departments

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Не дополняем даже частично заполненную базу: пользовательские данные важнее примеров.
            for table in (
                "clinics",
                "doctors",
                "patients",
                "slots",
                "schedule_intervals",
                "appointments",
                "lab_results",
                "departments",
                "rooms",
                "room_specialties",
                "room_assignments",
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            today = local_today()
            populate_demo(connection, today=today)
            populate_departments(connection, today=today)
        return True

    @staticmethod
    def _clinic_hours(db: sqlite3.Connection, clinic_id: int) -> Hours:
        row = db.execute(
            "SELECT opens_at, closes_at FROM clinics WHERE id=?", (clinic_id,)
        ).fetchone()
        if row is None:
            raise DepartmentIssue("clinic_not_found", "Поликлиника не найдена.")
        return Hours(**row)

    def clinic_hours(self, clinic_id: int, update: Hours | None = None) -> Hours:
        with self._connect() as db:
            if update is None:
                return self._clinic_hours(db, clinic_id)
            db.execute("BEGIN IMMEDIATE")
            self._clinic_hours(db, clinic_id)
            rows = db.execute(
                """SELECT s.id,s.starts_at,s.ends_at FROM room_assignments a
                JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
                WHERE d.clinic_id=? ORDER BY s.starts_at,s.id""",
                (clinic_id,),
            )
            for slot_id, start, end in rows:
                left = datetime.fromisoformat(start).astimezone(LOCAL_TIMEZONE)
                right = datetime.fromisoformat(end).astimezone(LOCAL_TIMEZONE)
                if not update.contains(left, right):
                    raise DepartmentIssue(
                        "hours_conflict",
                        f"Слот {slot_id} ({left:%Y-%m-%d %H:%M}–{right:%H:%M}) выходит за новые "
                        f"рабочие часы {update.opens_at}–{update.closes_at} (МСК).",
                    )
            db.execute(
                "UPDATE clinics SET opens_at=?,closes_at=? WHERE id=?",
                (update.opens_at, update.closes_at, clinic_id),
            )
            return update

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as db:
            self._clinic_hours(db, clinic_id)
            return [
                Department(**r)
                for r in db.execute(
                    "SELECT * FROM departments WHERE clinic_id=? ORDER BY id", (clinic_id,)
                )
            ]

    def create_department(self, data: DepartmentCreate) -> Department:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clinic_hours(db, data.clinic_id)
            cur = db.execute(
                """INSERT INTO departments(clinic_id,name) VALUES (?,?)
                ON CONFLICT(clinic_id,name) DO NOTHING""",
                (data.clinic_id, data.name),
            )
            if not cur.rowcount:
                raise DepartmentIssue(
                    "department_exists", "Отделение с таким названием уже есть в поликлинике."
                )
            return Department(id=cur.lastrowid, **data.model_dump())

    @staticmethod
    def _department(db: sqlite3.Connection, department_id: int) -> sqlite3.Row:
        row = db.execute(
            """SELECT d.*,c.name AS clinic_name FROM departments d
            JOIN clinics c ON c.id=d.clinic_id WHERE d.id=?""",
            (department_id,),
        ).fetchone()
        if row is None:
            raise DepartmentIssue("department_not_found", "Отделение не найдено.")
        return row

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._department(db, department_id)
            cur = db.execute(
                """INSERT INTO rooms(department_id,name) VALUES (?,?)
                ON CONFLICT(department_id,name) DO NOTHING""",
                (department_id, data.name),
            )
            if not cur.rowcount:
                raise DepartmentIssue(
                    "room_exists", "Кабинет с таким названием уже есть в отделении."
                )
            db.executemany(
                "INSERT INTO room_specialties(room_id,specialty) VALUES (?,?)",
                [(cur.lastrowid, v) for v in data.specialties],
            )
            return Room(id=cur.lastrowid, department_id=department_id, **data.model_dump())

    @staticmethod
    def _room(db: sqlite3.Connection, room_id: int) -> sqlite3.Row:
        room = db.execute(
            """SELECT r.*,d.clinic_id FROM rooms r JOIN departments d
            ON d.id=r.department_id WHERE r.id=?""",
            (room_id,),
        ).fetchone()
        if room is None:
            raise DepartmentIssue("room_not_found", "Кабинет не найден.")
        return room

    @staticmethod
    def _room_view(db: sqlite3.Connection, room: sqlite3.Row) -> RoomView:
        specialties = [
            r[0]
            for r in db.execute(
                "SELECT specialty FROM room_specialties WHERE room_id=? ORDER BY rowid",
                (room["id"],),
            )
        ]
        doctors: dict[int, DoctorSlots] = {}
        for row in db.execute(
            """SELECT d.id,d.full_name,d.specialty,s.id AS slot_id,s.starts_at,s.ends_at
            FROM room_assignments a JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
            WHERE a.room_id=? ORDER BY d.id,s.starts_at""",
            (room["id"],),
        ):
            if row["id"] not in doctors:
                doctors[row["id"]] = DoctorSlots(**row)
            doctors[row["id"]].slots.append(AssignedSlot(**row))
        return RoomView(
            id=room["id"],
            name=room["name"],
            specialties=specialties,
            doctors=list(doctors.values()),
        )

    def get_room(self, room_id: int) -> Room:
        with self._connect() as db:
            db.execute("BEGIN")
            room = self._room(db, room_id)
            return Room(
                department_id=room["department_id"], **self._room_view(db, room).model_dump()
            )

    def get_department(self, department_id: int) -> DepartmentDetail:
        with self._connect() as db:
            db.execute("BEGIN")
            dep = self._department(db, department_id)
            rooms = db.execute(
                "SELECT * FROM rooms WHERE department_id=? ORDER BY id", (department_id,)
            )
            return DepartmentDetail(
                **dep,
                clinic_working_hours=self._clinic_hours(db, dep["clinic_id"]),
                rooms=[self._room_view(db, r) for r in rooms],
            )

    def get_assignment(self, assignment_id: int) -> Assignment:
        with self._connect() as db:
            rows = db.execute(
                """SELECT a.room_id,r.department_id,d.id,d.full_name,d.specialty,
                a.slot_id,s.starts_at,s.ends_at
                FROM room_assignments a JOIN rooms r ON r.id=a.room_id
                JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
                WHERE a.assignment_id=? ORDER BY s.starts_at,s.id""",
                (assignment_id,),
            ).fetchall()
            if not rows:
                raise DepartmentIssue("assignment_not_found", "Назначение не найдено.")
            first = rows[0]
            slots = [AssignedSlot(**row) for row in rows]
            return Assignment(
                assignment_id=assignment_id,
                room_id=first["room_id"],
                department_id=first["department_id"],
                doctor=RoomDoctor(**first),
                date=slots[0].starts_at.astimezone(LOCAL_TIMEZONE).date(),
                slots=slots,
            )

    def assign_slots(self, room_id: int, data: AssignmentCreate) -> Assignment:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            room = self._room(db, room_id)
            doctor = db.execute("SELECT * FROM doctors WHERE id=?", (data.doctor_id,)).fetchone()
            if doctor is None:
                raise DepartmentIssue("doctor_not_found", "Врач не найден.")
            rows = db.execute(
                """SELECT id AS slot_id,doctor_id,starts_at,ends_at FROM slots
                WHERE id IN (SELECT value FROM json_each(?)) ORDER BY starts_at,id""",
                (json.dumps(data.slot_ids),),
            ).fetchall()
            if len(rows) != len(data.slot_ids):
                raise DepartmentIssue("slot_not_found", "Слот не найден.")
            if doctor["clinic_id"] != room["clinic_id"]:
                raise DepartmentIssue(
                    "doctor_clinic_mismatch", "Врач из другой поликлиники.", "doctor_id"
                )
            if any(r["doctor_id"] != data.doctor_id for r in rows):
                raise DepartmentIssue(
                    "slot_doctor_mismatch", "Слот принадлежит другому врачу.", "slot_ids"
                )
            slots = [AssignedSlot(**r) for r in rows]
            if any(s.starts_at.astimezone(LOCAL_TIMEZONE).date() != data.day for s in slots):
                raise DepartmentIssue(
                    "slot_date_mismatch",
                    "Дата слота по МСК не совпадает с выбранной датой.",
                    "date",
                )
            hours = self._clinic_hours(db, room["clinic_id"])
            self._check_assignments(db, room_id, data, slots, hours)
            now = timestamp(datetime.now(UTC))
            # Слот уникален во всей сети и не переназначается. Первый по времени
            # слот служит стабильным ключом всего созданного пакета.
            assignment_id = slots[0].slot_id
            db.executemany(
                """INSERT INTO room_assignments(slot_id,room_id,created_at,assignment_id)
                   VALUES (?,?,?,?)""",
                [(s.slot_id, room_id, now, assignment_id) for s in slots],
            )
            return Assignment(
                assignment_id=assignment_id,
                room_id=room_id,
                department_id=room["department_id"],
                doctor=RoomDoctor(**doctor),
                date=data.day,
                slots=slots,
            )

    @staticmethod
    def _check_assignments(
        db: sqlite3.Connection,
        room_id: int,
        data: AssignmentCreate,
        slots: list[AssignedSlot],
        hours: Hours,
    ) -> None:
        # Один запрос охватывает все отделения и весь московский день, включая
        # соседнюю дату UTC. Порядок проверок общий для всего пакета.
        start = (
            datetime.combine(data.day, time.min, LOCAL_TIMEZONE)
            if data.day != date.min
            else datetime.min.replace(tzinfo=UTC)
        )
        end = datetime.combine(data.day, time.max, LOCAL_TIMEZONE)
        existing = db.execute(
            """SELECT a.room_id,s.doctor_id,s.id,s.starts_at,s.ends_at
            FROM room_assignments a JOIN slots s ON s.id=a.slot_id
            WHERE (a.room_id=? OR s.doctor_id=?) AND s.ends_at>? AND s.starts_at<=?
            ORDER BY s.starts_at,s.id""",
            (room_id, data.doctor_id, timestamp(start), timestamp(end)),
        ).fetchall()

        def overlaps(row: sqlite3.Row) -> bool:
            left = datetime.fromisoformat(row["starts_at"])
            right = datetime.fromisoformat(row["ends_at"])
            return any(s.starts_at < right and left < s.ends_at for s in slots)

        other_rooms = [r for r in existing if r["room_id"] != room_id]
        if any(overlaps(r) for r in other_rooms):
            raise DepartmentIssue(
                "doctor_overlap", "Врач уже принимает в другом кабинете в пересекающееся время."
            )
        if any(overlaps(r) for r in existing if r["doctor_id"] != data.doctor_id):
            raise DepartmentIssue(
                "room_overlap", "В этом кабинете уже принимает другой врач в пересекающееся время."
            )
        if any(datetime.fromisoformat(r["starts_at"]) >= start for r in other_rooms):
            raise DepartmentIssue(
                "doctor_multiple_rooms_per_day", "Врач уже назначен в другой кабинет на эту дату."
            )
        for slot in slots:
            if not hours.contains(slot.starts_at, slot.ends_at):
                raise DepartmentIssue(
                    "outside_clinic_hours",
                    f"Слот {slot.slot_id} выходит за рабочие часы поликлиники {hours.opens_at}–{hours.closes_at} (МСК).",
                )
        if any(r["id"] in data.slot_ids for r in existing):
            raise DepartmentIssue("slot_already_assigned", "Слот уже назначен в этот кабинет.")
