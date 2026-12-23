"""Проверка реализации по документу и контракту (раунд 3), сбор фактов для бота.

Четыре команды. Первые три запускаются в CI на коде студента, четвёртая — ботом,
который код студента не выполняет, а читает только текст.

    python .github/scripts/round3_check.py openapi
        Описание API приложения из текущей папки — JSON на стандартный вывод.

    python .github/scripts/round3_check.py files --document Д [--tests Т]
        Файлы тестов с тестами сценариев — по одному в строке (их прогоняют на master).

    python .github/scripts/round3_check.py check --document Д --contract К --openapi О
            --base-openapi О0 --tests Т --base-tests Т0 --base-results XML
            [--facts Ф] [--problems П]
        1. каждая операция контракта есть в приложении с тем же operationId,
           и новых операций вне контракта нет;
        2. существующие операции /api/... не изменились по сравнению с master;
        3. у каждого сценария документа есть тест с тем же ID;
        4. каждый тест сценария не проходит на master без реализации (ошибка импорта
           файла тестов не считается: иначе проверка выполнялась бы тривиально);
        5. ни один существующий тест не удалён.

    python .github/scripts/round3_check.py changes --document Д [--changed] [--facts Ф]
        Документ или контракт изменились после раунда 2 (ключ --changed) — заполнен ли
        раздел «Изменения контракта».

Код возврата: 0 — замечаний нет, 1 — есть замечания, 2 — не хватило входных данных.
Замечания печатаются нумерованным списком; файлы --facts (Markdown) и --problems — для бота.
Зависимости: те же, что у design_check.py; для openapi нужен установленный проект.
"""

import argparse
import ast
import json
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import design_check  # noqa: E402

METHODS = design_check.METHODS
PATH_PARAMETER = design_check.PATH_PARAMETER
CHANGES_SECTION = "Изменения контракта"
CHANGES_MIN_CHARS = 40
MAX_REPORTED = design_check.MAX_REPORTED
# Части описания существующей операции, которые сравниваются с master (ответы — отдельно, по кодам).
COMPARED_PARTS = (("parameters", "параметры"), ("requestBody", "тело запроса"))
# Буквы и цифры подряд: «test_s1_flow» даёт test, s1, flow; «n10» не равно «n1».
TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass
class TestCase:
    file: str  # Путь к файлу от корня проекта, через /: tests/test_departments_api.py.
    klass: str  # Имя класса или пусто для функции модуля.
    name: str
    doc: str

    @property
    def label(self) -> str:
        prefix = f"{self.klass}::" if self.klass else ""
        return f"{self.file}::{prefix}{self.name}"

    @property
    def key(self) -> tuple[str, str, str]:
        """Ключ для сведения с JUnit: имя модуля, класс, функция."""
        return (Path(self.file).stem, self.klass, self.name)


@dataclass
class Report:
    tests: list[TestCase] = field(default_factory=list)
    mandatory: list[TestCase] = field(default_factory=list)  # тесты сценариев
    links: dict[str, list[TestCase]] = field(default_factory=dict)  # ID сценария → тесты
    scenarios_read: bool = True
    outcomes: dict[str, str] = field(default_factory=dict)  # тест → исход на master
    passing: dict[str, list[str]] = field(default_factory=dict)  # случаи, прошедшие на master
    import_errors: set[str] = field(default_factory=set)  # модули, не собравшиеся на master
    skipped_modules: set[str] = field(default_factory=set)  # модули, пропущенные целиком
    import_culprit: dict[str, str] = field(default_factory=dict)  # тест → какой модуль не собрался
    reported_import_errors: set[str] = field(default_factory=set)
    contract_total: int = 0
    contract_present: int = 0
    contract_ids: int = 0
    extra: list[str] = field(default_factory=list)  # операции приложения вне контракта
    existing_total: int = 0
    existing_changed: list[str] = field(default_factory=list)
    base_tests_total: int = 0
    deleted_tests: list[TestCase] = field(default_factory=list)
    changed_test_files: list[str] = field(default_factory=list)
    new_test_files: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    missing_inputs: bool = False  # не хватило входных файлов — код возврата 2


# --- Приложение и тесты ------------------------------------------------------------------------


def dump_openapi() -> dict:
    """Описание API приложения из текущей папки. Файлов не создаёт: lifespan не запускается."""
    sys.path.insert(0, os.getcwd())
    try:
        from app.main import create_app
    except Exception as error:  # Приложение не импортируется — студенту нужен текст ошибки.
        raise SystemExit(
            f"Приложение не импортируется: {error.__class__.__name__}: {error}"
        ) from error
    app = create_app(Path(tempfile.gettempdir()) / "round3-check-unused.sqlite3")
    return app.openapi()


def is_test(node: ast.AST) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
        "test"
    )


def read_tests(directory: Path, problems: list[str]) -> list[TestCase]:
    """Тесты модулей и тестовых классов; путь к файлу — от корня проекта (tests/…)."""
    tests: list[TestCase] = []
    if not directory.is_dir():
        problems.append(f"Каталог тестов не найден: {directory}.")
        return tests
    for path in sorted(directory.rglob("test_*.py")):
        relative = f"{directory.name}/{path.relative_to(directory).as_posix()}"
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError, OSError) as error:
            problems.append(f"Файл тестов {relative} не читается как Python: {error}.")
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if is_test(item):
                        tests.append(
                            TestCase(relative, node.name, item.name, ast.get_docstring(item) or "")
                        )
            elif is_test(node):
                tests.append(TestCase(relative, "", node.name, ast.get_docstring(node) or ""))
    return tests


def tokens(text: str) -> list[str]:
    return [token.lower() for token in TOKEN.findall(text)]


def mentions(test: TestCase, scenario_id: str) -> bool:
    """ID сценария (его буквы и цифры подряд) есть в названии класса, функции или докстринге."""
    wanted = tokens(scenario_id)
    if not wanted:
        return False
    hay = tokens(f"{test.klass} {test.name} {test.doc}")
    size = len(wanted)
    return any(hay[index : index + size] == wanted for index in range(len(hay) - size + 1))


def scenario_ids(document: str) -> tuple[list[str], list[str]]:
    """ID сценариев из таблицы документа и замечания чтения, где речь о сценариях."""
    report = design_check.Report(rules=design_check.DEFAULT_RULES)
    design_check.check_document(document, [], report)
    ids: list[str] = []
    for scenario in report.scenarios:
        if scenario.id and scenario.id not in ids:
            ids.append(scenario.id)
    return ids, [problem for problem in report.problems if "сценари" in problem.casefold()]


# --- OpenAPI -----------------------------------------------------------------------------------


def api_operations(spec: object) -> dict[tuple[str, str], dict]:
    """Операции /api/... по ключу (метод, путь с {} вместо имён параметров)."""
    paths = spec.get("paths") if isinstance(spec, dict) else None
    if not isinstance(paths, dict):
        return {}
    return {
        (method, PATH_PARAMETER.sub("{}", str(path))): data
        for path, item in paths.items()
        if str(path).startswith(design_check.API_PREFIX) and isinstance(item, dict)
        for method, data in item.items()
        if method in METHODS and isinstance(data, dict)
    }


def responses_of(operation: dict) -> dict:
    responses = operation.get("responses")
    return responses if isinstance(responses, dict) else {}


def canonical(value: object, spec: dict) -> str:
    """Часть описания с разыменованными $ref — для сравнения двух спецификаций."""
    return json.dumps(
        design_check.dereference(value, spec),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


# --- JUnit -------------------------------------------------------------------------------------


def junit_key(classname: str, name: str) -> tuple[str, str, str] | None:
    """Ключ теста по атрибутам pytest: classname — модуль или модуль.Класс, name — функция."""
    function = name.split("[", 1)[0]
    parts = classname.split(".") if classname else []
    if not parts:
        return None
    if parts[-1][:1].isupper():  # тест в классе: последняя часть — имя класса
        return (parts[-2] if len(parts) > 1 else parts[-1], parts[-1], function)
    return (parts[-1], "", function)


def read_junit(path: Path, report: Report) -> None:
    """Исходы тестов на master: fails, passes, skipped, import (файл не собрался), missing."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as error:
        report.problems.append(
            f"Результаты прогона тестов на master не прочитаны ({path}): {error}."
        )
        return
    statuses: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    for case in root.iter("testcase"):
        classname, name = case.get("classname") or "", case.get("name") or ""
        status = "passed"
        for child in case:
            if child.tag in ("failure", "error"):
                status = "failed"
                break
            if child.tag == "skipped":
                status = "skipped"
        if not classname:
            # pytest так пишет модуль, который не собрался (tests.test_x или tests/test_x.py),
            # — тесты модуля в отчёт не попали; пропущенный целиком модуль — так же, со skipped.
            if status == "failed":
                report.import_errors.add(dotted_module(name))
            elif status == "skipped":
                report.skipped_modules.add(dotted_module(name))
            continue
        key = junit_key(classname, name)
        if key is not None:
            statuses.setdefault(key, []).append((status, name))
    broken_conftest = next(
        (name for name in report.import_errors if name.rsplit(".", 1)[-1] == "conftest"), ""
    )
    for test in report.mandatory:
        results = statuses.get(test.key)
        module = dotted_module(test.file)
        broken = next((name for name in report.import_errors if same_module(name, module)), "")
        if broken or broken_conftest:
            report.outcomes[test.label] = "import"
            report.import_culprit[test.label] = broken or broken_conftest
        elif any(same_module(name, module) for name in report.skipped_modules):
            report.outcomes[test.label] = "skipped"
        elif results is None:
            report.outcomes[test.label] = "missing"
        elif all(status == "failed" for status, _ in results):
            report.outcomes[test.label] = "fails"
        elif all(status == "skipped" for status, _ in results):
            report.outcomes[test.label] = "skipped"
        else:
            report.outcomes[test.label] = "passes"
            report.passing[test.label] = [name for status, name in results if status != "failed"]


def dotted_module(name: str) -> str:
    """tests/test_x.py, tests\\test_x.py или tests.test_x → tests.test_x."""
    name = name.replace("\\", "/")
    if name.endswith(".py"):
        name = name[:-3]
    return name.replace("/", ".")


def same_module(first: str, second: str) -> bool:
    return first == second or first.endswith("." + second) or second.endswith("." + first)


# --- Проверки ----------------------------------------------------------------------------------


def check_contract(report: Report, operations: list[design_check.Operation], openapi: dict) -> None:
    """1. Операции контракта есть в приложении с тем же operationId; лишних операций нет."""
    implemented = api_operations(openapi)
    report.contract_total = len(operations)
    for item in operations:
        key = (item.method, PATH_PARAMETER.sub("{}", item.path))
        actual = implemented.get(key)
        name = item.operation_id or f"{item.method.upper()} {item.path}"
        at = f" (строка {item.line})" if item.line else ""
        if actual is None:
            report.problems.append(f"Операция {name}{at} из контракта отсутствует в приложении.")
            continue
        report.contract_present += 1
        if not item.operation_id:
            continue
        actual_id = str(actual.get("operationId") or "не задан")
        if actual_id != item.operation_id:
            report.problems.append(
                f"Операция {item.operation_id}{at}: в приложении operationId «{actual_id}». "
                f'Укажите operation_id="{item.operation_id}" в декораторе маршрута: '
                "так контракт связывается с реализацией."
            )
        else:
            report.contract_ids += 1
    for (method, path), data in sorted(implemented.items()):
        if (method, path) in design_check.EXISTING_OPERATIONS:
            continue
        if any(
            item.method == method and PATH_PARAMETER.sub("{}", item.path) == path
            for item in operations
        ):
            continue
        operation_id = str(data.get("operationId") or "без operationId")
        report.extra.append(f"{method.upper()} {path} ({operation_id})")
    report.problems.extend(
        f"В приложении есть операция вне контракта: {item}. Добавьте её в контракт или уберите."
        for item in report.extra
    )


def check_existing(report: Report, base: dict, openapi: dict) -> None:
    """2. Существующие операции не изменились: параметры, тело запроса и ответы как на master."""
    base_api, actual_api = api_operations(base), api_operations(openapi)
    report.existing_total = len(base_api)
    for key in sorted(base_api):
        label = f"{key[0].upper()} {key[1]}"
        if key not in actual_api:
            report.existing_changed.append(f"{label} — операция исчезла")
            continue
        parts = [
            title
            for name, title in COMPARED_PARTS
            if canonical(base_api[key].get(name), base)
            != canonical(actual_api[key].get(name), openapi)
        ]
        before, after = responses_of(base_api[key]), responses_of(actual_api[key])
        codes = [
            code
            for code in sorted({*before, *after})
            if canonical(before.get(code), base) != canonical(after.get(code), openapi)
        ]
        if codes:
            parts.append("ответы " + ", ".join(codes))
        if parts:
            report.existing_changed.append(f"{label} — отличаются {', '.join(parts)}")


def check_scenarios(report: Report, document: str) -> None:
    """3. У каждого сценария документа есть тест с тем же ID; такие тесты — обязательные."""
    ids, problems = scenario_ids(document)
    report.problems.extend(problems)
    if not ids:
        report.scenarios_read = False
        return
    for scenario_id in ids:
        linked = [test for test in report.tests if mentions(test, scenario_id)]
        report.links[scenario_id] = linked
        if not linked:
            report.problems.append(
                f"Нет теста для сценария {scenario_id}: добавьте тест в tests/ "
                f"с «{scenario_id}» в названии или докстринге."
            )
    mandatory = {test.label: test for linked in report.links.values() for test in linked}
    report.mandatory = list(mandatory.values())


def check_mandatory_on_base(report: Report, results_exist: bool) -> None:
    """4. Тесты сценариев не проходят на master без реализации."""
    if not report.scenarios_read:
        return
    if not report.mandatory:
        report.problems.append(
            "Нет тестов сценариев: у каждого сценария документа должен быть тест с его ID."
        )
        return
    if not results_exist:
        report.problems.append(
            "Нет результатов прогона тестов на master: проверка «тесты падают без реализации» "
            "не выполнена."
        )
        return
    for test in report.mandatory:
        outcome = report.outcomes.get(test.label, "missing")
        if outcome == "fails":
            continue
        if outcome == "import":
            culprit = report.import_culprit.get(test.label, dotted_module(test.file))
            if culprit not in report.reported_import_errors:
                report.reported_import_errors.add(culprit)
                shown = culprit.replace(".", "/") + ".py"
                if culprit.rsplit(".", 1)[-1] == "conftest":
                    advice = (
                        "фикстуры не должны импортировать новые модели приложения — "
                        "готовьте данные через API."
                    )
                else:
                    advice = (
                        "не импортируйте новые модели приложения в тестах — обращайтесь к API "
                        "через client."
                    )
                report.problems.append(
                    f"Файл {shown} не импортируется на master без реализации: {advice}"
                )
        elif outcome == "passes":
            passed = ", ".join(report.passing.get(test.label, []))
            report.problems.append(
                f"Тест {test.label} проходит на master без реализации, то есть ничего не "
                "проверяет: ожидайте точный код и текст отказа, сверяйте данные после отказа."
                + (f" Прошли случаи: {passed}." if passed else "")
            )
        elif outcome == "skipped":
            report.problems.append(
                f"Тест {test.label} пропущен на master (skip или xfail): он не доказывает, "
                "что проверяет новую функцию."
            )
        else:
            report.problems.append(f"У теста {test.label} нет результата прогона на master.")


def normalized(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def check_tests_kept(report: Report, base_directory: Path, tests_directory: Path) -> None:
    """5. Ни один существующий тест не удалён; изменённые файлы — факт для преподавателя."""
    base_tests = read_tests(base_directory, [])
    report.base_tests_total = len(base_tests)
    current = {(test.klass, test.name) for test in report.tests}
    for test in base_tests:
        if (test.klass, test.name) not in current:
            report.deleted_tests.append(test)
            report.problems.append(
                f"Удалён существующий тест: {test.name} ({test.file}). "
                "Существующие тесты должны остаться."
            )
    if not base_directory.is_dir() or not tests_directory.is_dir():
        return
    root = f"{tests_directory.name}/"
    for path in sorted(base_directory.rglob("*.py")):
        relative = path.relative_to(base_directory)
        new = tests_directory / relative
        if new.exists() and normalized(path) != normalized(new):
            report.changed_test_files.append(root + relative.as_posix())
    for path in sorted(tests_directory.rglob("test_*.py")):
        relative = path.relative_to(tests_directory)
        if not (base_directory / relative).exists():
            report.new_test_files.append(root + relative.as_posix())


# --- Факты -------------------------------------------------------------------------------------


def joined(items: Iterable[object]) -> str:
    listed = [str(item) for item in items]
    return ", ".join(listed) if listed else "нет"


def facts(report: Report) -> str:
    failing = sum(1 for outcome in report.outcomes.values() if outcome == "fails")
    return "\n".join(
        [
            "- проверка реализации без модели: " + ("failed" if report.problems else "ok"),
            "- операций в контракте: "
            f"{report.contract_total}; есть в приложении: {report.contract_present}; "
            f"operationId совпадает: {report.contract_ids}",
            "- операции вне контракта: " + joined(report.extra),
            "- существующих операций: "
            f"{report.existing_total}; изменились: " + joined(report.existing_changed),
            "- сценариев в документе: "
            f"{len(report.links) if report.scenarios_read else 'не прочитано'}; без теста: "
            + joined(scenario_id for scenario_id, linked in report.links.items() if not linked),
            f"- тестов сценариев: {len(report.mandatory)}; падают на master: {failing}",
            "- существующих тестов на master: "
            f"{report.base_tests_total}; удалены: "
            + joined(f"{test.name} ({test.file})" for test in report.deleted_tests),
            "- изменённые файлы существующих тестов: " + joined(report.changed_test_files),
            "- новые файлы тестов: " + joined(report.new_test_files),
            *report.facts,
        ]
    )


# --- Раздел «Изменения контракта» --------------------------------------------------------------


def changes_filled(document: str) -> bool | None:
    """True/False — раздел заполнен или пуст; None — раздела нет."""
    text = design_check.strip_comments(document.lstrip("\ufeff").replace("\r\n", "\n"))
    lines = text.split("\n")
    structure = design_check.parse_markdown(lines)
    found = [
        heading
        for heading in structure.headings
        if design_check.normalize(heading.title) == design_check.normalize(CHANGES_SECTION)
    ]
    if not found:
        return None
    first = found[0]
    end = next(
        (h.line for h in structure.headings if h.line > first.line and h.level <= first.level),
        len(lines) + 1,
    )
    body = "".join(
        lines[number - 1] for number in range(first.line + 1, end) if number not in structure.fenced
    ).replace(design_check.PLACEHOLDER, "")
    return len(re.sub(r"[\s|#*`>-]", "", body)) >= CHANGES_MIN_CHARS


def check_changes(document: str, changed: bool, report: Report) -> None:
    filled = changes_filled(document)
    report.facts.append(
        "- документ или контракт изменились после раунда 2: " + ("да" if changed else "нет")
    )
    report.facts.append(
        "- раздел «Изменения контракта»: "
        + ("заполнен" if filled else "пуст" if filled is False else "отсутствует")
    )
    if not changed:
        return
    if filled is None:
        report.problems.append(
            f"Документ изменился после раунда 2, а раздел «{CHANGES_SECTION}» в нём отсутствует: "
            "верните раздел и опишите, что изменили и почему."
        )
    elif not filled:
        report.problems.append(
            "Документ или контракт изменились после раунда 2, а раздел «Изменения контракта» "
            "пуст. Опишите, что изменили и почему."
        )


# --- Команды -----------------------------------------------------------------------------------


def read_text(path: Path, what: str, report: Report) -> str | None:
    if not path.exists():
        report.missing_inputs = True
        report.problems.append(f"{what} не найден: {path}.")
        return None
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        report.missing_inputs = True
        report.problems.append(f"Файл не прочитан: {path}: {error}")
        return None


def read_json(path: Path, what: str, report: Report) -> dict | None:
    text = read_text(path, what, report)
    if text is None:
        return None
    try:
        spec = json.loads(text)
    except ValueError as error:
        report.missing_inputs = True
        report.problems.append(f"{what} не читается как JSON ({path}): {error}.")
        return None
    if not isinstance(spec, dict):
        report.missing_inputs = True
        report.problems.append(f"{what} должен быть объектом JSON ({path}).")
        return None
    return spec


def run_files(args: argparse.Namespace) -> int:
    document = read_text(args.document, "Документ проектирования", Report()) or ""
    ids, _ = scenario_ids(document)
    files: list[str] = []
    for test in read_tests(args.tests, []):
        if test.file not in files and any(mentions(test, scenario_id) for scenario_id in ids):
            files.append(test.file)
    print("\n".join(files))
    return 0


def run_check(args: argparse.Namespace, report: Report) -> None:
    document = read_text(args.document, "Документ проектирования", report)
    contract = read_text(args.contract, "Контракт API", report)
    openapi = read_json(args.openapi, "Описание API приложения", report)
    base = read_json(args.base_openapi, "Описание API master", report)
    if not (base_directory := args.base_tests).is_dir():
        report.missing_inputs = True
        report.problems.append(f"Каталог тестов master не найден: {base_directory}.")
    if document is None or contract is None or openapi is None:
        return
    operations = design_check.check(document, contract).operations
    if operations:
        check_contract(report, operations, openapi)
    else:
        report.facts.append("- контракт не читается: операции с приложением не сверены")
        report.problems.append(
            "Контракт не читается или в нём нет операций: операции с приложением не сверены. "
            "Сначала исправьте контракт — его замечания в проверке «Документ проектирования»."
        )
    if base is not None:
        check_existing(report, base, openapi)
        report.problems.extend(
            f"Существующая операция изменилась: {item}." for item in report.existing_changed
        )
    report.tests = read_tests(args.tests, report.problems)
    if not args.tests.is_dir():
        report.missing_inputs = True
    check_scenarios(report, document)
    results_exist = args.base_results.exists()
    if results_exist:
        read_junit(args.base_results, report)
    check_mandatory_on_base(report, results_exist)
    check_tests_kept(report, args.base_tests, args.tests)


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Проверить реализацию по документу и контракту.")
    commands = root.add_subparsers(dest="command", required=True)

    commands.add_parser("openapi", help="описание API приложения в JSON")

    files = commands.add_parser("files", help="файлы тестов сценариев")
    files.add_argument("--document", type=Path, required=True)
    files.add_argument("--tests", type=Path, default=Path("tests"))

    check = commands.add_parser("check", help="проверки без модели")
    check.add_argument("--document", type=Path, required=True)
    check.add_argument("--contract", type=Path, required=True)
    check.add_argument("--openapi", type=Path, required=True, help="JSON описания API приложения")
    check.add_argument("--base-openapi", type=Path, required=True, help="JSON описания API master")
    check.add_argument("--tests", type=Path, default=Path("tests"))
    check.add_argument("--base-tests", type=Path, required=True, help="каталог tests/ master")
    check.add_argument(
        "--base-results", type=Path, required=True, help="JUnit XML прогона тестов на master"
    )
    check.add_argument("--facts", type=Path, help="записать факты в файл")
    check.add_argument("--problems", type=Path, help="записать замечания в файл для бота")

    changes = commands.add_parser("changes", help="раздел «Изменения контракта»")
    changes.add_argument("--document", type=Path, required=True)
    changes.add_argument("--changed", action="store_true", help="документ или контракт изменились")
    changes.add_argument("--facts", type=Path)
    return root


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    if args.command == "openapi":
        print(json.dumps(dump_openapi(), ensure_ascii=False, indent=1))
        return 0
    if args.command == "files":
        return run_files(args)
    report = Report()
    if args.command == "check":
        run_check(args, report)
        ok, bad = "Реализация в порядке.", "Реализация не проходит проверку:"
    else:
        document = read_text(args.document, "Документ проектирования", report) or ""
        check_changes(document, args.changed, report)
        ok, bad = "Замечаний нет.", "Есть замечания:"
    if args.facts:
        lines = facts(report).split("\n") if args.command == "check" else list(report.facts)
        Path(args.facts).write_text("\n".join(lines) + "\n", encoding="utf-8")
    if getattr(args, "problems", None):
        listed = "\n".join(
            f"{number}. {problem}" for number, problem in enumerate(report.problems, start=1)
        )
        Path(args.problems).write_text(listed + "\n" if listed else "", encoding="utf-8")
    if not report.problems:
        print(ok)
        return 0
    print(bad)
    for number, problem in enumerate(report.problems[:MAX_REPORTED], start=1):
        print(f" {number}. {problem}")
    if len(report.problems) > MAX_REPORTED:
        print(f" … и ещё {len(report.problems) - MAX_REPORTED}.")
    return 2 if report.missing_inputs else 1


if __name__ == "__main__":
    sys.exit(main())
