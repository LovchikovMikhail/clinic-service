from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository


def test_schedule_and_booking_flow(client: TestClient, repository: ClinicRepository) -> None:
    day = repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date().isoformat()
    response = client.get("/", params={"clinic_id": 1, "date": day})
    assert response.status_code == 200
    assert "Расписание приёмов" in response.text
    assert "/appointments/new?slot_id=1" in response.text
    assert client.get("/appointments/new?slot_id=1").status_code == 200
    response = client.post(
        "/appointments", data={"slot_id": 1, "patient_id": 1}, follow_redirects=False
    )
    assert response.status_code == 303
    detail = client.get(response.headers["location"])
    assert "Пациент записан на приём." in detail.text
    assert "Иванов Иван" in detail.text
    appointment_id = repository.list_appointments()[0].id
    assert f"/appointments/{appointment_id}" in client.get("/appointments").text
    assert "Иванов Иван" in client.get("/patients").text
    assert "Запланирован" in client.get("/patients/1").text
    response = client.post(f"/appointments/{appointment_id}/cancel", follow_redirects=False)
    assert response.status_code == 303
    assert "Запись отменена." in client.get(response.headers["location"]).text
    assert repository.get_slot(1).is_available


def test_manage_schedule_and_book_new_slot(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=4)
    for clinic_id, doctor, other in ((1, "Соколова", "Белов"), (2, "Белов", "Соколова")):
        response = client.get("/schedule/manage", params={"clinic_id": clinic_id, "date": day})
        assert response.status_code == 200
        assert f'value="{day.isoformat()}"' in response.text
        assert doctor in response.text
        assert other not in response.text

    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": 1,
            "doctor_id": 1,
            "date": day.isoformat(),
            "start_time": "00:00",
            "end_time": "02:00",
            "break_start": "01:00",
            "break_end": "01:30",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert (
        response.headers["location"] == f"/?clinic_id=1&date={day}&notice=schedule_added&created=3"
    )
    page = client.get(response.headers["location"])
    assert "Расписание добавлено. Создано слотов: 3." in page.text
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()
    utc_day = day - timedelta(days=1)
    assert [slot["starts_at"] for slot in slots] == [
        f"{utc_day}T21:00:00Z",
        f"{utc_day}T21:30:00Z",
        f"{utc_day}T22:30:00Z",
    ]
    assert all(slot["is_available"] for slot in slots)
    slot_id = slots[0]["id"]
    assert f"/appointments/new?slot_id={slot_id}" in page.text
    assert "/schedule/manage?clinic_id=1" in page.text
    booked = client.post(
        "/appointments", data={"slot_id": slot_id, "patient_id": 1}, follow_redirects=False
    )
    assert booked.status_code == 303
    assert repository.list_appointments()[0].slot_id == slot_id


@pytest.mark.parametrize(
    "invalid_values, message",
    [
        ({"date": "2026-02-30"}, "Укажите корректную дату."),
        ({"start_time": "12:10"}, "начинаться и заканчиваться в :00 или :30."),
        ({"start_time": "12:00:01"}, "Укажите время в формате ЧЧ:ММ."),
        ({"start_time": ""}, "Укажите начало и окончание рабочего интервала."),
        ({"end_time": "09:00"}, "Окончание рабочего интервала должно быть позже начала"),
        (
            {"break_start": "12:30"},
            "Укажите и начало, и окончание перерыва или оставьте оба поля пустыми.",
        ),
        (
            {"break_start": "12:30", "break_end": "13:10"},
            "начинаться и заканчиваться в :00 или :30.",
        ),
        (
            {"break_start": "12:00", "break_end": "12:30"},
            "Перерыв должен находиться строго внутри рабочего интервала",
        ),
        (
            {"break_start": "13:00", "break_end": "12:30"},
            "Окончание перерыва должно быть позже начала.",
        ),
        ({"date": "2000-01-01"}, "Дата не может быть в прошлом."),
        ({"doctor_id": "3"}, "Выберите врача из выбранной поликлиники."),
    ],
)
def test_manage_schedule_errors_explain_problem(
    client: TestClient, invalid_values: dict[str, str], message: str
) -> None:
    day = local_today() + timedelta(days=4)
    values = {
        "clinic_id": "1",
        "doctor_id": "1",
        "date": day.isoformat(),
        "start_time": "12:00",
        "end_time": "14:00",
    }
    response = client.post("/schedule/manage", data=values | invalid_values)
    assert response.status_code == 422
    assert message in response.text
    assert f'value="{invalid_values.get("end_time", "14:00")}"' in response.text
    assert client.get("/api/slots", params={"clinic_id": 1, "date": day}).json() == []


def test_manage_schedule_rejects_existing_slot_during_break(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date()
    slots_before = repository.list_slots(1, day)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": 1,
            "doctor_id": 1,
            "date": day.isoformat(),
            "start_time": "09:30",
            "end_time": "11:30",
            "break_start": "10:00",
            "break_end": "11:00",
        },
    )
    assert response.status_code == 409
    assert "У врача уже есть расписание на это время" in response.text
    assert 'value="1" selected' in response.text
    assert 'value="09:30"' in response.text
    assert repository.list_slots(1, day) == slots_before


def test_patient_form_errors_preserve_input(client: TestClient) -> None:
    response = client.post(
        "/patients",
        data={"full_name": "Сидорова Анна", "birth_date": "2000-01-01", "phone": "ошибка"},
    )
    assert response.status_code == 422
    assert 'value="Сидорова Анна"' in response.text
    assert 'value="2000-01-01"' in response.text
    assert 'value="ошибка"' in response.text
    assert 'aria-invalid="true"' in response.text
    assert "от 7 до 15 цифр" in response.text


def test_patient_creation_and_html_escaping(client: TestClient) -> None:
    payload = '<script>alert("x")</script>'
    response = client.post(
        "/patients", data={"full_name": payload, "birth_date": "2000-01-01"}, follow_redirects=False
    )
    assert response.status_code == 303
    detail = client.get(response.headers["location"])
    assert payload not in detail.text
    assert "&lt;script&gt;" in detail.text
    assert payload not in client.get("/patients").text
    assert any(patient["full_name"] == payload for patient in client.get("/api/patients").json())


def test_booking_error_keeps_selected_patient(client: TestClient) -> None:
    client.post("/appointments", data={"slot_id": 1, "patient_id": 1})
    response = client.post("/appointments", data={"slot_id": 2, "patient_id": 1})
    assert response.status_code == 409
    assert "пересекающееся время" in response.text
    assert '<option value="1" selected>' in response.text
    assert client.post("/appointments", data={"slot_id": 2, "patient_id": ""}).status_code == 422


def test_complete_and_escape_note(client: TestClient, past_appointment: int) -> None:
    path = f"/appointments/{past_appointment}"
    assert 'name="note"' in client.get(path).text
    assert client.post(path + "/complete", data={"note": " "}).status_code == 422
    note = "<b>Учебная заметка</b>\nВторая строка"
    response = client.post(path + "/complete", data={"note": note}, follow_redirects=False)
    assert response.status_code == 303
    for target in (path, "/patients/1"):
        text = client.get(target).text
        assert "&lt;b&gt;Учебная заметка&lt;/b&gt;" in text
        assert note not in text
    assert client.post(path + "/cancel").status_code == 409


@pytest.mark.parametrize(
    "path,status",
    [
        ("/patients/new", 200),
        ("/patients/999", 404),
        ("/appointments/999", 404),
        ("/appointments/new?slot_id=999", 404),
        ("/unknown", 404),
        ("/?clinic_id=999", 404),
        ("/?date=bad", 422),
        ("/patients/9223372036854775808", 422),
    ],
)
def test_pages(client: TestClient, path: str, status: int) -> None:
    response = client.get(path)
    assert response.status_code == status
    assert '<html lang="ru">' in response.text


def test_cross_site_posts_rejected(client: TestClient) -> None:
    for path, kwargs in (
        ("/patients", {"data": {"full_name": "Иван", "birth_date": "2000-01-01"}}),
        ("/api/appointments", {"json": {"slot_id": 1, "patient_id": 1}}),
    ):
        response = client.post(path, headers={"Origin": "https://other.example"}, **kwargs)
        assert response.status_code == 403
    assert len(client.get("/api/patients").json()) == 2
    assert client.get("/api/appointments").json() == []


def test_same_origin_post_and_untrusted_host(client: TestClient) -> None:
    response = client.post(
        "/api/appointments",
        json={"slot_id": 1, "patient_id": 1},
        headers={"Origin": "http://127.0.0.1"},
    )
    assert response.status_code == 201
    assert client.get("/", headers={"Host": "other.example"}).status_code == 400


def test_styles_are_local(client: TestClient) -> None:
    response = client.get("/static/styles.css")
    assert response.status_code == 200
    assert "--accent:" in response.text
    text = client.get("/").text
    assert "<script" not in text
