import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from itertools import combinations
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.errors import ScheduleConflictError
from app.main import create_app
from app.models import LOCAL_TIMEZONE, AppointmentCreate, ScheduleCreate, local_today
from app.repository import ClinicRepository, timestamp


def future_day(days: int = 3) -> date:
    return local_today() + timedelta(days=days)


def schedule_data(day: date, **overrides: str) -> dict[str, str]:
    data = {
        "clinic_id": "1",
        "doctor_id": "1",
        "date": day.isoformat(),
        "start_time": "09:00",
        "end_time": "11:00",
        "break_start": "",
        "break_end": "",
    }
    data.update(overrides)
    return data


def local_times(repository: ClinicRepository, day: date, doctor_id: int = 1) -> list[str]:
    return [
        slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
        for slot in repository.list_slots(1, day)
        if slot.doctor_id == doctor_id
    ]


def insert_slot(
    repository: ClinicRepository, doctor_id: int, start: datetime, duration: int = 30
) -> None:
    with repository._connect() as connection:
        connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
            (doctor_id, timestamp(start), timestamp(start + timedelta(minutes=duration))),
        )


def test_manage_page_has_form_choice_and_return_link(client: TestClient) -> None:
    day = future_day()
    schedule_page = client.get("/", params={"clinic_id": 1, "date": day.isoformat()})
    assert schedule_page.status_code == 200
    assert f'href="/schedule/manage?clinic_id=1&amp;date={day.isoformat()}"' in schedule_page.text
    assert "Управление расписанием" in schedule_page.text

    response = client.get("/schedule/manage", params={"clinic_id": 1, "date": day.isoformat()})
    assert response.status_code == 200
    assert "novalidate" in response.text
    assert "← К расписанию поликлиники" in response.text
    assert 'action="/schedule/manage" method="get"' in response.text
    for field in (
        "clinic_id",
        "doctor_id",
        "date",
        "start_time",
        "end_time",
        "break_start",
        "break_end",
    ):
        assert f'name="{field}"' in response.text
    assert "Соколова Анна Сергеевна" in response.text
    assert "Орлов Иван Петрович" in response.text
    assert "Белов Игорь Олегович" not in response.text
    assert 'step="1800"' not in response.text
    assert 'min="' not in response.text
    assert "<script" not in response.text

    other_clinic = client.get("/schedule/manage", params={"clinic_id": 2, "date": day.isoformat()})
    assert "Белов Игорь Олегович" in other_clinic.text
    assert "Соколова Анна Сергеевна" not in other_clinic.text
    assert f'name="date" type="date" value="{day.isoformat()}"' in other_clinic.text


def test_manage_page_defaults_to_first_clinic_and_tomorrow(client: TestClient) -> None:
    response = client.get("/schedule/manage")
    assert response.status_code == 200
    assert '<option value="1" selected>' in response.text
    tomorrow = (local_today() + timedelta(days=1)).isoformat()
    assert f'name="date" type="date" value="{tomorrow}"' in response.text


def test_create_schedule_without_break_and_book_slot(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day()
    response = client.post("/schedule/manage", data=schedule_data(day), follow_redirects=False)
    assert response.status_code == 303
    location = f"/?clinic_id=1&date={day.isoformat()}&notice=schedule_added&created=4"
    assert response.headers["location"] == location

    page = client.get(location)
    assert "Расписание добавлено. Создано слотов: 4." in page.text
    assert local_times(repository, day) == ["09:00", "09:30", "10:00", "10:30"]

    slots = [slot for slot in repository.list_slots(1, day) if slot.doctor_id == 1]
    expected = [
        datetime.combine(day, time(9, 0), LOCAL_TIMEZONE) + timedelta(minutes=30 * index)
        for index in range(4)
    ]
    assert [slot.starts_at for slot in slots] == [start.astimezone(UTC) for start in expected]
    assert slots[0].starts_at.strftime("%H:%M") == "06:00"
    assert all(slot.is_available for slot in slots)

    api_slots = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    assert [
        datetime.fromisoformat(slot["starts_at"].replace("Z", "+00:00")) for slot in api_slots
    ] == [slot.starts_at for slot in slots]

    booking = client.post(
        "/api/appointments", json={"slot_id": api_slots[0]["id"], "patient_id": 1}
    )
    assert booking.status_code == 201
    assert "Соколова Анна Сергеевна" in client.get("/appointments").text
    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4


def test_break_excludes_slots(client: TestClient, repository: ClinicRepository) -> None:
    day = future_day(4)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, break_start="10:00", break_end="10:30"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("created=3")
    assert local_times(repository, day) == ["09:00", "09:30", "10:30"]


@pytest.mark.parametrize(
    ("break_start", "break_end"),
    [("12:00", "12:30"), ("09:00", "09:30"), ("10:30", "11:00")],
)
def test_break_must_be_strictly_inside_work_interval(
    client: TestClient,
    repository: ClinicRepository,
    break_start: str,
    break_end: str,
) -> None:
    day = future_day(5)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, break_start=break_start, break_end=break_end),
    )
    assert response.status_code == 422
    assert "Перерыв должен находиться строго внутри рабочего интервала" in response.text
    assert f'value="{break_start}"' in response.text
    assert f'value="{break_end}"' in response.text
    assert local_times(repository, day) == []


@pytest.mark.parametrize(
    ("start_time", "end_time", "message"),
    [
        (
            "09:00",
            "10:15",
            "Рабочий интервал должен начинаться и заканчиваться в :00 или :30.",
        ),
        ("09:00:15", "10:00", "Укажите время в формате ЧЧ:ММ."),
        (
            "23:30",
            "00:00",
            "Окончание рабочего интервала должно быть позже начала.",
        ),
        (
            "09:00",
            "24:00",
            "Рабочий интервал должен начинаться и заканчиваться в :00 или :30.",
        ),
    ],
)
def test_work_interval_errors_are_shown(
    client: TestClient,
    repository: ClinicRepository,
    start_time: str,
    end_time: str,
    message: str,
) -> None:
    day = future_day(6)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time=start_time, end_time=end_time),
    )
    assert response.status_code == 422
    assert message in response.text
    assert f'value="{start_time}"' in response.text
    assert f'value="{end_time}"' in response.text
    assert "alert-error" in response.text
    assert local_times(repository, day) == []


def test_time_with_zero_seconds_is_normalized(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(7)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="09:00:00", end_time="10:00:00"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("created=2")
    assert local_times(repository, day) == ["09:00", "09:30"]


def test_overlap_adjacent_and_other_doctor(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(8)
    first = client.post(
        "/schedule/manage", data=schedule_data(day, end_time="10:00"), follow_redirects=False
    )
    assert first.status_code == 303

    existing = [slot for slot in repository.list_slots(1, day) if slot.doctor_id == 1]
    assert len(existing) == 2
    with repository._connect() as connection:
        before = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots ORDER BY id"
            ).fetchall()
        ]

    duplicate = client.post("/schedule/manage", data=schedule_data(day, end_time="10:00"))
    assert duplicate.status_code == 409
    assert (
        "У врача уже есть расписание на это время: 09:00–09:30, 09:30–10:00. "
        "Выберите другой интервал."
    ) in duplicate.text
    assert duplicate.text.index("09:00–09:30") < duplicate.text.index("09:30–10:00")
    assert '<option value="1" selected>Соколова Анна Сергеевна' in duplicate.text
    assert 'value="09:00"' in duplicate.text
    assert 'value="10:00"' in duplicate.text
    assert local_times(repository, day) == ["09:00", "09:30"]

    adjacent = client.post(
        "/schedule/manage", data=schedule_data(day, start_time="10:00"), follow_redirects=False
    )
    assert adjacent.status_code == 303
    assert local_times(repository, day) == ["09:00", "09:30", "10:00", "10:30"]

    other = client.post(
        "/schedule/manage",
        data=schedule_data(day, doctor_id="2", end_time="10:00"),
        follow_redirects=False,
    )
    assert other.status_code == 303
    assert local_times(repository, day, doctor_id=2) == ["09:00", "09:30"]

    with repository._connect() as connection:
        after = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots WHERE id <= ? ORDER BY id",
                (len(before),),
            ).fetchall()
        ]
    assert after == before


def test_break_time_is_part_of_overlap_check(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(9)
    insert_slot(repository, 1, datetime.combine(day, time(10, 0), LOCAL_TIMEZONE))
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, break_start="10:00", break_end="10:30"),
    )
    assert response.status_code == 409
    assert "10:00–10:30" in response.text
    assert local_times(repository, day) == ["10:00"]


def test_conflict_message_formats_interval_crossing_midnight(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(28)
    start = datetime.combine(day, time(23, 0), LOCAL_TIMEZONE)
    insert_slot(repository, 1, start, duration=90)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="23:00", end_time="23:30"),
    )
    next_day = day + timedelta(days=1)
    assert response.status_code == 409
    assert f"{day:%d.%m} 23:00–{next_day:%d.%m} 00:30" in response.text


def test_conflict_list_is_limited_to_eight(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(10)
    response = client.post(
        "/schedule/manage", data=schedule_data(day, end_time="13:30"), follow_redirects=False
    )
    assert response.status_code == 303
    assert len(local_times(repository, day)) == 9

    duplicate = client.post("/schedule/manage", data=schedule_data(day, end_time="13:30"))
    assert duplicate.status_code == 409
    assert "и ещё 1" in duplicate.text
    assert duplicate.text.count("–") == 8


def test_conflict_rolls_back_all_new_slots(
    repository: ClinicRepository,
) -> None:
    day = future_day(11)
    insert_slot(repository, 1, datetime.combine(day, time(10, 0), LOCAL_TIMEZONE))
    data = ScheduleCreate.model_validate(schedule_data(day))
    with pytest.raises(ScheduleConflictError):
        repository.create_schedule(data)
    assert local_times(repository, day) == ["10:00"]


def test_today_rules_use_frozen_current_time(
    client: TestClient, repository: ClinicRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen = datetime(2026, 6, 1, 7, 30, tzinfo=UTC)
    monkeypatch.setattr("app.models.now_utc", lambda: frozen)
    day = frozen.astimezone(LOCAL_TIMEZONE).date()

    for start_time in ("10:30", "10:00"):
        response = client.post(
            "/schedule/manage",
            data=schedule_data(day, start_time=start_time, end_time="11:00"),
        )
        assert response.status_code == 422
        assert "должно быть позже текущего времени" in response.text
    assert local_times(repository, day) == []

    past = day - timedelta(days=1)
    late = client.post("/schedule/manage", data=schedule_data(past))
    assert late.status_code == 422
    assert "Дата не может быть в прошлом." in late.text

    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="11:00", end_time="12:00"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("created=2")
    assert local_times(repository, day) == ["11:00", "11:30"]
    created_slots = [slot for slot in repository.list_slots(1, day) if slot.doctor_id == 1]
    assert all(slot.is_available for slot in created_slots)


def test_notice_uses_a_whitelist(client: TestClient) -> None:
    day = future_day(12)
    params = {"clinic_id": 1, "date": day.isoformat(), "notice": "schedule_added"}
    assert (
        "Расписание добавлено. Создано слотов: 4."
        in client.get("/", params={**params, "created": "4"}).text
    )
    for created in ("0", "-1", "abc"):
        text = client.get("/", params={**params, "created": created}).text
        assert "Расписание добавлено." in text
        assert "Создано слотов" not in text
    text = client.get("/", params={**params, "created": "9999999"}).text
    assert "Расписание добавлено. Создано слотов: 9999999." in text
    text = client.get("/", params={**params, "created": "9" * 5000}).text
    assert "Расписание добавлено." in text
    assert "Создано слотов" not in text
    text = client.get("/", params={**params, "created": "<script>alert(1)</script>"}).text
    assert "Расписание добавлено." in text
    assert "<script>alert(1)</script>" not in text

    ignored = client.get(
        "/", params={"clinic_id": 1, "date": day.isoformat(), "notice": "<script>alert(1)</script>"}
    )
    assert ignored.status_code == 200
    assert "Расписание добавлено" not in ignored.text
    assert "<script>alert(1)</script>" not in ignored.text


def test_post_404_and_cross_clinic_doctor(client: TestClient, repository: ClinicRepository) -> None:
    day = future_day(13)
    missing_clinic = client.post("/schedule/manage", data=schedule_data(day, clinic_id="999"))
    assert missing_clinic.status_code == 404
    assert "Поликлиника не найдена." in missing_clinic.text
    assert 'action="/schedule/manage" method="post"' in missing_clinic.text
    assert 'name="date" type="date" value="' + day.isoformat() in missing_clinic.text
    assert "Соколова Анна Сергеевна" not in missing_clinic.text

    missing_doctor = client.post("/schedule/manage", data=schedule_data(day, doctor_id="999"))
    assert missing_doctor.status_code == 404
    assert "Врач не найден." in missing_doctor.text
    assert "Соколова Анна Сергеевна" in missing_doctor.text

    wrong_clinic = client.post("/schedule/manage", data=schedule_data(day, doctor_id="3"))
    assert wrong_clinic.status_code == 422
    assert "Выберите врача из выбранной поликлиники." in wrong_clinic.text
    assert "Соколова Анна Сергеевна" in wrong_clinic.text
    assert "Белов Игорь Олегович" not in wrong_clinic.text
    assert local_times(repository, day) == []


def test_validation_errors_are_html_and_values_are_kept(client: TestClient) -> None:
    day = future_day(14)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(
            day,
            clinic_id="abc",
            start_time="09:15",
            break_start="10:00",
            break_end="",
        ),
    )
    assert response.status_code == 422
    assert 'action="/schedule/manage" method="post"' in response.text
    assert "Проверьте адрес, дату и номера записей" not in response.text
    assert "Выберите поликлинику." in response.text
    assert "Рабочий интервал должен начинаться и заканчиваться" in response.text
    assert "Укажите и начало, и окончание перерыва" in response.text
    assert f'value="{day.isoformat()}"' in response.text
    assert 'value="09:15"' in response.text
    assert 'value="10:00"' in response.text
    assert response.text.count('aria-invalid="true"') >= 3

    missing = client.post("/schedule/manage", data={})
    assert missing.status_code == 422
    assert 'action="/schedule/manage" method="post"' in missing.text
    assert "Выберите поликлинику." in missing.text
    assert "Проверьте адрес, дату и номера записей" not in missing.text

    null_character = client.post(
        "/schedule/manage", data=schedule_data(day, start_time="09:00\x00")
    )
    assert null_character.status_code == 422
    assert "Укажите время в формате ЧЧ:ММ." in null_character.text


def test_past_date_and_browser_errors_are_independent(client: TestClient) -> None:
    day = local_today() - timedelta(days=1)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(
            day,
            start_time="09:15",
            break_start="10:00",
            break_end="",
        ),
    )
    assert response.status_code == 422
    assert "Дата не может быть в прошлом." in response.text
    assert "Рабочий интервал должен начинаться и заканчиваться" in response.text
    assert "Укажите и начало, и окончание перерыва" in response.text
    assert 'aria-invalid="true" aria-describedby="date-error"' in response.text
    assert 'aria-invalid="true" aria-describedby="start_time-error"' in response.text
    assert 'aria-invalid="true" aria-describedby="break_end-error"' in response.text


def test_xss_and_cross_site_post_are_blocked(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(15)
    payload = "<script>alert(1)</script>"
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time=payload, end_time="11:00"),
    )
    assert response.status_code == 422
    assert payload not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text

    cross_site = client.post(
        "/schedule/manage",
        data=schedule_data(day),
        headers={"Origin": "https://other.example"},
    )
    assert cross_site.status_code == 403
    assert local_times(repository, day) == []

    same_site = client.post(
        "/schedule/manage",
        data=schedule_data(day),
        headers={"Origin": "http://127.0.0.1"},
        follow_redirects=False,
    )
    assert same_site.status_code == 303
    assert local_times(repository, day) == ["09:00", "09:30", "10:00", "10:30"]


def test_get_errors_for_manage_page(client: TestClient) -> None:
    assert client.get("/schedule/manage", params={"clinic_id": "abc"}).status_code == 422
    assert client.get("/schedule/manage", params={"clinic_id": 999}).status_code == 404
    assert client.get("/schedule/manage", params={"clinic_id": "9" * 5000}).status_code == 422
    assert client.get("/schedule/manage", params={"date": "bad"}).status_code == 422


def test_full_day_interval_creates_47_slots(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(19)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="00:00", end_time="23:30"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("created=47")
    times = local_times(repository, day)
    assert len(times) == 47
    assert times[0] == "00:00"
    assert times[-1] == "23:00"


def test_night_slots_use_moscow_day_and_overlap_across_utc_date(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(16)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="00:30", end_time="01:30"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert local_times(repository, day) == ["00:30", "01:00"]

    slots = [slot for slot in repository.list_slots(1, day) if slot.doctor_id == 1]
    assert slots[0].starts_at.date() == day - timedelta(days=1)
    assert slots[0].starts_at.strftime("%H:%M") == "21:30"

    overlap = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="01:00", end_time="02:00"),
    )
    assert overlap.status_code == 409
    assert "01:00–01:30" in overlap.text


def test_existing_slots_and_appointments_are_preserved(
    client: TestClient, repository: ClinicRepository
) -> None:
    slot = repository.get_slot(1)
    repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    appointment = repository.list_appointments()[0]
    with repository._connect() as connection:
        before = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots ORDER BY id"
            ).fetchall()
        ]

    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    conflict = client.post("/schedule/manage", data=schedule_data(day))
    assert conflict.status_code == 409

    with repository._connect() as connection:
        after = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots ORDER BY id"
            ).fetchall()
        ]
    assert after == before
    assert repository.get_appointment(appointment.id) == appointment


def test_empty_database_and_clinic_without_doctors(tmp_path: Path) -> None:
    repository = ClinicRepository(tmp_path / "empty.sqlite3")
    repository.initialize()
    with TestClient(create_app(repository.database_path), base_url="http://127.0.0.1") as client:
        page = client.get("/schedule/manage")
        assert page.status_code == 200
        assert "Расписание пока не подготовлено" in page.text
        assert 'action="/schedule/manage" method="post"' not in page.text
        home = client.get("/")
        assert home.status_code == 200
        assert "Расписание пока не подготовлено" in home.text

        with repository._connect() as connection:
            connection.execute(
                "INSERT INTO clinics (id,name,address) VALUES (1, 'Поликлиника без врачей', 'ул. Пустая, д. 1')"
            )
        page = client.get("/schedule/manage")
        assert page.status_code == 200
        assert "В этой поликлинике пока нет врачей" in page.text
        assert 'action="/schedule/manage" method="post"' not in page.text


def test_concurrent_schedule_creation(repository: ClinicRepository) -> None:
    day = future_day(17)
    data = ScheduleCreate.model_validate(schedule_data(day, end_time="10:00"))
    barrier = Barrier(2)

    def create() -> int | str:
        barrier.wait(timeout=5)
        try:
            return repository.create_schedule(data)
        except ScheduleConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sum(isinstance(result, int) for result in results) == 1
    assert results.count("conflict") == 1

    slots = [slot for slot in repository.list_slots(1, day) if slot.doctor_id == 1]
    assert len(slots) == 2
    for first, second in combinations(slots, 2):
        assert first.ends_at <= second.starts_at or second.ends_at <= first.starts_at


def test_database_rejects_duplicate_slot_as_safety_net(repository: ClinicRepository) -> None:
    day = future_day(18)
    start = datetime.combine(day, time(9, 0), LOCAL_TIMEZONE)
    insert_slot(repository, 1, start)
    with pytest.raises(sqlite3.IntegrityError), repository._connect() as connection:
        connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (1, ?, ?)",
            (timestamp(start), timestamp(start + timedelta(minutes=30))),
        )


@pytest.mark.parametrize(
    ("break_start", "break_end", "message"),
    [
        (
            "10:00:15",
            "10:30",
            "Укажите время перерыва в формате ЧЧ:ММ.",
        ),
        (
            "10:15",
            "10:45",
            "Перерыв должен начинаться и заканчиваться в :00 или :30.",
        ),
        (
            "10:30",
            "10:30",
            "Окончание перерыва должно быть позже начала.",
        ),
        (
            "10:00",
            "",
            "Укажите и начало, и окончание перерыва или оставьте оба поля пустыми.",
        ),
    ],
)
def test_break_format_and_order_errors(
    client: TestClient,
    repository: ClinicRepository,
    break_start: str,
    break_end: str,
    message: str,
) -> None:
    day = future_day(20)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, break_start=break_start, break_end=break_end),
    )
    assert response.status_code == 422
    assert message in response.text
    assert local_times(repository, day) == []


def test_non_numeric_and_overflow_ids_and_dates(client: TestClient) -> None:
    day = future_day(21)
    cases = [
        ({"clinic_id": str(2**63)}, "Выберите поликлинику."),
        ({"clinic_id": "9" * 5000}, "Выберите поликлинику."),
        ({"doctor_id": "abc"}, "Выберите врача из выбранной поликлиники."),
        ({"doctor_id": str(2**63)}, "Выберите врача из выбранной поликлиники."),
        ({"doctor_id": "9" * 5000}, "Выберите врача из выбранной поликлиники."),
        ({"date": ""}, "Укажите дату."),
        ({"date": "2026-02-31"}, "Укажите корректную дату."),
    ]
    for overrides, message in cases:
        response = client.post("/schedule/manage", data=schedule_data(day, **overrides))
        assert response.status_code == 422
        assert message in response.text
        assert 'action="/schedule/manage" method="post"' in response.text


def test_validation_precedes_missing_entities(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(22)
    missing_clinic = client.post(
        "/schedule/manage",
        data=schedule_data(day, clinic_id="999", start_time="09:15"),
    )
    assert missing_clinic.status_code == 422
    assert "Рабочий интервал должен начинаться и заканчиваться" in missing_clinic.text
    assert "Поликлиника не найдена." not in missing_clinic.text

    missing_doctor = client.post(
        "/schedule/manage",
        data=schedule_data(day, doctor_id="999", start_time="09:15"),
    )
    assert missing_doctor.status_code == 422
    assert "Рабочий интервал должен начинаться и заканчиваться" in missing_doctor.text
    assert "Врач не найден." not in missing_doctor.text
    assert local_times(repository, day) == []


def test_get_overflow_clinic_id_is_html_422(client: TestClient) -> None:
    response = client.get("/schedule/manage", params={"clinic_id": str(2**63)})
    assert response.status_code == 422
    assert "Проверьте адрес, дату и номера записей" in response.text
    assert '{"detail"' not in response.text


def test_database_lock_is_reported_as_409(
    client: TestClient,
    repository: ClinicRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = future_day(23)
    lock = sqlite3.connect(repository.database_path, timeout=1)
    lock.execute("BEGIN IMMEDIATE")
    real_connect = sqlite3.connect

    def fast_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        kwargs["timeout"] = 0.1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fast_connect)
    try:
        response = client.post("/schedule/manage", data=schedule_data(day, end_time="10:00"))
    finally:
        lock.rollback()
        lock.close()

    assert response.status_code == 409
    assert "Не удалось добавить расписание из-за одновременного изменения." in response.text
    assert 'action="/schedule/manage" method="post"' in response.text
    assert local_times(repository, day) == []


def test_exclusive_database_lock_still_renders_409_form(
    client: TestClient,
    repository: ClinicRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = future_day(27)
    lock = sqlite3.connect(repository.database_path, timeout=1)
    lock.execute("BEGIN EXCLUSIVE")
    real_connect = sqlite3.connect

    def fast_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        kwargs["timeout"] = 0.1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fast_connect)
    try:
        response = client.post("/schedule/manage", data=schedule_data(day, end_time="10:00"))
    finally:
        lock.rollback()
        lock.close()

    assert response.status_code == 409
    assert "Не удалось добавить расписание из-за одновременного изменения." in response.text
    assert 'action="/schedule/manage" method="post"' in response.text
    assert local_times(repository, day) == []


def test_integrity_error_is_reported_as_409(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(24)
    start = timestamp(datetime.combine(day, time(9, 0), LOCAL_TIMEZONE))
    with repository._connect() as connection:
        connection.execute(
            f"""
            CREATE TRIGGER fail_slot_insert BEFORE INSERT ON slots
            WHEN NEW.starts_at = '{start}'
            BEGIN SELECT RAISE(ABORT, 'forced integrity error'); END;
            """
        )
    try:
        response = client.post("/schedule/manage", data=schedule_data(day, end_time="10:00"))
    finally:
        with repository._connect() as connection:
            connection.execute("DROP TRIGGER fail_slot_insert")

    assert response.status_code == 409
    assert "Не удалось добавить расписание из-за одновременного изменения." in response.text
    assert local_times(repository, day) == []


def test_integrity_error_rolls_back_partial_batch(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(29)
    second_start = timestamp(datetime.combine(day, time(9, 30), LOCAL_TIMEZONE))
    with repository._connect() as connection:
        connection.execute(
            f"""
            CREATE TRIGGER fail_second_slot_insert BEFORE INSERT ON slots
            WHEN NEW.starts_at = '{second_start}'
            BEGIN SELECT RAISE(ABORT, 'forced integrity error'); END;
            """
        )
    try:
        response = client.post("/schedule/manage", data=schedule_data(day, end_time="10:00"))
    finally:
        with repository._connect() as connection:
            connection.execute("DROP TRIGGER fail_second_slot_insert")

    assert response.status_code == 409
    assert local_times(repository, day) == []


def test_existing_data_preserved_across_success_and_errors(
    client: TestClient, repository: ClinicRepository
) -> None:
    repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    with repository._connect() as connection:
        before_slots = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots ORDER BY id"
            ).fetchall()
        ]
        before_appointments = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, slot_id, patient_id, status, note, created_at, completed_at "
                "FROM appointments ORDER BY id"
            ).fetchall()
        ]
    last_existing_slot = before_slots[-1][0]
    day = future_day(30)

    assert (
        client.post("/schedule/manage", data=schedule_data(day, start_time="09:15")).status_code
        == 422
    )
    assert (
        client.post("/schedule/manage", data=schedule_data(day, clinic_id="999")).status_code == 404
    )
    assert (
        client.post(
            "/schedule/manage",
            data=schedule_data(day, end_time="10:00"),
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post("/schedule/manage", data=schedule_data(day, end_time="10:00")).status_code
        == 409
    )

    with repository._connect() as connection:
        after_slots = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots WHERE id <= ? ORDER BY id",
                (last_existing_slot,),
            ).fetchall()
        ]
        after_appointments = [
            tuple(row)
            for row in connection.execute(
                "SELECT id, slot_id, patient_id, status, note, created_at, completed_at "
                "FROM appointments ORDER BY id"
            ).fetchall()
        ]
    assert after_slots == before_slots
    assert after_appointments == before_appointments


def test_past_slots_still_show_as_past(client: TestClient, repository: ClinicRepository) -> None:
    past_slot = repository.get_slot(5)
    day = past_slot.starts_at.astimezone(LOCAL_TIMEZONE).date().isoformat()
    response = client.get("/", params={"clinic_id": 1, "date": day})
    assert response.status_code == 200
    assert "Время прошло" in response.text


def test_created_schedule_survives_restart(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = future_day(25)
    response = client.post(
        "/schedule/manage", data=schedule_data(day, end_time="10:00"), follow_redirects=False
    )
    assert response.status_code == 303

    with TestClient(create_app(repository.database_path), base_url="http://127.0.0.1") as restarted:
        page = restarted.get("/", params={"clinic_id": 1, "date": day.isoformat()})
        assert page.status_code == 200
        assert "09:00" in page.text
        assert "09:30" in page.text
        api_slots = restarted.get(
            "/api/slots", params={"clinic_id": 1, "date": day.isoformat()}
        ).json()
        assert [slot["starts_at"] for slot in api_slots] == [
            f"{day.isoformat()}T06:00:00Z",
            f"{day.isoformat()}T06:30:00Z",
        ]


def test_single_slot_interval(client: TestClient, repository: ClinicRepository) -> None:
    day = future_day(26)
    response = client.post(
        "/schedule/manage",
        data=schedule_data(day, start_time="00:00", end_time="00:30"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("created=1")
    assert local_times(repository, day) == ["00:00"]
