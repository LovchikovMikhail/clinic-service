"""Системные тесты управления расписанием врача."""

from datetime import date, datetime, timedelta, timezone

from playwright.sync_api import Page, expect

DOCTOR = "Соколова Анна Сергеевна"
DOCTOR_OPTION = f"{DOCTOR} · Терапевт"
OVERLAP_ERROR = "Рабочий интервал пересекается с расписанием врача."


def empty_schedule_day() -> str:
    """Демо-расписание заполнено только на 14 дней вперёд."""
    today = datetime.now(timezone(timedelta(hours=3))).date()
    return (today + timedelta(days=21)).isoformat()


def add_interval(
    page: Page,
    day: str,
    start: str,
    end: str,
    *,
    break_start: str = "",
    break_end: str = "",
) -> None:
    page.get_by_role("link", name="Управление расписанием").click()
    page.get_by_label("Врач").select_option(label=DOCTOR_OPTION)
    page.get_by_label("Дата").fill(day)
    page.get_by_label("Начало рабочего интервала").fill(start)
    page.get_by_label("Окончание рабочего интервала").fill(end)
    if break_start:
        page.get_by_label("Начало перерыва").fill(break_start)
    if break_end:
        page.get_by_label("Окончание перерыва").fill(break_end)
    page.get_by_role("button", name="Добавить расписание").click()


def expect_free_slots(page: Page, day: str, times: list[str]) -> None:
    expect(page.get_by_label("Дата приёма")).to_have_value(day)
    schedule = page.get_by_role("region", name="Поликлиника №01")
    slots = schedule.get_by_role("row").filter(has=page.get_by_role("cell"))
    expect(slots).to_have_count(len(times))
    for time in times:
        row = schedule.get_by_role("row", name=time)
        expect(row.get_by_role("cell", name=DOCTOR)).to_be_visible()
        expect(row.get_by_role("cell", name="Свободно")).to_be_visible()
        expect(row.get_by_role("link", name="Записать")).to_be_visible()


def expect_appointment(page: Page, day: str, patient: str, start: str, end: str) -> None:
    heading = f"{date.fromisoformat(day):%d.%m.%Y}, {start}"
    expect(page.get_by_role("heading", level=1)).to_have_text(heading)
    details = page.get_by_role("region", name="Информация о приёме")
    expect(details.get_by_role("link", name=patient)).to_be_visible()
    expect(details).to_contain_text(DOCTOR)
    expect(details).to_contain_text(f"{start} — {end} (МСК)")


def test_tc1_new_slots_allow_booking(server: str, page: Page) -> None:
    """TC-1. Позитивный. Запись пациента на новый слот.

    Предусловие и данные: в поликлинике №01 через 21 день нет расписания.
    Шаги: добавить Соколовой Анне Сергеевне интервал 09:00–11:00 без перерыва.
    Записать Белова Михаила Андреевича на 10:30 и подтвердить запись.
    Ожидаемый результат: доступны ровно четыре слота с началом в 09:00, 09:30, 10:00
    и 10:30. В карточке приёма указаны Белов, Соколова, выбранная дата и 10:30–11:00 МСК.
    Источник правила: задание 1, «Требования», пункты 1 и 2.
    """
    day = empty_schedule_day()
    page.goto("/")
    add_interval(page, day, "09:00", "11:00")
    expect_free_slots(
        page, day, ["09:00 — 09:30", "09:30 — 10:00", "10:00 — 10:30", "10:30 — 11:00"]
    )

    slot = page.get_by_role("row", name="10:30 — 11:00")
    slot.get_by_role("link", name="Записать").click()
    patient = "Белов Михаил Андреевич"
    page.get_by_label("Медицинская карта").select_option(label=f"{patient} · 23.09.1985 · №2")
    page.get_by_role("button", name="Подтвердить запись").click()
    expect(page.get_by_role("status")).to_have_text("Пациент записан на приём.")
    expect_appointment(page, day, patient, "10:30", "11:00")


def test_tc2_overlap_preserves_form_and_booking(server: str, page: Page) -> None:
    """TC-2. Негативный. Пересечение с занятым слотом отклоняет весь интервал.

    Предусловие и данные: в поликлинике №01 на завтра у Соколовой Анны Сергеевны
    на 09:00–09:30 записана Васильева Ирина Павловна. В 08:30 слота нет.
    Шаги: добавить этому врачу на завтра интервал 08:30–09:30 без перерыва.
    Снова открыть расписание на эту дату и перейти в приём на 09:00.
    Ожидаемый результат: форма сообщает о пересечении и сохраняет врача, дату и время.
    Слот 08:30–09:00 не создан, запись Васильевой на 09:00–09:30 сохранена.
    Источник правила: задание 1, «Требования», пункты 3–5. README, «Управление
    расписанием» и «Правила данных».
    """
    page.goto("/")
    day = page.get_by_label("Дата приёма").input_value()
    booked = page.get_by_role("row", name=f"09:00 — 09:30 {DOCTOR}")
    expect(booked.get_by_role("cell", name="Занято")).to_be_visible()

    add_interval(page, day, "08:30", "09:30")
    expect(page.get_by_role("alert")).to_contain_text("У врача уже есть расписание на это время")
    doctor = page.get_by_label("Врач").get_by_role("option", selected=True)
    expect(doctor).to_have_text(DOCTOR_OPTION)
    expect(page.get_by_label("Дата")).to_have_value(day)
    expect(page.get_by_label("Начало рабочего интервала")).to_have_value("08:30")
    expect(page.get_by_label("Окончание рабочего интервала")).to_have_value("09:30")

    page.goto(f"/?date={day}")
    expect(page.get_by_role("row", name="08:30 — 09:00")).to_have_count(0)
    expect(booked.get_by_role("cell", name="Занято")).to_be_visible()
    booked.get_by_role("link", name="Открыть приём").click()
    expect_appointment(page, day, "Васильева Ирина Павловна", "09:00", "09:30")


def test_tc3_break_must_start_inside_interval(server: str, page: Page) -> None:
    """TC-3. Граничный. Перерыв на границе смены и на полчаса позже.

    Предусловие и данные: в поликлинике №01 через 21 день нет расписания.
    Шаги: добавить Соколовой Анне Сергеевне интервал 09:00–11:00 с перерывом
    09:00–10:00. Изменить только начало перерыва на 09:30 и повторить отправку.
    Ожидаемый результат: сначала форма требует указать перерыв внутри интервала.
    После исправления доступны только слоты 09:00–09:30, 10:00–10:30 и 10:30–11:00.
    Источник правила: README, «Управление расписанием», пункт 3 и границы времени :00 и :30.
    """
    day = empty_schedule_day()
    page.goto("/")
    add_interval(page, day, "09:00", "11:00", break_start="09:00", break_end="10:00")
    expect(
        page.get_by_text("Перерыв должен находиться строго внутри рабочего интервала")
    ).to_be_visible()
    page.get_by_label("Начало перерыва").fill("09:30")
    page.get_by_role("button", name="Добавить расписание").click()
    expect_free_slots(page, day, ["09:00 — 09:30", "10:00 — 10:30", "10:30 — 11:00"])


def test_tc4_saved_break_remains_reserved(server: str, page: Page) -> None:
    """TC-4. Негативный. Нельзя добавить рабочий интервал на время перерыва.

    Предусловие и данные: в поликлинике №01 через 21 день у Соколовой Анны Сергеевны
    создан интервал 09:00–11:00 с перерывом 10:00–10:30.
    Шаги: добавить тому же врачу на ту же дату интервал 10:00–10:30 без перерыва.
    Открыть расписание повторно.
    Ожидаемый результат: форма сообщает о пересечении. В расписании остаются только
    три свободных слота 09:00–09:30, 09:30–10:00 и 10:30–11:00.
    Источник правила: README, «Управление расписанием». Сохранённый перерыв зарезервирован.
    """
    day = empty_schedule_day()
    page.goto("/")
    add_interval(page, day, "09:00", "11:00", break_start="10:00", break_end="10:30")
    times = ["09:00 — 09:30", "09:30 — 10:00", "10:30 — 11:00"]
    expect_free_slots(page, day, times)

    add_interval(page, day, "10:00", "10:30")
    expect(page.get_by_role("alert")).to_contain_text(OVERLAP_ERROR)
    page.goto(f"/?date={day}")
    expect_free_slots(page, day, times)
