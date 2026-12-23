"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    Appointment,
    AppointmentCreate,
    Assignment,
    AssignmentCreate,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetail,
    DepartmentError,
    Doctor,
    EntityId,
    Hours,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomCreate,
    Slot,
    VisitComplete,
)
from app.repository import ClinicRepository


def create_api_router(repository: ClinicRepository) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/clinics", tags=["Расписание"], summary="Поликлиники")
    def list_clinics() -> list[Clinic]:
        return repository.list_clinics()

    @router.get("/doctors", tags=["Расписание"], summary="Врачи поликлиники")
    def list_doctors(clinic_id: EntityId) -> list[Doctor]:
        return repository.list_doctors(clinic_id)

    @router.get(
        "/slots", tags=["Расписание"], summary="Расписание на дату (по московскому времени)"
    )
    def list_slots(clinic_id: EntityId, day: Annotated[date, Query(alias="date")]) -> list[Slot]:
        return repository.list_slots(clinic_id, day)

    @router.get("/patients", tags=["Пациенты"], summary="Пациенты")
    def list_patients() -> list[Patient]:
        return repository.list_patients()

    @router.post("/patients", status_code=201, tags=["Пациенты"], summary="Создать пациента")
    def create_patient(data: PatientCreate, response: Response) -> Patient:
        patient = repository.create_patient(data)
        response.headers["Location"] = f"/api/patients/{patient.id}"
        return patient

    @router.get("/patients/{patient_id}", tags=["Пациенты"], summary="Медицинская карта пациента")
    def patient_card(patient_id: EntityId) -> PatientCard:
        return PatientCard(
            patient=repository.get_patient(patient_id),
            appointments=repository.list_appointments(patient_id=patient_id),
            lab_results=repository.list_lab_results(patient_id),
        )

    @router.get("/appointments", tags=["Приёмы"], summary="Все записи на приём")
    def list_appointments() -> list[Appointment]:
        return repository.list_appointments()

    @router.post("/appointments", status_code=201, tags=["Приёмы"], summary="Записать пациента")
    def book(data: AppointmentCreate, response: Response) -> Appointment:
        appointment = repository.book(data)
        response.headers["Location"] = f"/api/appointments/{appointment.id}"
        return appointment

    @router.get("/appointments/{appointment_id}", tags=["Приёмы"], summary="Карточка приёма")
    def get_appointment(appointment_id: EntityId) -> Appointment:
        return repository.get_appointment(appointment_id)

    @router.post(
        "/appointments/{appointment_id}/cancel", tags=["Приёмы"], summary="Отменить запись"
    )
    def cancel(appointment_id: EntityId) -> Appointment:
        return repository.cancel(appointment_id)

    @router.post(
        "/appointments/{appointment_id}/complete",
        tags=["Приёмы"],
        summary="Завершить приём с заметкой",
    )
    def complete(appointment_id: EntityId, data: VisitComplete) -> Appointment:
        return repository.complete(appointment_id, data)

    departments = APIRouter(tags=["Отделения"], responses={404: {"model": DepartmentError}})
    conflicts = {409: {"model": DepartmentError}}

    created = {
        **conflicts,
        201: {
            "headers": {"Location": {"description": "Адрес ресурса", "schema": {"type": "string"}}}
        },
    }

    @departments.get("/clinics/{clinic_id}/hours", operation_id="getHours")
    def get_hours(clinic_id: EntityId) -> Hours:
        return repository.clinic_hours(clinic_id)

    @departments.put("/clinics/{clinic_id}/hours", operation_id="setHours", responses=conflicts)
    def set_hours(clinic_id: EntityId, data: Hours) -> Hours:
        return repository.clinic_hours(clinic_id, data)

    @departments.get("/departments", operation_id="listDepartments")
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @departments.post(
        "/departments", operation_id="createDepartment", status_code=201, responses=created
    )
    def create_department(data: DepartmentCreate, response: Response) -> Department:
        dep = repository.create_department(data)
        response.headers["Location"] = f"/api/departments/{dep.id}"
        return dep

    @departments.get("/departments/{department_id}", operation_id="getDepartment")
    def get_department(department_id: EntityId) -> DepartmentDetail:
        return repository.get_department(department_id)

    @departments.post(
        "/departments/{department_id}/rooms",
        operation_id="createRoom",
        status_code=201,
        responses=created,
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @departments.get("/rooms/{room_id}", operation_id="getRoom")
    def get_room(room_id: EntityId) -> Room:
        return repository.get_room(room_id)

    @departments.post(
        "/rooms/{room_id}/assignments",
        operation_id="assignSlots",
        status_code=201,
        responses=created,
    )
    def assign_slots(room_id: EntityId, data: AssignmentCreate, response: Response) -> Assignment:
        assignment = repository.assign_slots(room_id, data)
        response.headers["Location"] = f"/api/assignments/{assignment.assignment_id}"
        return assignment

    @departments.get("/assignments/{assignment_id}", operation_id="getAssignment")
    def get_assignment(assignment_id: EntityId) -> Assignment:
        return repository.get_assignment(assignment_id)

    router.include_router(departments)
    return router
