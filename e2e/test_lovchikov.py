"""Системные тесты задания 1: управление расписанием врача.

Каждый тест соответствует тест-кейсу из issue: в докстринге указаны предусловие,
данные, шаги, ожидаемый результат и источник правила. Проверки выполняются через
`expect(...)`, поэтому искусственные паузы не нужны: Playwright сам ждёт нужного состояния.
"""

from datetime import date, timedelta

from playwright.sync_api import Locator, Page, expect

DOCTOR_ID = "1"
DOCTOR_NAME = "Соколова Анна Сергеевна"
# Форма по умолчанию предлагает завтрашний день. +19 даёт дату через 20 дней
# от сегодняшнего — за пределами демонстрационного расписания (14 дней вперёд).
FREE_DAY_OFFSET = 19


def tomorrow_from_manage_page(page: Page) -> date:
    """Открывает форму и возвращает дату по умолчанию — завтрашний день по МСК."""
    page.goto("/schedule/manage")
    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()
    return date.fromisoformat(page.get_by_label("Дата расписания").input_value())


def fill_schedule(
    page: Page,
    *,
    day: date,
    start: str,
    end: str,
    break_start: str = "",
    break_end: str = "",
) -> None:
    """Заполняет форму расписания для врача Соколовой и отправляет её."""
    page.get_by_label("Врач").select_option(value=DOCTOR_ID)
    page.get_by_label("Дата расписания").fill(day.isoformat())
    page.get_by_label("Начало рабочего интервала").fill(start)
    page.get_by_label("Окончание рабочего интервала").fill(end)
    if break_start or break_end:
        page.get_by_label("Начало перерыва").fill(break_start)
        page.get_by_label("Окончание перерыва").fill(break_end)
    page.get_by_role("button", name="Добавить расписание").click()


def open_schedule(page: Page, day: date) -> None:
    """Открывает расписание первой поликлиники на указанную дату."""
    page.goto(f"/?clinic_id=1&date={day.isoformat()}")


def doctor_rows(page: Page) -> Locator:
    """Возвращает строки расписания выбранного врача."""
    return page.get_by_role("row").filter(has_text=DOCTOR_NAME)


def test_tc1_interval_creates_four_available_slots(server: str, page: Page) -> None:
    """TC-1, позитивный: интервал 09:00–11:00 создаёт четыре свободных слота.

    Предусловие и данные: приложение запущено с демо-данными; выбрана первая
    поликлиника и дата через 20 дней, где расписания ещё нет; врач — Соколова;
    рабочий интервал 09:00–11:00 без перерыва.
    Шаги: открыть «Управление расписанием», заполнить форму и нажать
    «Добавить расписание».
    Ожидаемый результат: показано «Расписание добавлено. Создано слотов: 4.»;
    в расписании четыре свободных слота 09:00–09:30, 09:30–10:00, 10:00–10:30
    и 10:30–11:00, у каждого доступна запись.
    Источник правила: задание 1 — «Запись делится на получасовые слоты» и
    «Созданные слоты появляются в существующем расписании и доступны для записи».
    """
    day = tomorrow_from_manage_page(page) + timedelta(days=FREE_DAY_OFFSET)

    fill_schedule(page, day=day, start="09:00", end="11:00")

    expect(page.get_by_role("status")).to_have_text("Расписание добавлено. Создано слотов: 4.")
    expect(page.get_by_text("Свободно: 4 из 4")).to_be_visible()
    rows = doctor_rows(page)
    expect(rows).to_have_count(4)
    for slot_start, slot_end in (
        ("09:00", "09:30"),
        ("09:30", "10:00"),
        ("10:00", "10:30"),
        ("10:30", "11:00"),
    ):
        row = rows.filter(has_text=f"{slot_start} — {slot_end}")
        expect(row).to_have_count(1)
        expect(row.get_by_role("link", name="Записать")).to_be_visible()


def test_tc2_overlapping_interval_is_rejected(server: str, page: Page) -> None:
    """TC-2, негативный: пересекающийся интервал отклоняется с объяснением.

    Предусловие и данные: демо-расписание Соколовой на завтра уже содержит слоты
    10:00–10:30 и 10:30–11:00; в форме выбраны завтра, Соколова и интервал
    10:00–11:00, который с ними пересекается.
    Шаги: заполнить форму и нажать «Добавить расписание».
    Ожидаемый результат: форма возвращается с сообщением «У врача уже есть
    расписание на это время: 10:00–10:30, 10:30–11:00. Выберите другой интервал.»;
    введённые дата, врач и время сохранены; в расписании по-прежнему 10 свободных
    слотов из 12 и шесть слотов Соколовой — ни один новый слот не создан.
    Источник правила: задание 1 — «У врача не должно быть пересекающихся
    интервалов»; README, «Правила данных» — «При конфликте не создаётся ни один слот».
    """
    day = tomorrow_from_manage_page(page)

    fill_schedule(page, day=day, start="10:00", end="11:00")

    expect(page.get_by_role("alert")).to_contain_text(
        "У врача уже есть расписание на это время: 10:00–10:30, 10:30–11:00. "
        "Выберите другой интервал."
    )
    expect(page.get_by_label("Дата расписания")).to_have_value(day.isoformat())
    expect(page.get_by_label("Врач")).to_have_value(DOCTOR_ID)
    expect(page.get_by_label("Начало рабочего интервала")).to_have_value("10:00")
    expect(page.get_by_label("Окончание рабочего интервала")).to_have_value("11:00")

    open_schedule(page, day)
    expect(page.get_by_text("Свободно: 10 из 12")).to_be_visible()
    expect(doctor_rows(page)).to_have_count(6)


def test_tc3_half_hour_interval_adjacent_to_schedule_is_allowed(server: str, page: Page) -> None:
    """TC-3, граничный: 30 минут встык к существующему расписанию разрешены.

    Предусловие и данные: у Соколовой на завтра есть слот 10:30–11:00; в форме
    выбраны завтра и интервал 11:00–11:30 — минимальный интервал из одного слота,
    начинающийся ровно в момент окончания существующего.
    Шаги: заполнить форму и нажать «Добавить расписание».
    Ожидаемый результат: показано «Расписание добавлено. Создано слотов: 1.»;
    появляется слот 11:00–11:30, слот 10:30–11:00 сохраняется, у врача семь
    слотов, свободно 11 из 13.
    Источник правила: README, «Правила данных» — «Соседние интервалы встык,
    например 09:00–09:30 и 09:30–10:30, разрешены»; задание 1 — запись делится
    на получасовые слоты.
    """
    day = tomorrow_from_manage_page(page)

    fill_schedule(page, day=day, start="11:00", end="11:30")

    expect(page.get_by_role("status")).to_have_text("Расписание добавлено. Создано слотов: 1.")
    expect(page.get_by_text("Свободно: 11 из 13")).to_be_visible()
    rows = doctor_rows(page)
    expect(rows).to_have_count(7)
    expect(rows.filter(has_text="10:30 — 11:00")).to_have_count(1)
    new_row = rows.filter(has_text="11:00 — 11:30")
    expect(new_row).to_have_count(1)
    expect(new_row.get_by_role("link", name="Записать")).to_be_visible()


def test_tc4_break_excludes_its_slots(server: str, page: Page) -> None:
    """TC-4, позитивный: перерыв исключает слоты из рабочего интервала.

    Предусловие и данные: приложение с демо-данными; выбрана первая поликлиника
    и свободная дата через 20 дней; врач — Соколова; рабочий интервал 09:00–11:00
    с перерывом 10:00–10:30.
    Шаги: открыть «Управление расписанием», заполнить форму и нажать
    «Добавить расписание».
    Ожидаемый результат: показано «Расписание добавлено. Создано слотов: 3.»;
    свободно 3 из 3; созданы слоты 09:00–09:30, 09:30–10:00 и 10:30–11:00,
    а слота 10:00–10:30, попавшего в перерыв, нет.
    Источник правила: README, «Правила данных» — «Перерыв необязателен... слоты
    на время перерыва не создаются».
    """
    day = tomorrow_from_manage_page(page) + timedelta(days=FREE_DAY_OFFSET)

    fill_schedule(
        page,
        day=day,
        start="09:00",
        end="11:00",
        break_start="10:00",
        break_end="10:30",
    )

    expect(page.get_by_role("status")).to_have_text("Расписание добавлено. Создано слотов: 3.")
    expect(page.get_by_text("Свободно: 3 из 3")).to_be_visible()
    rows = doctor_rows(page)
    expect(rows).to_have_count(3)
    for slot_start, slot_end in (("09:00", "09:30"), ("09:30", "10:00"), ("10:30", "11:00")):
        expect(rows.filter(has_text=f"{slot_start} — {slot_end}")).to_have_count(1)
    expect(rows.filter(has_text="10:00 — 10:30")).to_have_count(0)
