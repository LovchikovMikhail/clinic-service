"""Проверка скрипта round3_check.py: реализация против документа, контракта и master.

Образец — «Заметки к пациенту» из tests/fixtures: документ с сценариями S1–S3, N1–N4
и контракт на шесть операций. Описание API, тесты и отчёт JUnit собираются во временной папке.
"""

import copy
import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / ".github" / "scripts"
FIXTURES = Path(__file__).with_name("fixtures")
DOCUMENT = FIXTURES / "design_valid.md"
CONTRACT = FIXTURES / "design_valid.openapi.yaml"
NOTE = "/api/notes/{note_id}"
# Ожидание записано здесь отдельно от константы скрипта: так проверка ловит и её правку.
EXISTING = frozenset(
    {
        ("get", "/api/clinics"),
        ("get", "/api/doctors"),
        ("get", "/api/slots"),
        ("get", "/api/patients"),
        ("post", "/api/patients"),
        ("get", "/api/patients/{}"),
        ("get", "/api/appointments"),
        ("post", "/api/appointments"),
        ("get", "/api/appointments/{}"),
        ("post", "/api/appointments/{}/cancel"),
        ("post", "/api/appointments/{}/complete"),
    }
)
TESTS = '''"""Тесты сценариев документа «Заметки к пациенту»."""


def test_s1_create_and_list(client):
    """S1: заметка появляется в карте."""
    assert client.post("/api/patients/4/notes", json={"text": "x"}).status_code == 201


def test_s2_open_and_delete(client):
    """S2: своя заметка удаляется."""
    assert client.delete("/api/notes/9").status_code == 204


def test_s3_search_own(client):
    assert client.get("/api/notes", params={"author": "a"}).status_code == 200


def test_n1_too_long(client):
    """N1 (П1): длиннее 4000 знаков — 422."""
    response = client.post("/api/patients/4/notes", json={"text": "x" * 4001})
    assert response.status_code == 422


def test_n2_foreign_note(client):
    """N2 (П2): чужая заметка — 409."""
    response = client.put("/api/notes/9", json={"text": "x"})
    assert response.status_code == 409


class TestNotes:
    def test_rules_of_text(self, client):
        """N3: заметка из пробелов; N4: нет пациента."""
        assert client.post("/api/patients/4/notes", json={"text": "   "}).status_code == 422
        assert client.post("/api/patients/999/notes", json={"text": "x"}).status_code == 404
'''
BASE_TESTS = "def test_old():\n    pass\n"
TAGS = {
    "failed": '<failure message="assert 404 == 201">E</failure>',
    "error": '<error message="setup of fixture x">E</error>',
    "skipped": '<skipped type="pytest.xfail" message="xfail"/>',
    "passed": "",
}
S1 = "tests/test_notes_api.py::test_s1_create_and_list"
N1 = "tests/test_notes_api.py::test_n1_too_long"
N3 = "tests/test_notes_api.py::TestNotes::test_rules_of_text"


@pytest.fixture(scope="module")
def round3() -> ModuleType:
    spec = importlib.util.spec_from_file_location("round3_check", SCRIPTS / "round3_check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def design(round3: ModuleType) -> ModuleType:
    return round3.design_check


def contract_operations(design: ModuleType) -> dict[tuple[str, str], str]:
    report = design.check(
        DOCUMENT.read_text(encoding="utf-8"), CONTRACT.read_text(encoding="utf-8")
    )
    assert not report.problems, report.problems
    return {(item.method, item.path): item.operation_id for item in report.operations}


def operation(operation_id: str) -> dict:
    """Описание операции в духе FastAPI: ответ через $ref на общую схему Thing."""
    return {
        "summary": "Операция",
        "operationId": operation_id,
        "responses": {
            "200": {
                "description": "Успех",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Thing"}}},
            },
            "422": {"description": "Ошибка валидации"},
        },
    }


def spec(operations: dict[tuple[str, str], dict]) -> dict:
    paths: dict[str, dict] = {}
    for (method, path), data in operations.items():
        paths.setdefault(path, {})[method] = copy.deepcopy(data)
    return {
        "openapi": "3.1.0",
        "info": {"title": "Поликлиника", "version": "1.0.0"},
        "paths": paths,
        "components": {"schemas": {"Thing": {"type": "object", "required": ["id"]}}},
    }


def existing_operations() -> dict[tuple[str, str], dict]:
    return {key: operation(f"existing_{index}") for index, key in enumerate(sorted(EXISTING))}


def junit(round3: ModuleType, tests_dir: Path, outcomes: dict[str, str], extra: str = "") -> str:
    """Отчёт pytest в духе xunit2: попадают только тесты из outcomes; исход — по метке."""
    cases = []
    for test in round3.read_tests(tests_dir, []):
        if test.label not in outcomes:
            continue
        module = f"tests.{Path(test.file).stem}" + (f".{test.klass}" if test.klass else "")
        cases.append(
            f'<testcase classname="{module}" name="{test.name}">{TAGS[outcomes[test.label]]}</testcase>'
        )
    return f'<testsuites><testsuite name="pytest">{"".join(cases)}{extra}</testsuite></testsuites>'


def collection_entry(module: str, status: str = "failed") -> str:
    """Запись pytest о модуле, который не собрался (или пропущен целиком)."""
    return f'<testcase classname="" name="{module}">{TAGS[status]}</testcase>'


@dataclass
class Result:
    code: int
    problems: str
    facts: str


class World:
    """Согласованная реализация: контракт реализован, тесты сценариев падают на master."""

    def __init__(self, root: Path, round3: ModuleType, design: ModuleType) -> None:
        self.round3 = round3
        self.directory = root / "work"
        self.tests = self.directory / "tests"
        self.base_tests = self.directory / "master" / "tests"
        self.contract = CONTRACT
        self.base = spec(existing_operations())
        contract = {key: operation(value) for key, value in contract_operations(design).items()}
        self.actual = spec({**existing_operations(), **contract})
        self.sources = {"test_notes_api.py": TESTS, "test_api.py": BASE_TESTS}
        self.base_sources = {"test_api.py": BASE_TESTS}
        self.results: dict[str, str] | None = {}
        self.extra_xml = ""
        self.write(self.sources, self.tests)
        for test in round3.read_tests(self.tests, []):
            self.results[test.label] = "failed"

    @staticmethod
    def write(sources: dict[str, str], directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        for name, source in sources.items():
            (directory / name).write_text(source, encoding="utf-8")

    def check(self) -> Result:
        self.write(self.sources, self.tests)
        self.write(self.base_sources, self.base_tests)
        out = self.directory / "out"
        out.mkdir(exist_ok=True)
        for name, data in (("openapi.json", self.actual), ("base.json", self.base)):
            (out / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        results = out / "results.xml"
        if self.results is not None:
            report = junit(self.round3, self.tests, self.results, self.extra_xml)
            results.write_text(report, encoding="utf-8")
        problems, facts = out / "problems.txt", out / "facts.md"
        code = self.round3.main(
            [
                "check",
                "--document",
                str(DOCUMENT),
                "--contract",
                str(self.contract),
                "--openapi",
                str(out / "openapi.json"),
                "--base-openapi",
                str(out / "base.json"),
                "--tests",
                str(self.tests),
                "--base-tests",
                str(self.base_tests),
                "--base-results",
                str(results),
                "--facts",
                str(facts),
                "--problems",
                str(problems),
            ]
        )
        return Result(code, problems.read_text(encoding="utf-8"), facts.read_text(encoding="utf-8"))


@pytest.fixture
def world(tmp_path: Path, round3: ModuleType, design: ModuleType) -> World:
    return World(tmp_path, round3, design)


# --- Согласованная реализация и настоящее приложение -------------------------------------------


def test_openapi_command_prints_app_schema(round3: ModuleType, client: TestClient) -> None:
    # Сравнение с /openapi.json того же приложения: проходит и на master, и в ветке
    # с реализацией. Список существующих операций пинит другой тест — test_design_check.
    dumped = round3.dump_openapi()
    assert dumped["paths"] == client.get("/openapi.json").json()["paths"]


def test_consistent_implementation_passes(world: World) -> None:
    result = world.check()
    assert (result.code, result.problems) == (0, "")
    assert result.facts.splitlines() == [
        "- проверка реализации без модели: ok",
        "- операций в контракте: 6; есть в приложении: 6; operationId совпадает: 6",
        "- операции вне контракта: нет",
        "- существующих операций: 11; изменились: нет",
        "- сценариев в документе: 7; без теста: нет",
        "- тестов сценариев: 6; падают на master: 6",
        "- существующих тестов на master: 1; удалены: нет",
        "- изменённые файлы существующих тестов: нет",
        "- новые файлы тестов: tests/test_notes_api.py",
    ]


def test_files_lists_only_files_with_scenario_tests(world: World) -> None:
    world.sources["test_unrelated.py"] = "def test_something_else():\n    pass\n"
    world.write(world.sources, world.tests)
    process = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "round3_check.py"),
            "files",
            "--document",
            str(DOCUMENT),
            "--tests",
            str(world.tests),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout.split() == ["tests/test_notes_api.py"]


@pytest.mark.parametrize(
    ("name", "klass", "doc", "scenario_id", "expected"),
    [
        ("test_s1_flow", "", "", "S1", True),
        ("test_flow_s1", "", "", "s1", True),
        ("test_n10_flow", "", "", "N1", False),
        ("test_n1x", "", "", "N1", False),
        ("test_rules", "", "Проверяет N1–N5", "N1", True),
        ("test_rules", "", "Проверяет N1–N5", "N3", False),
        ("test_rules", "", "Проверяет N1–N5", "N5", True),
        ("test_rules", "Test_N2", "", "N2", True),
        ("test_rules", "TestN2", "", "N2", False),
        ("test_rules", "", "Сценарий Успех-1: регистратор", "Успех-1", True),
        ("test_rules", "", "Успех без номера", "Успех-1", False),
        ("test_tc_01_x", "", "", "TC-01", True),
        ("test_tc01_x", "", "", "TC-01", False),
        ("test_rules", "", "", "", False),
    ],
)
def test_mentions(
    round3: ModuleType, name: str, klass: str, doc: str, scenario_id: str, expected: bool
) -> None:
    test = round3.TestCase("tests/test_x.py", klass, name, doc)
    assert round3.mentions(test, scenario_id) is expected


# --- Контракт и существующие операции ----------------------------------------------------------


def note_operation(world: World) -> dict:
    return world.actual["paths"][NOTE]["get"]


def existing(world: World, method: str, path: str) -> dict:
    return world.actual["paths"][path][method]


def add_ping(world: World) -> None:
    world.actual["paths"]["/api/ping"] = {"get": operation("ping_api_ping_get")}


def rename_path_parameter(world: World) -> None:
    paths = world.actual["paths"]
    paths["/api/patients/{pid}/notes"] = paths.pop("/api/patients/{patient_id}/notes")


@pytest.mark.parametrize(
    ("fragment", "damage"),
    [
        (
            "Операция getNote (строка 69) из контракта отсутствует в приложении.",
            lambda w: w.actual["paths"][NOTE].pop("get"),
        ),
        (
            'Укажите operation_id="getNote" в декораторе маршрута',
            lambda w: note_operation(w).update(operationId="get_note_api_notes__note_id__get"),
        ),
        ("В приложении есть операция вне контракта: GET /api/ping (ping_api_ping_get)", add_ping),
        (
            "Существующая операция изменилась: GET /api/clinics — отличаются ответы 200",
            lambda w: existing(w, "get", "/api/clinics")["responses"]["200"].update(
                description="Другое описание"
            ),
        ),
        (
            "Существующая операция изменилась: GET /api/clinics — отличаются параметры",
            lambda w: existing(w, "get", "/api/clinics").update(
                parameters=[
                    {"name": "x", "in": "query", "required": False, "schema": {"type": "string"}}
                ]
            ),
        ),
        (
            "Существующая операция изменилась: POST /api/patients — отличаются тело запроса",
            lambda w: existing(w, "post", "/api/patients").update(requestBody={}),
        ),
        (
            "Существующая операция изменилась: GET /api/doctors — операция исчезла",
            lambda w: w.actual["paths"].pop("/api/doctors"),
        ),
    ],
)
def test_contract_and_existing_operations_are_reported(
    world: World, fragment: str, damage: Callable[[World], None]
) -> None:
    damage(world)
    result = world.check()
    assert result.code == 1 and fragment in result.problems, result.problems


def test_shared_schema_change_is_a_change_of_every_existing_operation(world: World) -> None:
    world.actual["components"]["schemas"]["Thing"]["required"] = ["id", "name"]
    result = world.check()
    assert result.code == 1
    assert result.problems.count("Существующая операция изменилась:") == 11, result.problems


def test_metadata_and_path_parameter_names_may_differ(world: World) -> None:
    existing(world, "get", "/api/clinics").update(operationId="listClinics", summary="Другой")
    rename_path_parameter(world)
    result = world.check()
    assert (result.code, result.problems) == (0, ""), result.problems


def test_unreadable_contract_skips_contract_check(world: World) -> None:
    world.write({"broken.yaml": "\tbroken: yes\n"}, world.directory)
    world.contract = world.directory / "broken.yaml"
    result = world.check()
    assert result.code == 1
    assert "- контракт не читается: операции с приложением не сверены" in result.facts
    assert "вне контракта" not in result.problems
    assert "из контракта отсутствует" not in result.problems


def test_missing_inputs_exit_with_code_2(world: World) -> None:
    nowhere = world.directory / "nope"
    assert (
        world.round3.main(
            [
                "check",
                "--document",
                str(DOCUMENT),
                "--contract",
                str(CONTRACT),
                "--openapi",
                str(nowhere),
                "--base-openapi",
                str(nowhere),
                "--tests",
                str(world.tests),
                "--base-tests",
                str(world.base_tests),
                "--base-results",
                str(nowhere),
            ]
        )
        == 2
    )


# --- Сценарии, тесты и сохранность тестов ------------------------------------------------------


def partial_pass(world: World) -> None:
    """Параметризованный тест: на master один случай провален, другой пройден."""
    world.extra_xml = (
        f'<testcase classname="tests.test_notes_api" name="test_n1_too_long[короткая]">{TAGS["passed"]}</testcase>'
        f'<testcase classname="tests.test_notes_api" name="test_n1_too_long[длинная]">{TAGS["failed"]}</testcase>'
    )


@pytest.mark.parametrize(
    ("fragment", "damage"),
    [
        (
            "Нет теста для сценария N2",
            lambda w: w.sources.update(
                {
                    "test_notes_api.py": TESTS.replace(
                        "test_n2_foreign_note", "test_foreign_note"
                    ).replace("N2 (П2)", "П2")
                }
            ),
        ),
        (
            "Нет тестов сценариев",
            lambda w: w.sources.update({"test_notes_api.py": "def test_unrelated():\n    pass\n"}),
        ),
        (
            f"Тест {N1} проходит на master без реализации",
            lambda w: w.results.update({N1: "passed"}),
        ),
        (f"Тест {N1} проходит на master без реализации", partial_pass),
        ("Прошли случаи: test_n1_too_long[короткая].", partial_pass),
        (f"Тест {N3} пропущен на master", lambda w: w.results.update({N3: "skipped"})),
        (f"У теста {S1} нет результата прогона на master", lambda w: w.results.pop(S1)),
        ("Нет результатов прогона тестов на master", lambda w: setattr(w, "results", None)),
        (
            "Удалён существующий тест: test_old (tests/test_api.py)",
            lambda w: w.sources.update({"test_api.py": ""}),
        ),
    ],
)
def test_scenario_tests_and_kept_tests_are_reported(
    world: World, fragment: str, damage: Callable[[World], None]
) -> None:
    damage(world)
    result = world.check()
    assert result.code == 1 and fragment in result.problems, result.problems


def test_import_error_in_test_file_is_not_counted_as_failure(world: World) -> None:
    world.extra_xml = collection_entry("tests.test_notes_api")
    result = world.check()
    assert result.code == 1
    assert result.problems == (
        "1. Файл tests/test_notes_api.py не импортируется на master без реализации: "
        "не импортируйте новые модели приложения в тестах — обращайтесь к API через client.\n"
    ), result.problems


def test_import_error_in_conftest_is_named(world: World) -> None:
    world.extra_xml = collection_entry("tests.conftest")
    result = world.check()
    assert result.code == 1
    assert "Файл tests/conftest.py не импортируется на master без реализации: фикстуры" in (
        result.problems
    ), result.problems
    assert result.problems.count("не импортируется") == 1, result.problems


def test_skipped_file_on_master_is_reported_for_every_test(world: World) -> None:
    world.extra_xml = collection_entry("tests.test_notes_api", status="skipped")
    result = world.check()
    assert result.code == 1 and result.problems.count("пропущен на master") == 6, result.problems


def test_error_in_fixture_counts_as_failure_on_master(world: World) -> None:
    world.results = {label: "error" for label in world.results}
    result = world.check()
    assert (result.code, result.problems) == (0, ""), result.problems


def test_changed_existing_test_file_is_a_fact(world: World) -> None:
    world.sources["test_api.py"] = BASE_TESTS + "\n\ndef test_new():\n    pass\n"
    result = world.check()
    assert result.code == 0
    assert "изменённые файлы существующих тестов: tests/test_api.py" in result.facts


def test_junit_keys(round3: ModuleType) -> None:
    assert round3.junit_key("tests.test_x", "test_a") == ("test_x", "", "test_a")
    assert round3.junit_key("tests.test_x.TestFoo", "test_a[1]") == ("test_x", "TestFoo", "test_a")
    assert round3.junit_key("test_x", "test_a") == ("test_x", "", "test_a")
    assert round3.junit_key("", "test_a") is None


def test_tests_in_classes_and_broken_files_are_read(round3: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_text(TESTS, encoding="utf-8")
    (tmp_path / "test_b.py").write_text("def broken(:\n", encoding="utf-8")
    problems: list[str] = []
    tests = round3.read_tests(tmp_path, problems)
    assert [test.label for test in tests if test.klass] == [
        f"{tmp_path.name}/test_a.py::TestNotes::test_rules_of_text"
    ]
    assert [test.label for test in tests if not test.klass][:2] == [
        f"{tmp_path.name}/test_a.py::test_s1_create_and_list",
        f"{tmp_path.name}/test_a.py::test_s2_open_and_delete",
    ]
    assert len(problems) == 1 and problems[0].startswith(
        f"Файл тестов {tmp_path.name}/test_b.py не читается как Python: "
    ), problems


def test_missing_tests_directory_is_reported(round3: ModuleType, tmp_path: Path) -> None:
    problems: list[str] = []
    assert round3.read_tests(tmp_path / "nope", problems) == []
    assert problems == [f"Каталог тестов не найден: {tmp_path / 'nope'}."]


# --- Раздел «Изменения контракта» --------------------------------------------------------------


def changes(
    round3: ModuleType, tmp_path: Path, body: str, *, changed: bool
) -> tuple[int, list[str]]:
    document = tmp_path / "doc.md"
    document.write_text(
        DOCUMENT.read_text(encoding="utf-8") + "\n## Изменения контракта\n\n" + body + "\n",
        encoding="utf-8",
    )
    facts = tmp_path / "facts.md"
    code = round3.main(
        ["changes", "--document", str(document), "--facts", str(facts)]
        + (["--changed"] if changed else [])
    )
    return code, facts.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("body", "changed", "code", "filled"),
    [
        ("Добавили 404: в раунде 2 забыли отказ для чужого врача.", True, 0, True),
        ("", True, 1, False),
        ("<!-- Заполняется в раунде 3. -->", True, 1, False),
        ("{{что изменили}}", True, 1, False),
        ("", False, 0, False),
        ("Добавили 404: в раунде 2 забыли отказ для чужого врача.", False, 0, True),
    ],
)
def test_changes_section(
    round3: ModuleType, tmp_path: Path, body: str, changed: bool, code: int, filled: bool
) -> None:
    result, lines = changes(round3, tmp_path, body, changed=changed)
    assert result == code
    assert lines == [
        "- документ или контракт изменились после раунда 2: " + ("да" if changed else "нет"),
        "- раздел «Изменения контракта»: " + ("заполнен" if filled else "пуст"),
    ]


def test_missing_changes_section_is_reported_only_after_change(round3: ModuleType) -> None:
    assert round3.main(["changes", "--document", str(DOCUMENT), "--changed"]) == 1
    assert round3.main(["changes", "--document", str(DOCUMENT)]) == 0


# --- Командная строка --------------------------------------------------------------------------


def test_cli_commands(tmp_path: Path) -> None:
    def run(*args: str) -> tuple[int, str]:
        process = subprocess.run(
            [sys.executable, str(SCRIPTS / "round3_check.py"), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONUTF8": "1"},
            cwd=ROOT,
        )
        return process.returncode, process.stdout + process.stderr

    code, output = run("openapi")
    assert code == 0
    paths = set(json.loads(output)["paths"])
    assert {
        "/api/clinics",
        "/api/appointments",
    } <= paths  # без пин master: в ветке студента операций больше
    # files: без тестов сценариев — пусто, с тестом — его файл. Каталог изолирован
    # от тестов курса: в ветке студента появляются тесты с ID сценариев.
    empty = tmp_path / "tests"
    empty.mkdir()
    (empty / "test_flow.py").write_text("def test_flow():\n    pass\n", encoding="utf-8")
    code, output = run("files", "--document", str(DOCUMENT), "--tests", str(empty))
    assert code == 0 and output.strip() == ""
    (empty / "test_notes_api.py").write_text("def test_s1_flow():\n    pass\n", encoding="utf-8")
    code, output = run("files", "--document", str(DOCUMENT), "--tests", str(empty))
    assert code == 0 and output.strip() == "tests/test_notes_api.py"
    nowhere = tmp_path / "nope"
    code, output = run(
        "check",
        "--document",
        str(nowhere),
        "--contract",
        str(CONTRACT),
        "--openapi",
        str(nowhere),
        "--base-openapi",
        str(nowhere),
        "--base-tests",
        str(nowhere),
        "--base-results",
        str(nowhere),
    )
    assert code == 2 and "Документ проектирования не найден" in output
