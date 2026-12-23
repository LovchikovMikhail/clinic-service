"""Сценарии через HTTP. Данные врача и приёмов из временной БД фикстуры client."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.demo import populate_demo
from app.main import create_app
from app.models import LOCAL_TIMEZONE, local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository, timestamp

HOURS = "/api/clinics/1/hours"
DEPS = "/api/departments"


def hours(client, start="09:00", end="18:00"):
    return client.put(HOURS, json={"opens_at": start, "closes_at": end})


def department(client, name="Терапия", clinic=1):
    return client.post(DEPS, json={"clinic_id": clinic, "name": name})


def room(client, name="101", dep=1):
    return client.post(
        f"{DEPS}/{dep}/rooms", json={"name": name, "specialties": ["Терапия", "Кардиология"]}
    )


def assign(client, day, ids, target=1, doctor=1):
    return client.post(
        f"/api/rooms/{target}/assignments", json={"doctor_id": doctor, "date": day, "slot_ids": ids}
    )


def card(client, dep=1):
    response = client.get(f"{DEPS}/{dep}")
    assert response.status_code == 200
    return response.json()


def reject(client, code, *args):
    before = card(client)
    res = assign(client, *args)
    assert res.status_code == 409
    assert res.json()["code"] == code
    assert res.json()["detail"]
    assert card(client) == before


@pytest.fixture
def day(repository):
    base = repository.get_slot(1).starts_at
    # Слот 1 в 10:00 МСК, 2 в то же время у врача 2, 4 в 10:30 у врача 1.
    with repository._connect() as db:
        for i, doctor, minutes in [
            (7, 1, 120),
            (8, 1, 1440),
            (9, 2, 30),
            (10, 1, -120),
            (11, 1, 570),
            (12, 1, -150),
            (13, 1, 600),
            (14, 1, -600),
            (15, 1, 810),
            (16, 1, -135),
            (17, 1, 585),
            (18, 2, 15),
            (19, 1, 15),
        ]:
            start = base + timedelta(minutes=minutes)
            db.execute(
                "INSERT INTO slots VALUES (?,?,?,?)",
                (i, doctor, timestamp(start), timestamp(start + timedelta(minutes=30))),
            )
    return base.astimezone(LOCAL_TIMEZONE).date().isoformat()


@pytest.fixture
def ready(client, day):
    assert department(client).status_code == 201
    assert room(client).status_code == 201
    assert room(client, "102").status_code == 201
    return day


def test_S1_complete_path(client, day):
    assert hours(client).status_code == 200
    assert client.get(HOURS).json() == {"opens_at": "09:00", "closes_at": "18:00"}
    dep = department(client, " Терапия ")
    assert dep.status_code == 201 and dep.headers["location"] == DEPS + "/1"
    assert client.get(DEPS, params={"clinic_id": 1}).json() == [dep.json()]
    created = room(client)
    assert created.status_code == 201 and created.headers["location"] == "/api/rooms/1"
    url = f"/api/slots?clinic_id=1&date={day}"
    before = client.get(url).json()
    ids = [s["id"] for s in before if s["doctor_id"] == 1 and s["id"] in (1, 4)]
    assert ids == [1, 4]
    res = assign(client, day, ids)
    assert res.status_code == 201
    assert res.json()["assignment_id"] == ids[0]
    assert res.headers["location"] == f"/api/assignments/{ids[0]}"
    assert client.get(res.headers["location"]).json() == res.json()
    detail = card(client)
    assert detail["clinic_working_hours"] == client.get(HOURS).json()
    cabinet = detail["rooms"][0]
    assert cabinet["name"] == "101" and cabinet["specialties"] == ["Терапия", "Кардиология"]
    (doctor,) = cabinet["doctors"]
    assert doctor["id"] == 1 and doctor["full_name"] == "Соколова Анна Сергеевна"
    assert [s["slot_id"] for s in doctor["slots"]] == ids
    assert doctor["slots"] == res.json()["slots"]
    assert client.get(url).json() == before


def test_S2_list(client):
    assert client.get(DEPS + "?clinic_id=1").json() == []
    assert department(client).status_code == 201
    assert client.get(DEPS + "?clinic_id=2").json() == []
    assert client.get(DEPS + "?clinic_id=99").status_code == 404
    assert client.get(DEPS).status_code == 422


def test_S3_names(client):
    for name in [" ", "a" * 121, "x\0y"]:
        assert department(client, name).status_code == 422
    assert department(client).status_code == 201
    assert department(client, " Терапия ").status_code == 409
    assert department(client, clinic=2).status_code == 201


def test_S4_specialties(client):
    assert department(client).status_code == 201
    for specs in [[], [" "], ["a", " a "], ["x\0"], ["a" * 121]]:
        assert (
            client.post(DEPS + "/1/rooms", json={"name": "101", "specialties": specs}).status_code
            == 422
        )
    assert not card(client)["rooms"]
    assert room(client).status_code == 201
    assert room(client).status_code == 409
    assert room(client, dep=99).status_code == 404
    assert department(client, "Другое").status_code == 201
    assert room(client, dep=2).status_code == 201


def test_S5_grouping(client, ready):
    first = assign(client, ready, [1])
    assert first.status_code == 201
    second = assign(client, ready, [7, 4])
    assert second.status_code == 201
    assert client.get(first.headers["location"]).json() == first.json()
    assert client.get(second.headers["location"]).json() == second.json()
    assert client.get("/api/assignments/7").json()["code"] == "assignment_not_found"
    (doc,) = client.get("/api/rooms/1").json()["doctors"]
    assert [s["slot_id"] for s in doc["slots"]] == [1, 4, 7]


def test_S6_hours(client, ready):
    assert assign(client, ready, [10, 11]).status_code == 201
    for i in [12, 13]:
        reject(client, "outside_clinic_hours", ready, [i])


def test_S7_midnight(client, ready):
    assert hours(client, "00:00", "23:30").status_code == 200
    assert assign(client, ready, [14]).status_code == 201
    reject(client, "outside_clinic_hours", ready, [15])
    reject(client, "doctor_multiple_rooms_per_day", ready, [1], 2)
    assert assign(client, "2000-01-01", [14]).status_code == 422


def test_S8_partial_overlap(client, ready):
    assert assign(client, ready, [1]).status_code == 201
    reject(client, "doctor_overlap", ready, [19], 2)


def test_S10_priority(client, ready):
    assert assign(client, ready, [1]).status_code == 201
    reject(client, "doctor_overlap", ready, [1], 2)


def test_S9_same_day(client, ready):
    assert assign(client, ready, [1]).status_code == 201
    reject(client, "doctor_multiple_rooms_per_day", ready, [7], 2)
    assert assign(client, ready, [7]).status_code == 201


@pytest.mark.parametrize("separate", [False, True])
def test_S11_busy_room(client, ready, separate):
    assert assign(client, ready, [1]).status_code == 201
    reject(client, "room_overlap", ready, [2], 1, 2)
    reject(client, "room_overlap", ready, [18], 1, 2)
    assert (
        assign(client, ready, [2] if separate else [9], 2 if separate else 1, 2).status_code == 201
    )


def test_S12_invalid(client, ready):
    assert assign(client, ready, [1]).status_code == 201
    reject(client, "slot_already_assigned", ready, [1])
    before = card(client)
    for ids, target, doctor, status in [
        ([99], 1, 1, 404),
        ([1], 99, 1, 404),
        ([1], 1, 99, 404),
        ([3], 1, 3, 422),
        ([2], 1, 1, 422),
        ([8], 1, 1, 422),
        ([], 1, 1, 422),
        ([4, 4], 1, 1, 422),
    ]:
        assert assign(client, ready, ids, target, doctor).status_code == status
        assert card(client) == before


def test_S13_rollback(client, ready):
    assert assign(client, ready, [9], 1, 2).status_code == 201
    reject(client, "room_overlap", ready, [1, 4])
    assert assign(client, ready, [1, 4], 2).status_code == 201


@pytest.mark.parametrize(
    "second,code",
    [
        (([2], 1, 2), "room_overlap"),
        (([1], 2, 1), "doctor_overlap"),
        (([7], 2, 1), "doctor_multiple_rooms_per_day"),
    ],
)
def test_S14_parallel(client, ready, second, code):
    barrier = Barrier(2)

    def send(args):
        barrier.wait(timeout=5)
        return assign(client, ready, *args)

    with ThreadPoolExecutor(max_workers=2) as pool:
        ok, err = sorted(pool.map(send, [([1], 1, 1), second]), key=lambda r: r.status_code)
    assert ok.status_code == 201 and err.status_code == 409 and err.json()["code"] == code
    assert sum(len(d["slots"]) for r in card(client)["rooms"] for d in r["doctors"]) == 1


def test_S15_empty(client):
    assert client.get(DEPS + "/1").status_code == 404
    assert department(client).status_code == 201
    assert not card(client)["rooms"]
    assert room(client).status_code == 201
    assert not card(client)["rooms"][0]["doctors"]


@pytest.mark.parametrize("version", [1, 2])
def test_S16_migrate(tmp_path, version):
    repo = ClinicRepository(tmp_path / "old.sqlite")
    today = local_today()
    with repo._connect() as db:
        db.executescript(SCHEMA)
        if version == 2:
            db.execute(SCHEDULE_INTERVALS_SCHEMA)
        db.execute(f"PRAGMA user_version={version}")
        populate_demo(db, today=today)
    before = repo.list_appointments()
    with TestClient(create_app(repo.database_path, demo=True), base_url="http://127.0.0.1") as api:
        assert api.get(DEPS + "?clinic_id=1").json() == []
        assert api.get(HOURS).json() == {"opens_at": "08:00", "closes_at": "20:00"}
        assert department(api).status_code == 201
        assert room(api).status_code == 201
        slot = api.get(f"/api/slots?clinic_id=1&date={today}").json()[0]
        assert assign(api, str(today), [slot["id"]], 1, slot["doctor_id"]).status_code == 201
        saved = card(api)
    with TestClient(create_app(repo.database_path, demo=True), base_url="http://127.0.0.1") as api:
        assert card(api) == saved
    with repo._connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert repo.list_appointments() == before


def test_S18_batch_priority(client, ready):
    assert assign(client, ready, [1]).status_code == 201
    for ids in [[4, 1], [1, 4]]:
        reject(client, "doctor_overlap", ready, ids, 2)


def test_S19_next_day(client, ready):
    assert department(client, "Другое").status_code == 201
    assert room(client, dep=2).status_code == 201
    assert assign(client, ready, [1]).status_code == 201
    reject(client, "doctor_multiple_rooms_per_day", ready, [7], 3)
    assert not card(client, 2)["rooms"][0]["doctors"]
    tomorrow = (datetime.fromisoformat(ready) + timedelta(days=1)).date()
    assert assign(client, str(tomorrow), [8], 3).status_code == 201


def test_S20_booking(client, ready):
    booking = client.post("/api/appointments", json={"slot_id": 1, "patient_id": 1})
    url = booking.headers["location"]
    assert assign(client, ready, [1]).status_code == 201
    assert client.get(url).json() == booking.json()
    before = card(client)
    assert client.post(url + "/cancel").status_code == 200
    assert card(client) == before


def test_S21_partial(client, ready):
    for i in [16, 17]:
        reject(client, "outside_clinic_hours", ready, [i])


def test_S22_hours(client):
    assert hours(client).status_code == 200
    for start, end in [
        ("19:00", "09:00"),
        ("09:00", "09:00"),
        ("09:15", "20:00"),
        ("08:00", "24:00"),
    ]:
        result = hours(client, start, end)
        assert result.status_code == 422
        if start >= end:
            error = result.json()["detail"][0]
            assert error["type"] == "value_error"
            assert "Закрытие должно быть позже открытия." in error["msg"]
        assert client.get(HOURS).json() == {"opens_at": "09:00", "closes_at": "18:00"}


def test_S23_change(client, ready):
    assert assign(client, ready, [10]).status_code == 201
    before = card(client)
    res = hours(client)
    assert res.status_code == 409 and res.json()["code"] == "hours_conflict"
    assert (
        res.json()["detail"]
        == f"Слот 10 ({ready} 08:00–08:30) выходит за новые рабочие часы 09:00–18:00 (МСК)."
    )
    assert card(client) == before


def test_S17_html(client, day):
    def submit(url, **data):
        response = client.post(url, data=data, follow_redirects=False)
        assert response.status_code == 303
        return client.get(response.headers["location"]).text

    assert "Поликлиника №01" in client.get("/departments").text
    assert "&lt;script&gt;" in submit(
        "/departments", clinic_id=1, action="department", name="<script>"
    )
    url = "/departments/1"
    bad = client.post(url, data={"day": day, "name": "101", "specialties": "  "})
    assert bad.status_code == 422 and 'value="101"' in bad.text
    for name in ["101", "102"]:
        assert "Терапия" in submit(url, day=day, name=name, specialties="Терапия, Кардиология")
    data = {"day": day, "doctor_id": 1, "slot_ids": [1, 4], "room_id": 1}
    page = submit(url, **data)
    assert "10:00–10:30" in page and "<script>" not in page
    before = card(client)
    bad = client.post(url, data={**data, "room_id": 2})
    assert bad.status_code == 409 and "в другом кабинете" in bad.text
    assert card(client) == before


def concurrent_requests(first, second):
    barrier = Barrier(2)

    def send(action):
        barrier.wait(timeout=5)
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(send, [first, second]))


def test_S3_S4_unique_under_contention(client):
    def create():
        return department(client)

    ok, err = sorted(concurrent_requests(create, create), key=lambda r: r.status_code)
    assert ok.status_code == 201 and err.status_code == 409
    assert err.json()["code"] == "department_exists"
    assert client.get(DEPS + "?clinic_id=1").json() == [ok.json()]

    def make(profile):
        return client.post(DEPS + "/1/rooms", json={"name": "201", "specialties": [profile]})

    ok, err = sorted(
        concurrent_requests(lambda: make("Терапия"), lambda: make("Кардиология")),
        key=lambda r: r.status_code,
    )
    assert ok.status_code == 201 and err.status_code == 409
    assert err.json()["code"] == "room_exists"
    (cabinet,) = card(client)["rooms"]
    assert cabinet["specialties"] == ok.json()["specialties"]


def test_S23_concurrent_hours(client, ready):
    change, booking = concurrent_requests(
        lambda: hours(client), lambda: assign(client, ready, [10])
    )
    state = card(client)
    if change.status_code == 200:
        assert booking.status_code == 409 and booking.json()["code"] == "outside_clinic_hours"
        assert not state["rooms"][0]["doctors"]
        assert state["clinic_working_hours"]["opens_at"] == "09:00"
    else:
        assert booking.status_code == 201
        assert change.status_code == 409 and change.json()["code"] == "hours_conflict"
        assert state["rooms"][0]["doctors"][0]["slots"] == booking.json()["slots"]
        assert state["clinic_working_hours"]["opens_at"] == "08:00"


def test_S23_history(client, ready, repository):
    past = repository.get_slot(5).starts_at.astimezone(LOCAL_TIMEZONE).date()
    assert assign(client, str(past), [5]).status_code == 201
    before = card(client)
    response = hours(client, "11:00", "18:00")
    assert response.status_code == 409
    assert response.json()["code"] == "hours_conflict"
    assert str(past) in response.json()["detail"]
    assert card(client) == before


def test_S12_error_contract(client, ready):
    before = card(client)
    for ids, doctor, code, message in [
        ([1], 99, "doctor_not_found", "Врач не найден."),
        ([1, 99], 1, "slot_not_found", "Слот не найден."),
        ([2], 1, "slot_doctor_mismatch", "Слот принадлежит другому врачу."),
        ([8], 1, "slot_date_mismatch", "Дата слота по МСК не совпадает с выбранной датой."),
        ([3], 3, "doctor_clinic_mismatch", "Врач из другой поликлиники."),
    ]:
        response = assign(client, ready, ids, 1, doctor)
        if code.endswith("_not_found"):
            assert response.status_code == 404
            assert response.json() == {"code": code, "detail": message}
        else:
            assert response.status_code == 422
            (error,) = response.json()["detail"]
            assert (error["type"], error["msg"]) == (code, message)
        assert card(client) == before


def test_S16_previous_assignments(tmp_path):
    repo = ClinicRepository(tmp_path / "v3.sqlite")
    today = local_today()
    with repo._connect() as db:
        db.executescript(
            SCHEMA
            + SCHEDULE_INTERVALS_SCHEMA
            + """
            ALTER TABLE clinics ADD COLUMN opens_at TEXT DEFAULT '08:00';
            ALTER TABLE clinics ADD COLUMN closes_at TEXT DEFAULT '20:00';
            CREATE TABLE departments(id INTEGER PRIMARY KEY,clinic_id INTEGER REFERENCES clinics(id),name TEXT);
            CREATE TABLE rooms(id INTEGER PRIMARY KEY,department_id INTEGER REFERENCES departments(id),name TEXT);
            CREATE TABLE room_specialties(room_id INTEGER REFERENCES rooms(id),specialty TEXT);
            CREATE TABLE room_assignments(slot_id INTEGER PRIMARY KEY REFERENCES slots(id),
                room_id INTEGER NOT NULL REFERENCES rooms(id),created_at TEXT NOT NULL);
            PRAGMA user_version=3;
        """
        )
        populate_demo(db, today=today)
        db.execute("INSERT INTO departments VALUES (1,1,'Терапия')")
        db.execute("INSERT INTO rooms VALUES (1,1,'101')")
        db.execute("INSERT INTO room_specialties VALUES (1,'Терапия')")
        db.execute(
            "INSERT INTO room_assignments SELECT id,1,starts_at FROM slots WHERE id IN (1,2)"
        )
    for _ in range(2):
        with TestClient(
            create_app(repo.database_path, demo=True), base_url="http://127.0.0.1"
        ) as api:
            for i in [1, 2]:
                result = api.get(f"/api/assignments/{i}")
                assert result.status_code == 200
                assert result.json()["assignment_id"] == i
                assert [s["slot_id"] for s in result.json()["slots"]] == [i]
            assert len(card(api)["rooms"][0]["doctors"][0]["slots"]) == 2
