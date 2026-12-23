"""Полный путь через запущенный HTTP-сервер с отдельной демонстрационной БД."""

from datetime import datetime, timedelta, timezone

from playwright.sync_api import Playwright

MSK = timezone(timedelta(hours=3))


def test_departments_api(server: str, playwright: Playwright) -> None:
    api = playwright.request.new_context(base_url=server)
    try:
        day = (datetime.now(MSK).date() + timedelta(days=1)).isoformat()
        hours = {"opens_at": "09:00", "closes_at": "11:00"}
        assert api.put("/api/clinics/1/hours", data=hours).status == 200
        assert api.get("/api/clinics/1/hours").json() == hours
        dep = api.post("/api/departments", data={"clinic_id": 1, "name": "Консультации"})
        assert dep.status == 201
        url = dep.headers["location"]
        assert dep.json() in api.get("/api/departments?clinic_id=1").json()
        specialties = ["Терапия", "Кардиология"]
        rooms = []
        for name in ["201", "202"]:
            res = api.post(url + "/rooms", data={"name": name, "specialties": specialties})
            assert res.status == 201
            rooms.append(res.headers["location"])
        schedule = f"/api/slots?clinic_id=1&date={day}"
        slots = api.get(schedule).json()

        def choose(doctor, hour, minute=0):
            return next(
                s["id"]
                for s in slots
                if s["doctor_id"] == doctor
                and datetime.fromisoformat(s["starts_at"]).astimezone(MSK).strftime("%H:%M")
                == f"{hour:02}:{minute:02}"
            )

        def assign(index, doctor, ids):
            return api.post(
                rooms[index] + "/assignments",
                data={"doctor_id": doctor, "date": day, "slot_ids": ids},
            )

        ids = [choose(1, 9), choose(1, 9, 30)]
        assert assign(0, 1, ids).status == 201
        detail = api.get(url).json()
        cabinet, empty = detail["rooms"]
        assert cabinet["name"] == "201" and cabinet["specialties"] == specialties
        assert empty["doctors"] == []
        (doctor,) = cabinet["doctors"]
        assert doctor["id"] == 1 and [s["slot_id"] for s in doctor["slots"]] == ids
        print(
            f"{day} · {detail['clinic_name']} · {detail['name']} · кабинет {cabinet['name']} · {doctor['full_name']} · 09:00–10:00 МСК"
        )
        for index, doctor_id, slot, code in [
            (1, 1, ids[0], "doctor_overlap"),
            (0, 2, choose(2, 9), "room_overlap"),
            (1, 1, choose(1, 10), "doctor_multiple_rooms_per_day"),
            (0, 1, choose(1, 14), "outside_clinic_hours"),
        ]:
            response = assign(index, doctor_id, [slot])
            assert response.status == 409 and response.json()["code"] == code
            assert api.get(url).json() == detail
            assert api.get(schedule).json() == slots
            print(f"409 {code} · {response.json()['detail']} Данные не изменились.")
    finally:
        api.dispose()
