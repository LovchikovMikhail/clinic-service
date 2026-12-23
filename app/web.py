"""Серверные HTML-страницы. Для работы интерфейса JavaScript не нужен."""

import sqlite3
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.errors import (
    ConflictError,
    DepartmentIssue,
    NotFoundError,
    ScheduleConflictError,
    ScheduleValidationError,
)
from app.models import (
    LOCAL_TIMEZONE,
    NAME_MAX_LENGTH,
    NOTE_MAX_LENGTH,
    AppointmentCreate,
    AppointmentStatus,
    AssignmentCreate,
    DepartmentCreate,
    EntityId,
    Hours,
    PatientCreate,
    RoomCreate,
    ScheduleCreate,
    VisitComplete,
    local_today,
    raw_break_pair_error,
)
from app.repository import ClinicRepository


def field_errors(error: ValidationError) -> dict[str, str]:
    messages = {}
    for item in error.errors():
        loc = item.get("loc") or ()
        field = str(loc[0]) if loc else "__root__"
        if item["type"] == "string_too_long":
            message = f"Сократите текст до {item['ctx']['max_length']} символов."
        elif item["type"] == "value_error":
            message = str(item["ctx"]["error"])
        elif field == "birth_date":
            message = "Укажите существующую дату рождения."
        elif field == "patient_id":
            message = "Выберите пациента из списка."
        else:
            message = "Заполните поле — пробелы не считаются текстом."
        messages[field] = message
    return messages


def schedule_field_errors(error: ValidationError, values: dict[str, str]) -> dict[str, str]:
    messages = field_errors(error)
    root = messages.pop("__root__", None)
    pair_error = raw_break_pair_error(values)
    if pair_error is not None:
        field = "break_start" if not values.get("break_start", "").strip() else "break_end"
        messages[field] = pair_error
    # Корневую ошибку пары полей уже заменили точным сообщением у пустого поля.
    if root is not None and not ("оба поля" in root and "перерыв" in root):
        messages["__root__"] = root
    return messages


def format_conflict_message(intervals: list[tuple[datetime, datetime]]) -> str:
    parts = []
    for start, end in intervals[:8]:
        local_start = start.astimezone(LOCAL_TIMEZONE)
        local_end = end.astimezone(LOCAL_TIMEZONE)
        if local_start.date() == local_end.date():
            parts.append(f"{local_start:%H:%M}–{local_end:%H:%M}")
        else:
            parts.append(f"{local_start:%d.%m %H:%M}–{local_end:%d.%m %H:%M}")
    if len(intervals) > 8:
        parts.append(f"и ещё {len(intervals) - 8}")
    return (
        "У врача уже есть расписание на это время: "
        + ", ".join(parts)
        + ". Выберите другой интервал."
    )


def create_web_router(repository: ClinicRepository, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    templates.env.filters["local_datetime"] = lambda value: value.astimezone(
        LOCAL_TIMEZONE
    ).strftime("%d.%m.%Y, %H:%M")
    templates.env.filters["local_time"] = lambda value: value.astimezone(LOCAL_TIMEZONE).strftime(
        "%H:%M"
    )
    templates.env.filters["local_day"] = lambda value: (
        value.astimezone(LOCAL_TIMEZONE).date().isoformat()
    )
    templates.env.globals.update(
        name_max_length=NAME_MAX_LENGTH,
        note_max_length=NOTE_MAX_LENGTH,
        appointment_status=AppointmentStatus,
    )

    def render(
        request: Request, template: str, *, status_code: int = 200, **context: object
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request, name=template, context=context, status_code=status_code
        )

    def schedule_manage_page(
        request: Request,
        *,
        values: dict[str, str],
        status_code: int = 200,
        errors: dict[str, str] | None = None,
        general_error: str | None = None,
    ) -> HTMLResponse:
        clinics = []
        clinic = None
        doctors = []
        try:
            clinics = repository.list_clinics()
            raw_clinic_id = values.get("clinic_id", "").strip()
            if raw_clinic_id.isascii() and raw_clinic_id.isdigit() and len(raw_clinic_id) <= 19:
                clinic_id = int(raw_clinic_id)
                if 1 <= clinic_id <= 2**63 - 1:
                    try:
                        clinic = repository.get_clinic(clinic_id)
                    except NotFoundError:
                        clinic = None
                    else:
                        try:
                            doctors = repository.list_doctors(clinic.id)
                        except NotFoundError:
                            clinic = None
                            doctors = []
        except sqlite3.OperationalError:
            # Если база заблокирована, форма ошибки всё равно должна открыться.
            if not errors and general_error is None:
                raise
            clinics = []
            clinic = None
            doctors = []
        selector_date = (local_today() + timedelta(days=1)).isoformat()
        day_value = values.get("date", "").strip()
        with suppress(ValueError):
            selector_date = date.fromisoformat(day_value).isoformat()
        back_url = f"/?clinic_id={clinic.id}&date={selector_date}" if clinic else "/"
        return render(
            request,
            "schedule_manage.html",
            status_code=status_code,
            nav="schedule",
            clinics=clinics,
            clinic=clinic,
            doctors=doctors,
            values=values,
            errors=errors or {},
            general_error=general_error,
            selector_date=selector_date,
            back_url=back_url,
        )

    @router.get("/", response_class=HTMLResponse)
    def schedule(
        request: Request,
        clinic_id: EntityId | None = None,
        day: Annotated[date | None, Query(alias="date")] = None,
    ) -> HTMLResponse:
        clinics = repository.list_clinics()
        selected_day = day or local_today() + timedelta(days=1)
        selected_clinic = None
        slots = []
        if clinic_id is not None:
            selected_clinic = repository.get_clinic(clinic_id)
        elif clinics:
            selected_clinic = clinics[0]
        if selected_clinic:
            slots = repository.list_slots(selected_clinic.id, selected_day)
        notice = None
        if request.query_params.get("notice") == "schedule_added":
            created = request.query_params.get("created", "")
            notice = "Расписание добавлено."
            if created.isascii() and created.isdigit():
                try:
                    count = int(created)
                except ValueError:
                    pass
                else:
                    if count > 0:
                        notice = f"Расписание добавлено. Создано слотов: {count}."
        return render(
            request,
            "schedule.html",
            nav="schedule",
            clinics=clinics,
            clinic=selected_clinic,
            day=selected_day,
            slots=slots,
            notice=notice,
        )

    @router.get("/schedule/manage", response_class=HTMLResponse)
    def schedule_manage(
        request: Request,
        clinic_id: EntityId | None = None,
        day: Annotated[date | None, Query(alias="date")] = None,
    ) -> HTMLResponse:
        clinics = repository.list_clinics()
        if clinic_id is not None:
            selected_clinic = repository.get_clinic(clinic_id)
        elif clinics:
            selected_clinic = clinics[0]
        else:
            selected_clinic = None
        selected_day = day or local_today() + timedelta(days=1)
        values = {
            "clinic_id": str(selected_clinic.id) if selected_clinic else "",
            "doctor_id": "",
            "date": selected_day.isoformat(),
            "start_time": "",
            "end_time": "",
            "break_start": "",
            "break_end": "",
        }
        return schedule_manage_page(request, values=values)

    @router.post("/schedule/manage", response_model=None)
    def create_schedule(
        request: Request,
        clinic_id: Annotated[str, Form()] = "",
        doctor_id: Annotated[str, Form()] = "",
        day: Annotated[str, Form(alias="date")] = "",
        start_time: Annotated[str, Form()] = "",
        end_time: Annotated[str, Form()] = "",
        break_start: Annotated[str, Form()] = "",
        break_end: Annotated[str, Form()] = "",
    ) -> HTMLResponse | RedirectResponse:
        values = {
            "clinic_id": clinic_id,
            "doctor_id": doctor_id,
            "date": day,
            "start_time": start_time,
            "end_time": end_time,
            "break_start": break_start,
            "break_end": break_end,
        }
        try:
            data = ScheduleCreate.model_validate(values)
        except ValidationError as error:
            return schedule_manage_page(
                request,
                values=values,
                status_code=422,
                errors=schedule_field_errors(error, values),
            )
        try:
            created = repository.create_schedule(data)
        except NotFoundError as error:
            return schedule_manage_page(
                request, values=values, status_code=404, general_error=str(error)
            )
        except ScheduleValidationError as error:
            return schedule_manage_page(
                request,
                values=values,
                status_code=422,
                errors={error.field: str(error)},
            )
        except ScheduleConflictError as error:
            return schedule_manage_page(
                request,
                values=values,
                status_code=409,
                general_error=format_conflict_message(error.intervals),
            )
        except ConflictError as error:
            return schedule_manage_page(
                request, values=values, status_code=409, general_error=str(error)
            )
        return RedirectResponse(
            f"/?clinic_id={data.clinic_id}&date={data.date.isoformat()}"
            f"&notice=schedule_added&created={created}",
            status_code=303,
        )

    @router.get("/patients", response_class=HTMLResponse)
    def patients(request: Request) -> HTMLResponse:
        return render(request, "patients.html", nav="patients", patients=repository.list_patients())

    @router.get("/patients/new", response_class=HTMLResponse)
    def new_patient(request: Request) -> HTMLResponse:
        return render(
            request, "patient_form.html", nav="patients", values={}, errors={}, today=local_today()
        )

    @router.post("/patients", response_model=None)
    def create_patient(
        request: Request,
        full_name: Annotated[str, Form()] = "",
        birth_date: Annotated[str, Form()] = "",
        phone: Annotated[str, Form()] = "",
    ) -> HTMLResponse | RedirectResponse:
        values = {"full_name": full_name, "birth_date": birth_date, "phone": phone}
        try:
            data = PatientCreate.model_validate(values)
        except ValidationError as error:
            return render(
                request,
                "patient_form.html",
                status_code=422,
                nav="patients",
                values=values,
                errors=field_errors(error),
                today=local_today(),
            )
        patient = repository.create_patient(data)
        return RedirectResponse(f"/patients/{patient.id}?notice=created", status_code=303)

    @router.get("/patients/{patient_id}", response_class=HTMLResponse)
    def patient_detail(request: Request, patient_id: EntityId) -> HTMLResponse:
        patient = repository.get_patient(patient_id)
        return render(
            request,
            "patient_detail.html",
            nav="patients",
            patient=patient,
            appointments=repository.list_appointments(patient_id=patient_id),
            lab_results=repository.list_lab_results(patient_id),
            notice="Пациент добавлен." if request.query_params.get("notice") == "created" else None,
        )

    @router.get("/appointments", response_class=HTMLResponse)
    def appointments(request: Request) -> HTMLResponse:
        return render(
            request,
            "appointments.html",
            nav="appointments",
            appointments=repository.list_appointments(),
        )

    @router.get("/appointments/new", response_class=HTMLResponse)
    def new_appointment(request: Request, slot_id: EntityId) -> HTMLResponse:
        slot = repository.get_slot(slot_id)
        return render(
            request,
            "booking.html",
            nav="schedule",
            slot=slot,
            patients=repository.list_patients(),
            values={},
            error=None,
        )

    @router.post("/appointments", response_model=None)
    def book(
        request: Request,
        slot_id: Annotated[EntityId, Form()],
        patient_id: Annotated[str, Form()] = "",
    ) -> HTMLResponse | RedirectResponse:
        slot = repository.get_slot(slot_id)
        error_message = None
        status_code = 422
        try:
            data = AppointmentCreate(slot_id=slot_id, patient_id=patient_id)
            appointment = repository.book(data)
        except ValidationError as error:
            error_message = field_errors(error).get("patient_id", "Проверьте данные записи.")
        except (ConflictError, NotFoundError) as error:
            error_message = str(error)
            status_code = 409 if isinstance(error, ConflictError) else 404
        else:
            return RedirectResponse(
                f"/appointments/{appointment.id}?notice=booked", status_code=303
            )
        return render(
            request,
            "booking.html",
            status_code=status_code,
            nav="schedule",
            slot=repository.get_slot(slot.id),
            patients=repository.list_patients(),
            values={"patient_id": patient_id},
            error=error_message,
        )

    def appointment_page(
        request: Request,
        appointment_id: int,
        *,
        status_code: int = 200,
        error: str | None = None,
        note: str = "",
    ) -> HTMLResponse:
        appointment = repository.get_appointment(appointment_id)
        notices = {
            "booked": "Пациент записан на приём.",
            "cancelled": "Запись отменена. Время снова доступно для записи, если приём ещё не начался.",
            "completed": "Приём завершён. Заметка сохранена в медицинской карте.",
        }
        return render(
            request,
            "appointment_detail.html",
            status_code=status_code,
            nav="appointments",
            appointment=appointment,
            can_complete=appointment.starts_at <= datetime.now(UTC),
            notice=notices.get(request.query_params.get("notice", "")) if error is None else None,
            error=error,
            note=note,
        )

    @router.get("/appointments/{appointment_id}", response_class=HTMLResponse)
    def appointment_detail(request: Request, appointment_id: EntityId) -> HTMLResponse:
        return appointment_page(request, appointment_id)

    @router.post("/appointments/{appointment_id}/cancel", response_model=None)
    def cancel(request: Request, appointment_id: EntityId) -> HTMLResponse | RedirectResponse:
        try:
            repository.cancel(appointment_id)
        except ConflictError as error:
            return appointment_page(request, appointment_id, status_code=409, error=str(error))
        return RedirectResponse(f"/appointments/{appointment_id}?notice=cancelled", status_code=303)

    @router.post("/appointments/{appointment_id}/complete", response_model=None)
    def complete(
        request: Request, appointment_id: EntityId, note: Annotated[str, Form()] = ""
    ) -> HTMLResponse | RedirectResponse:
        repository.get_appointment(appointment_id)
        try:
            data = VisitComplete(note=note)
            repository.complete(appointment_id, data)
        except ValidationError as error:
            return appointment_page(
                request,
                appointment_id,
                status_code=422,
                error=field_errors(error)["note"],
                note=note,
            )
        except ConflictError as error:
            return appointment_page(
                request, appointment_id, status_code=409, error=str(error), note=note
            )
        return RedirectResponse(f"/appointments/{appointment_id}?notice=completed", status_code=303)

    @router.get("/departments", response_class=HTMLResponse)
    def departments(request: Request, clinic_id: EntityId | None = None, saved: bool = False):
        return department_list(request, clinic_id, saved=saved)

    def department_list(request, clinic_id, *, saved=False, error="", status=200, **values):
        clinics = repository.list_clinics()
        if clinic_id is None and clinics:
            clinic_id = clinics[0].id
        return render(
            request,
            "departments.html",
            nav="departments",
            clinics=clinics,
            clinic_id=clinic_id,
            hours=repository.clinic_hours(clinic_id) if clinic_id else None,
            departments=repository.list_departments(clinic_id) if clinic_id else [],
            saved=saved,
            error=error,
            status_code=status,
            **values,
        )

    @router.post("/departments", response_model=None)
    def edit_clinic(
        request: Request,
        clinic_id: Annotated[EntityId, Form()],
        action: Annotated[str, Form()],
        name: Annotated[str, Form()] = "",
        opens_at: Annotated[str, Form()] = "",
        closes_at: Annotated[str, Form()] = "",
    ):
        try:
            if action == "hours":
                repository.clinic_hours(clinic_id, Hours(opens_at=opens_at, closes_at=closes_at))
            elif action == "department":
                repository.create_department(DepartmentCreate(clinic_id=clinic_id, name=name))
            else:
                raise ValueError
        except DepartmentIssue as exc:
            if exc.code.endswith("_not_found"):
                raise
            return department_list(
                request,
                clinic_id,
                error=str(exc),
                status=409,
                name=name,
                opens_at=opens_at,
                closes_at=closes_at,
            )
        except ValueError:
            return department_list(
                request,
                clinic_id,
                error="Проверьте название или часы работы. Укажите время с шагом 30 минут.",
                status=422,
                name=name,
                opens_at=opens_at,
                closes_at=closes_at,
            )
        return RedirectResponse(f"/departments?clinic_id={clinic_id}&saved=true", 303)

    def department_page(
        request, department_id, day, *, saved=False, error="", status=200, **values
    ):
        dep = repository.get_department(department_id)
        return render(
            request,
            "department.html",
            nav="departments",
            dep=dep,
            day=day,
            slots=repository.list_slots(dep.clinic_id, day),
            saved=saved,
            error=error,
            status_code=status,
            **values,
        )

    @router.get("/departments/{department_id}", response_class=HTMLResponse)
    def show_department(
        request: Request, department_id: EntityId, day: date | None = None, saved: bool = False
    ):
        return department_page(request, department_id, day or local_today(), saved=saved)

    @router.post("/departments/{department_id}", response_model=None)
    def edit_department(
        request: Request,
        department_id: EntityId,
        day: Annotated[date, Form()],
        name: Annotated[str, Form()] = "",
        specialties: Annotated[str, Form()] = "",
        room_id: Annotated[EntityId | None, Form()] = None,
        doctor_id: Annotated[EntityId | None, Form()] = None,
        slot_ids: Annotated[list[EntityId] | None, Form()] = None,
    ):
        values = dict(
            name=name,
            specialties=specialties,
            room_id=room_id,
            doctor_id=doctor_id,
            selected=slot_ids or [],
        )
        try:
            if room_id is None:
                repository.create_room(
                    department_id, RoomCreate(name=name, specialties=specialties.split(","))
                )
            else:
                if repository.get_room(room_id).department_id != department_id:
                    raise ValueError
                repository.assign_slots(
                    room_id,
                    AssignmentCreate(
                        doctor_id=doctor_id, date=day.isoformat(), slot_ids=slot_ids or []
                    ),
                )
        except DepartmentIssue as exc:
            if exc.code.endswith("_not_found"):
                raise
            return department_page(
                request,
                department_id,
                day,
                error=str(exc),
                status=422 if exc.field else 409,
                **values,
            )
        except ValueError:
            return department_page(
                request,
                department_id,
                day,
                error="Выберите время приёма."
                if room_id
                else "Укажите кабинет и неповторяющиеся специализации.",
                status=422,
                **values,
            )
        return RedirectResponse(f"/departments/{department_id}?day={day}&saved=true", 303)

    return router
