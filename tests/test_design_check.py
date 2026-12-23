"""Проверка скрипта design_check.py: документ проектирования и контракт OpenAPI."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "design_check.py"
FIXTURES = Path(__file__).with_name("fixtures")
DOC = FIXTURES / "design_valid.md"
SPEC = FIXTURES / "design_valid.openapi.yaml"
DOC_TEMPLATE = ROOT / "docs" / "design" / "template.md"
SPEC_TEMPLATE = ROOT / "docs" / "design" / "template.openapi.yaml"
SECTIONS = ("Требования и допущения", "Модель данных", "Контракты API", "Сценарии проверки")


@pytest.fixture(scope="module")
def design_check() -> ModuleType:
    spec = importlib.util.spec_from_file_location("design_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def valid() -> tuple[str, str]:
    return DOC.read_text(encoding="utf-8"), SPEC.read_text(encoding="utf-8")


def swap(text: str, old: str, new: str) -> str:
    """Заменяет первый найденный фрагмент; образец должен его содержать."""
    assert old in text, f"в образце нет фрагмента: {old}"
    return text.replace(old, new, 1)


def problems(design_check: ModuleType, document: str, spec: str, **options) -> list[str]:
    return design_check.check(document, spec, **options).problems


def run(*args: str) -> tuple[int, str]:
    process = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "1"},
        cwd=ROOT,
    )
    return process.returncode, process.stdout + process.stderr


def test_valid_document_and_contract_pass(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    report = design_check.check(document, spec)
    assert report.problems == []
    assert [item.operation_id for item in report.operations] == [
        "listNotes",
        "createNote",
        "getNote",
        "updateNote",
        "deleteNote",
        "searchNotes",
    ]
    assert report.covered_rules == {"П1", "П2", "П3", "П4"}


def test_facts_describe_contract(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    facts = design_check.facts(design_check.check(document, spec), "a.md", "a.yaml")
    assert "OpenAPI 3.1.0; операций: 6; схемы: Error, Note, NoteCreate" in facts
    assert "POST /api/patients/{patient_id}/notes → createNote: успех 201; ошибки 404, 422" in facts
    assert "без номера правила: 3 (S1, S2, S3)" in facts
    assert "П3: N3" in facts
    assert "Замечаний проверки: нет" in facts


@pytest.mark.parametrize("title", SECTIONS)
def test_missing_section_is_reported(
    design_check: ModuleType, valid: tuple[str, str], title: str
) -> None:
    document, spec = valid
    found = problems(design_check, swap(document, f"## {title}", f"## {title} и другое"), spec)
    assert f"Нет раздела «{title}»." in found


def test_numbered_heading_and_html_comments_are_accepted(
    design_check: ModuleType, valid: tuple[str, str]
) -> None:
    document, spec = valid
    document = swap(document, "## Модель данных", "## 2. модель ДАННЫх")
    assert problems(design_check, "<!--\n## Контракты API\n-->\n" + document, spec) == []


def test_duplicate_section_is_reported(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    document = swap(document, "## Сценарии проверки", "## Сценарии проверки\n\n## Модель данных")
    assert any(
        "встречается несколько раз" in problem for problem in problems(design_check, document, spec)
    )


def test_placeholder_is_reported_with_line(
    design_check: ModuleType, valid: tuple[str, str]
) -> None:
    document, spec = valid
    document = swap(document, "Регистратор оставляет", "{{кто}} оставляет")
    line = document[: document.index("{{кто}}")].count("\n") + 1
    assert any(
        "В разделе «Требования и допущения» осталась незаполненная заглушка" in problem
        and f"(строка {line})" in problem
        for problem in problems(design_check, document, spec)
    )


def test_almost_empty_section_is_reported(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    body = document.split("## Модель данных\n", 1)[1].split("## Контракты API", 1)[0]
    found = problems(design_check, document.replace(body, "\n\n"), spec)
    assert "Раздел «Модель данных» пуст или почти пуст." in found


@pytest.mark.parametrize(
    ("old", "new", "fragment"),
    [
        (
            "| S1 | Регистратор добавляет заметку и видит её в карте | createNote, listNotes |",
            "| S1 | x |",
            "таблицы сценариев",
        ),
        (
            "| S1 | Регистратор добавляет заметку и видит её в карте | createNote, listNotes | — |",
            "| S1 | Регистратор добавляет заметку | createNote, noSuchOp | — |",
            "нет такого operationId в спецификации: noSuchOp",
        ),
        (
            "getNote, deleteNote",
            "deleteNote, deleteNote",
            "Операция getNote не входит ни в один сценарий",
        ),
        (
            "| createNote | П3 | 422",
            "| createNote | П1 | 422",
            "Нет сценария на нарушение правила П3",
        ),
        (
            "| updateNote | П2 | 409",
            "| updateNote | П2 | отказ",
            "Сценарий N2: в негативном сценарии назовите код ошибки",
        ),
        (
            "| createNote | П4 |",
            "| updateNote | правило четыре |",
            "Сценарий N4: в колонке «Правило» не распознан номер",
        ),
        ("| N4 |", "| N1 |", "Сценарий N1: ID повторяется"),
        (
            "| Заметка возвращается с id и автором |",
            "| |",
            "Сценарий S1: не заполнен ожидаемый результат",
        ),
    ],
)
def test_invalid_scenario(
    design_check: ModuleType, valid: tuple[str, str], old: str, new: str, fragment: str
) -> None:
    document, spec = valid
    found = problems(design_check, swap(document, old, new), spec)
    assert any(fragment in problem for problem in found), found


def test_scenarios_need_operations_column(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    document = swap(document, "| Операции | Правило |", "| Правило |")
    found = problems(design_check, document, spec)
    assert any("не хватает колонок: «Операции»" in problem for problem in found), found


def test_positive_scenario_is_required(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    document = document.replace(" | — | ", " | П1 | ")
    found = problems(design_check, document, spec)
    assert "Нет позитивного сценария: нужен успешный путь с прочерком в колонке «Правило»." in found


@pytest.mark.parametrize(
    ("old", "new", "fragment"),
    [
        ('  version: "0.1"\n', '  version: "0.1"\n\tbroken: yes\n', "не читается как YAML"),
        (
            "      operationId: getNote\n",
            "      operationId: {{id}}\n",
            "В спецификации остались незаполненные заглушки",
        ),
        ("openapi: 3.1.0", "openapi: 3.0.3", "укажите openapi: 3.1.0"),
        ("openapi: 3.1.0", "openapi: 2.0", "не проходит стандартную проверку OpenAPI"),
        (
            "        '204':\n          description: Заметка удалена, тело ответа пустое\n",
            "        '204': {}\n",
            "не проходит стандартную проверку OpenAPI",
        ),
        ("      operationId: getNote\n", "", "нет operationId — по нему сценарии"),
        (
            "      operationId: getNote\n",
            "      operationId: listNotes\n",
            "is not unique",
        ),
        (
            "        '204':\n          description: Заметка удалена, тело ответа пустое\n",
            "",
            "Операция deleteNote: нет ответа с кодом успеха 2xx",
        ),
        (
            "'422':\n          description: Автор не указан",
            "'202':\n          description: Автор не указан",
            "Операция searchNotes: нет ответа с кодом ошибки 4xx",
        ),
        (
            '            example: {text: "Позвонить завтра"}\n',
            "",
            "Операция updateNote: нет примера тела запроса",
        ),
        (
            '              example: {id: 9, patient_id: 4, author: registtor, text: "Позвонить завтра"}\n',
            "",
            "Операция updateNote: нет примера ответа 200.",
        ),
        (
            '              example: {detail: "Удалить заметку может только её автор."}\n',
            "",
            "Операция deleteNote: нет примера ответа 409.",
        ),
        (
            '            example: {text: "Позвонить после обеда"}\n',
            '            example: {note: "x"}\n',
            "Операция createNote, запрос: пример не соответствует схеме",
        ),
        (
            '              example: {id: 9, patient_id: 4, author: registtor, text: "Позвонить завтра"}',
            '              example: {id: "девять", patient_id: 4, author: registtor, text: "x"}',
            "Операция updateNote, ответ 200: пример не соответствует схеме",
        ),
        (
            '              example: {detail: "Заметка не найдена."}',
            '              example: {error: "Заметка не найдена."}',
            "должен быть объектом с ключом detail",
        ),
        (
            "/api/notes:\n    get:\n      operationId: searchNotes",
            "/notes:\n    get:\n      operationId: searchNotes",
            "Операция searchNotes: путь должен начинаться с /api/",
        ),
        (
            "/api/notes:\n    get:\n      operationId: searchNotes",
            "/api/clinics:\n    get:\n      operationId: searchNotes",
            "Операция searchNotes: операция уже существует в API",
        ),
        (
            "/api/notes/{note_id}:",
            "/api/notes/note_id}:",
            "не проходит стандартную проверку OpenAPI",
        ),
    ],
)
def test_invalid_contract(
    design_check: ModuleType, valid: tuple[str, str], old: str, new: str, fragment: str
) -> None:
    document, spec = valid
    found = problems(design_check, document, swap(spec, old, new))
    assert any(fragment in problem for problem in found), found


def test_contract_that_is_not_an_object(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, _ = valid
    found = problems(design_check, document, "- openapi: 3.1.0\n")
    assert found == ["Спецификация должна быть объектом OpenAPI и начинаться с openapi: 3.1.0."]


def test_status_codes_without_quotes_are_accepted(
    design_check: ModuleType, valid: tuple[str, str]
) -> None:
    document, spec = valid
    assert problems(design_check, document, spec.replace("'200':", "200:")) == []


def test_scenario_references_are_not_checked_against_broken_contract(
    design_check: ModuleType, valid: tuple[str, str]
) -> None:
    document, spec = valid
    found = problems(design_check, document, "\tbroken: yes\n")
    assert len(found) == 1 and "не читается как YAML" in found[0], found


def test_too_few_operations(design_check: ModuleType, valid: tuple[str, str]) -> None:
    document, spec = valid
    assert any(
        "нужно не меньше 7" in problem
        for problem in problems(design_check, document, spec, min_operations=7)
    )


def test_existing_operations_match_app(design_check: ModuleType, client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    actual = {
        (method, design_check.PATH_PARAMETER.sub("{}", path))
        for path, item in spec["paths"].items()
        if path.startswith("/api/")
        for method in item
        if method in design_check.METHODS
    }
    contract = yaml.safe_load(
        (ROOT / "docs/design/departments.openapi.yaml").read_text(encoding="utf-8")
    )
    additions = {
        (method, design_check.PATH_PARAMETER.sub("{}", path))
        for path, item in contract["paths"].items()
        for method in item
        if method in design_check.METHODS
    }
    assert additions.isdisjoint(design_check.EXISTING_OPERATIONS)
    assert actual == set(design_check.EXISTING_OPERATIONS) | additions


def test_spec_template_is_parseable_and_leads_to_right_version() -> None:
    spec = yaml.safe_load(SPEC_TEMPLATE.read_text(encoding="utf-8"))
    assert spec["openapi"] == "3.1.0"
    assert list(spec) == ["openapi", "info", "paths", "components"]
    assert "{{" in SPEC_TEMPLATE.read_text(encoding="utf-8")


def test_templates_are_not_ready_until_filled(design_check: ModuleType) -> None:
    report = design_check.check(
        DOC_TEMPLATE.read_text(encoding="utf-8"), SPEC_TEMPLATE.read_text(encoding="utf-8")
    )
    text = "\n".join(report.problems)
    assert "В спецификации остались незаполненные заглушки" in text
    assert "В разделе «Требования и допущения» осталась незаполненная заглушка" in text


def test_cli_exit_codes() -> None:
    code, output = run(str(DOC), str(SPEC))
    assert code == 0
    assert "в порядке" in output
    code, output = run(str(DOC_TEMPLATE), str(SPEC_TEMPLATE))
    assert code == 1
    assert "не проходят проверку" in output
    code, output = run(str(DOC), str(ROOT / "docs" / "design" / "missing.yaml"))
    assert code == 2
    assert "Контракт API не найден" in output
    assert run(str(ROOT / "docs" / "design" / "missing.md"), str(SPEC))[0] == 2


def test_cli_facts_flag() -> None:
    code, output = run(str(DOC), str(SPEC), "--facts")
    assert code == 0
    assert "операций: 6" in output
    # Факты нужны боту и для незаполненных шаблонов: код возврата 0, без списка замечаний.
    code, output = run(str(DOC_TEMPLATE), str(SPEC_TEMPLATE), "--facts")
    assert code == 0
    assert "не проходят проверку" not in output
