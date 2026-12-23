"""Общие модели и правила ввода для API, HTML-форм и хранилища."""

import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    computed_field,
    field_validator,
    model_validator,
)

LOCAL_TIMEZONE = timezone(timedelta(hours=3), name="МСК")
NAME_MAX_LENGTH = 120
SLOT_DURATION = timedelta(minutes=30)
SCHEDULE_START_IN_PAST = "Рабочий интервал должен начинаться в будущем."
NOTE_MAX_LENGTH = 4000
EntityId = Annotated[int, Field(ge=1, le=2**63 - 1)]
TIME_PATTERN = re.compile(r"^(?P<hour>[0-9]{2}):(?P<minute>[0-9]{2})(?::00)?$")
DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
BREAK_PAIR_MESSAGE = "Укажите и начало, и окончание перерыва или оставьте оба поля пустыми."


def now_utc() -> datetime:
    return datetime.now(UTC)


def local_today() -> date:
    return now_utc().astimezone(LOCAL_TIMEZONE).date()


class InputModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    @field_validator("*", mode="before")
    @classmethod
    def reject_null_character(cls, value: object) -> object:
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Нулевой символ в тексте недопустим.")
        return value


def parse_entity_id(value: object, message: str) -> int:
    if value is None:
        raise ValueError(message)
    text = str(value).strip()
    if not text or not text.isascii() or not text.isdigit() or len(text) > 19:
        raise ValueError(message)
    number = int(text)
    if not 1 <= number <= 2**63 - 1:
        raise ValueError(message)
    return number


def parse_schedule_date(value: object) -> date:
    if value is None or not str(value).strip():
        raise ValueError("Укажите дату.")
    text = str(value).strip()
    if DATE_PATTERN.fullmatch(text) is None:
        raise ValueError("Укажите корректную дату.")
    try:
        parsed = date.fromisoformat(text)
    except ValueError as error:
        raise ValueError("Укажите корректную дату.") from error
    if parsed < local_today():
        raise ValueError("Дата не может быть в прошлом.")
    return parsed


def parse_schedule_time(value: object, *, break_time: bool) -> time | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = TIME_PATTERN.fullmatch(text)
    if match is None:
        raise ValueError(
            "Укажите время перерыва в формате ЧЧ:ММ."
            if break_time
            else "Укажите время в формате ЧЧ:ММ."
        )
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    if hour > 23 or minute not in (0, 30):
        raise ValueError(
            "Перерыв должен начинаться и заканчиваться в :00 или :30."
            if break_time
            else "Рабочий интервал должен начинаться и заканчиваться в :00 или :30."
        )
    return time(hour, minute)


def raw_break_pair_error(values: dict[str, str]) -> str | None:
    """Проверяет пару полей перерыва до разбора, чтобы не терять её при других ошибках."""
    break_start = values.get("break_start", "").strip()
    break_end = values.get("break_end", "").strip()
    if bool(break_start) != bool(break_end):
        return BREAK_PAIR_MESSAGE
    return None


class PatientCreate(InputModel):
    full_name: str = Field(min_length=1, max_length=NAME_MAX_LENGTH)
    birth_date: date
    phone: str = Field(default="", max_length=30)

    @field_validator("birth_date")
    @classmethod
    def validate_birth_date(cls, value: date) -> date:
        if value > local_today():
            raise ValueError("Дата рождения не может быть в будущем.")
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        if value and (
            any(char not in "+0123456789 ()-" for char in value)
            or not 7 <= sum(char.isdigit() for char in value) <= 15
        ):
            raise ValueError("Укажите от 7 до 15 цифр; допустимы +, пробелы, скобки и дефисы.")
        return value


class Patient(PatientCreate):
    id: EntityId
    created_at: datetime


class ScheduleCreate(InputModel):
    clinic_id: EntityId
    doctor_id: EntityId
    date: date
    start_time: time
    end_time: time
    break_start: time | None = None
    break_end: time | None = None

    @field_validator("clinic_id", mode="before")
    @classmethod
    def validate_clinic_id(cls, value: object) -> int:
        return parse_entity_id(value, "Выберите поликлинику.")

    @field_validator("doctor_id", mode="before")
    @classmethod
    def validate_doctor_id(cls, value: object) -> int:
        return parse_entity_id(value, "Выберите врача из выбранной поликлиники.")

    @field_validator("date", mode="before")
    @classmethod
    def validate_date(cls, value: object) -> date:
        return parse_schedule_date(value)

    @field_validator("start_time", mode="before")
    @classmethod
    def validate_start_time_format(cls, value: object) -> time:
        parsed = parse_schedule_time(value, break_time=False)
        if parsed is None:
            raise ValueError("Укажите начало и окончание рабочего интервала.")
        return parsed

    @field_validator("start_time")
    @classmethod
    def validate_start_time_today(cls, value: time, info: ValidationInfo) -> time:
        day = info.data.get("date")
        if day == local_today():
            start = datetime.combine(day, value, LOCAL_TIMEZONE)
            if start <= now_utc():
                raise ValueError(
                    "Для сегодняшней даты начало рабочего интервала должно быть позже "
                    "текущего времени."
                )
        return value

    @field_validator("end_time", mode="before")
    @classmethod
    def validate_end_time_format(cls, value: object) -> time:
        parsed = parse_schedule_time(value, break_time=False)
        if parsed is None:
            raise ValueError("Укажите начало и окончание рабочего интервала.")
        return parsed

    @field_validator("end_time")
    @classmethod
    def validate_end_time_order(cls, value: time, info: ValidationInfo) -> time:
        start = info.data.get("start_time")
        if start is not None and value <= start:
            raise ValueError("Окончание рабочего интервала должно быть позже начала.")
        return value

    @field_validator("break_start", mode="before")
    @classmethod
    def validate_break_start_format(cls, value: object) -> time | None:
        return parse_schedule_time(value, break_time=True)

    @field_validator("break_start")
    @classmethod
    def validate_break_start_inside(cls, value: time | None, info: ValidationInfo) -> time | None:
        if value is None:
            return value
        start = info.data.get("start_time")
        end = info.data.get("end_time")
        if (start is not None and value <= start) or (end is not None and value >= end):
            raise ValueError(
                "Перерыв должен находиться строго внутри рабочего интервала и оставлять "
                "минимум один слот до и после."
            )
        return value

    @field_validator("break_end", mode="before")
    @classmethod
    def validate_break_end_format(cls, value: object) -> time | None:
        return parse_schedule_time(value, break_time=True)

    @field_validator("break_end")
    @classmethod
    def validate_break_end_inside(cls, value: time | None, info: ValidationInfo) -> time | None:
        if value is None:
            return value
        break_start = info.data.get("break_start")
        end = info.data.get("end_time")
        if break_start is not None and value <= break_start:
            raise ValueError("Окончание перерыва должно быть позже начала.")
        if end is not None and value >= end:
            raise ValueError(
                "Перерыв должен находиться строго внутри рабочего интервала и оставлять "
                "минимум один слот до и после."
            )
        return value

    @model_validator(mode="after")
    def validate_break_pair(self) -> Self:
        if (self.break_start is None) != (self.break_end is None):
            raise ValueError(BREAK_PAIR_MESSAGE)
        return self

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.date, self.start_time, LOCAL_TIMEZONE)

    @property
    def ends_at(self) -> datetime:
        return datetime.combine(self.date, self.end_time, LOCAL_TIMEZONE)

    def slot_bounds(self) -> list[tuple[datetime, datetime]]:
        sections = [(self.starts_at, self.ends_at)]
        if self.break_start is not None and self.break_end is not None:
            sections = [
                (self.starts_at, datetime.combine(self.date, self.break_start, LOCAL_TIMEZONE)),
                (datetime.combine(self.date, self.break_end, LOCAL_TIMEZONE), self.ends_at),
            ]
        slots = []
        for start, end in sections:
            while start < end:
                next_start = start + SLOT_DURATION
                slots.append((start, next_start))
                start = next_start
        return slots


ScheduleIntervalCreate = ScheduleCreate


class Clinic(BaseModel):
    id: EntityId
    name: str
    address: str


class Doctor(BaseModel):
    id: EntityId
    clinic_id: EntityId
    full_name: str
    specialty: str


class Slot(BaseModel):
    id: EntityId
    doctor_id: EntityId
    doctor_name: str
    specialty: str
    clinic_id: EntityId
    clinic_name: str
    starts_at: datetime
    ends_at: datetime
    appointment_id: EntityId | None = None

    @computed_field
    @property
    def is_available(self) -> bool:
        return self.appointment_id is None and self.starts_at > now_utc()


class AppointmentStatus(StrEnum):
    SCHEDULED = "scheduled"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        return {
            self.SCHEDULED: "Запланирован",
            self.COMPLETED: "Завершён",
            self.CANCELLED: "Отменён",
        }[self]


class AppointmentCreate(InputModel):
    slot_id: EntityId
    patient_id: EntityId


class VisitComplete(InputModel):
    note: str = Field(min_length=1, max_length=NOTE_MAX_LENGTH)


class Appointment(BaseModel):
    id: EntityId
    slot_id: EntityId
    patient_id: EntityId
    patient_name: str
    doctor_name: str
    specialty: str
    clinic_id: EntityId
    clinic_name: str
    starts_at: datetime
    ends_at: datetime
    status: AppointmentStatus
    note: str
    created_at: datetime
    completed_at: datetime | None


class LabResult(BaseModel):
    id: EntityId
    patient_id: EntityId
    study_name: str
    result: str
    received_at: datetime


class PatientCard(BaseModel):
    patient: Patient
    appointments: list[Appointment]
    lab_results: list[LabResult]


Clock = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):(00|30)$")]
Label = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
StrictId = Annotated[EntityId, Field(strict=True)]


class Hours(InputModel):
    opens_at: Clock
    closes_at: Clock

    @model_validator(mode="after")
    def ordered(self):
        if self.opens_at >= self.closes_at:
            raise ValueError("Закрытие должно быть позже открытия.")
        return self

    def contains(self, start: datetime, end: datetime) -> bool:
        start = start.astimezone(LOCAL_TIMEZONE)
        end = end.astimezone(LOCAL_TIMEZONE)
        opening = time.fromisoformat(self.opens_at)
        closing = time.fromisoformat(self.closes_at)
        return start.date() == end.date() and opening <= start.time() < end.time() <= closing


class DepartmentCreate(InputModel):
    clinic_id: StrictId
    name: Label


class Department(DepartmentCreate):
    id: EntityId


class RoomCreate(InputModel):
    name: Label
    specialties: list[Label] = Field(min_length=1, json_schema_extra={"uniqueItems": True})

    @field_validator("specialties")
    @classmethod
    def distinct(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("Специализации не должны повторяться.")
        return values


class AssignmentCreate(InputModel):
    doctor_id: StrictId
    day: date = Field(alias="date")
    slot_ids: list[StrictId] = Field(min_length=1, json_schema_extra={"uniqueItems": True})

    @field_validator("day", mode="before")
    @classmethod
    def calendar_day(cls, value):
        if not isinstance(value, str) or len(value) != 10 or value[4] != "-" or value[7] != "-":
            raise ValueError("Дата должна иметь формат ГГГГ-ММ-ДД.")
        return value

    @field_validator("slot_ids")
    @classmethod
    def distinct(cls, values: list[int]) -> list[int]:
        if len(set(values)) != len(values):
            raise ValueError("Слоты не должны повторяться.")
        return values


class AssignedSlot(BaseModel):
    slot_id: EntityId
    starts_at: datetime
    ends_at: datetime


class RoomDoctor(BaseModel):
    id: EntityId
    full_name: str
    specialty: str


class DoctorSlots(RoomDoctor):
    slots: list[AssignedSlot] = Field(default_factory=list)


class RoomView(RoomCreate):
    id: EntityId
    doctors: list[DoctorSlots] = Field(default_factory=list)


class Room(RoomView):
    department_id: EntityId


class DepartmentDetail(Department):
    clinic_name: str
    clinic_working_hours: Hours
    rooms: list[RoomView]


class Assignment(BaseModel):
    assignment_id: EntityId
    room_id: EntityId
    department_id: EntityId
    doctor: RoomDoctor
    day: date = Field(alias="date")
    slots: list[AssignedSlot]


class DepartmentError(BaseModel):
    detail: str
    code: str
