"""Общие модели и правила ввода для API, HTML-форм и хранилища."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

LOCAL_TIMEZONE = timezone(timedelta(hours=3), name="МСК")
NAME_MAX_LENGTH = 120
NOTE_MAX_LENGTH = 4000
SLOT_DURATION = timedelta(minutes=30)
SCHEDULE_START_IN_PAST = "Рабочий интервал должен начинаться в будущем."
EntityId = Annotated[int, Field(ge=1, le=2**63 - 1)]


def local_today() -> date:
    return datetime.now(LOCAL_TIMEZONE).date()


class InputModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    @field_validator("*", mode="before")
    @classmethod
    def reject_null_character(cls, value: object) -> object:
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Нулевой символ в тексте недопустим.")
        return value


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


class Clinic(BaseModel):
    id: EntityId
    name: str
    address: str


class Doctor(BaseModel):
    id: EntityId
    clinic_id: EntityId
    full_name: str
    specialty: str


class ScheduleIntervalCreate(InputModel):
    clinic_id: EntityId
    doctor_id: EntityId
    day: date = Field(alias="date")
    start_time: time
    end_time: time
    break_start: time | None = None
    break_end: time | None = None

    @field_validator("day", mode="before")
    @classmethod
    def parse_day(cls, value: object) -> date:
        if type(value) is date:
            return value
        if isinstance(value, str):
            try:
                day = date.fromisoformat(value)
            except ValueError:
                pass
            else:
                if day.isoformat() == value:
                    return day
        raise ValueError("Укажите существующую дату.")

    @field_validator("start_time", "end_time", "break_start", "break_end", mode="before")
    @classmethod
    def parse_time(cls, value: object) -> time | None:
        if value is None or isinstance(value, time):
            return value
        if isinstance(value, str):
            try:
                boundary = time.fromisoformat(value)
            except ValueError:
                pass
            else:
                if boundary.isoformat(timespec="minutes") == value and len(value) == 5:
                    return boundary
        raise ValueError("Укажите время в формате ЧЧ:ММ.")

    @field_validator("break_start", "break_end", mode="before")
    @classmethod
    def empty_break_time(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("start_time", "end_time", "break_start", "break_end")
    @classmethod
    def validate_step(cls, value: time | None) -> time | None:
        if value is not None and (
            value.minute not in (0, 30) or value.second or value.microsecond or value.tzinfo
        ):
            raise ValueError("Выберите границу получаса — :00 или :30.")
        return value

    @model_validator(mode="after")
    def validate_interval(self) -> "ScheduleIntervalCreate":
        if self.start_time >= self.end_time:
            raise ValueError("Окончание должно быть позже начала в пределах одной даты.")
        if self.break_start is not None and self.break_end is not None:
            if not self.start_time < self.break_start < self.break_end < self.end_time:
                raise ValueError(
                    "Перерыв должен начинаться и заканчиваться внутри рабочего интервала."
                )
        elif self.break_start is not None or self.break_end is not None:
            raise ValueError("Укажите и начало, и окончание перерыва.")
        if self.starts_at <= datetime.now(LOCAL_TIMEZONE):
            raise ValueError(SCHEDULE_START_IN_PAST)
        return self

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.day, self.start_time, LOCAL_TIMEZONE)

    @property
    def ends_at(self) -> datetime:
        return datetime.combine(self.day, self.end_time, LOCAL_TIMEZONE)

    def slot_bounds(self) -> list[tuple[datetime, datetime]]:
        sections = [(self.starts_at, self.ends_at)]
        if self.break_start is not None and self.break_end is not None:
            sections = [
                (self.starts_at, datetime.combine(self.day, self.break_start, LOCAL_TIMEZONE)),
                (datetime.combine(self.day, self.break_end, LOCAL_TIMEZONE), self.ends_at),
            ]
        slots = []
        for start, end in sections:
            while start < end:
                next_start = start + SLOT_DURATION
                slots.append((start, next_start))
                start = next_start
        return slots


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
        return self.appointment_id is None and self.starts_at > datetime.now(UTC)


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
