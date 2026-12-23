"""Проверка документа проектирования и контракта API, сбор фактов для бота.

Документ — Markdown: разделы и таблица сценариев. Контракт — спецификация OpenAPI
новых операций: её проверяет стандартный валидатор, а поверх — правила курса.
Смысл оценивают преподаватель и бот.

    python .github/scripts/design_check.py docs/design/departments.md docs/design/departments.openapi.yaml
    python .github/scripts/design_check.py docs/design/departments.md docs/design/departments.openapi.yaml --facts

Код возврата: 0 — замечаний нет, 1 — есть замечания, 2 — файл не прочитан.
С ключом --facts печатает только факты и возвращает 0, если файлы прочитаны.
Зависимости: openapi-spec-validator, jsonschema, PyYAML.
"""

import argparse
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from jsonschema.exceptions import ValidationError
from jsonschema.validators import Draft202012Validator
from openapi_spec_validator import validate

DOC_TEMPLATE = "docs/design/template.md"
SPEC_TEMPLATE = "docs/design/template.openapi.yaml"
DOC_SECTIONS = ("Требования и допущения", "Модель данных", "Контракты API", "Сценарии проверки")
FREE_FORM_SECTIONS = DOC_SECTIONS[:3]
SCENARIO_HEADER = "| ID | Сценарий | Операции | Правило | Ожидаемый результат |"
SCENARIO_COLUMNS = ("id", "операции", "правило", "ожидаемый результат")
LABELS = {
    "id": "ID",
    "операции": "Операции",
    "правило": "Правило",
    "ожидаемый результат": "Ожидаемый результат",
}
DEFAULT_RULES = ("П1", "П2", "П3", "П4")
DEFAULT_MIN_OPERATIONS = 6
METHODS = ("get", "post", "put", "patch", "delete")
API_PREFIX = "/api/"
EXAMPLES_VERSION = "3.1"  # С этой версии схемы — обычный JSON Schema, примеры сверяем с ними.
MIN_SECTION_CHARS = 40
MAX_REPORTED = 40

# Операции, которые уже есть в JSON API. Контракт описывает только новые.
# Список сверяется с приложением тестом test_existing_operations_match_app.
EXISTING_OPERATIONS = frozenset(
    (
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
    )
)

COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
PLACEHOLDER = "{{"
HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"(`{3,}|~{3,})")
RULE = re.compile(r"П\d+", re.IGNORECASE)
STATUS = re.compile(r"(?<!\d)[1-5]\d{2}(?!\d)")
PATH_PARAMETER = re.compile(r"\{[^{}]+\}")
NO_RULE = frozenset(("", "—", "–", "-", "нет"))


@dataclass
class Heading:
    line: int  # Номер строки с единицы.
    level: int
    title: str


@dataclass
class Table:
    header: list[str]
    rows: list[list[str]]
    line: int  # Номер строки с заголовком.


@dataclass
class Structure:
    headings: list[Heading] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    fenced: set[int] = field(default_factory=set)  # Строки внутри блоков кода.


@dataclass
class Scenario:
    id: str = ""
    rule: str = ""
    expected: str = ""
    operations: list[str] = field(default_factory=list)
    line: int = 0

    @property
    def label(self) -> str:
        return f"Сценарий {self.id}" if self.id else f"Сценарий (строка {self.line})"

    @property
    def rules(self) -> list[str]:
        return self.rule.split(", ") if self.rule else []


@dataclass
class Operation:
    method: str
    path: str
    data: dict = field(repr=False)
    operation_id: str = ""
    line: int = 0

    @property
    def label(self) -> str:
        if self.operation_id:
            return f"Операция {self.operation_id}"
        return f"Операция {self.method.upper()} {self.path}"

    @property
    def responses(self) -> dict:
        responses = self.data.get("responses")
        return responses if isinstance(responses, dict) else {}

    @property
    def success(self) -> list[str]:
        return [code for code in self.responses if code.startswith("2")]

    @property
    def errors(self) -> list[str]:
        return [code for code in self.responses if code[:1] in "45"]

    @property
    def has_request_body(self) -> bool:
        return isinstance(self.data.get("requestBody"), dict)

    @property
    def responses_without_example(self) -> list[str]:
        """Ответы, у которых объявлено тело, но нет примера."""
        return [
            code
            for code in (*self.success, *self.errors)
            if content_of(self.responses[code]) and not self.pairs(self.responses[code])
        ]

    def pairs(self, container: object) -> list[tuple[object, object]]:
        """Пары (схема, пример) для сравнения примеров со схемами."""
        return [
            (media.get("schema"), example)
            for media in content_of(container).values()
            for example in examples_of(media)
        ]

    @property
    def has_request_example(self) -> bool:
        return bool(self.pairs(self.data.get("requestBody")))

    @property
    def has_success_example(self) -> bool:
        return any(self.pairs(self.responses[code]) for code in self.success)

    @property
    def has_error_example(self) -> bool:
        return any(self.pairs(self.responses[code]) for code in self.errors)


@dataclass
class Report:
    rules: tuple[str, ...]
    sections: dict[str, bool] = field(default_factory=dict)
    operations: list[Operation] = field(default_factory=list)
    scenarios: list[Scenario] = field(default_factory=list)
    schemas: list[str] = field(default_factory=list)
    spec_version: str = ""
    filled_lines: int = 0
    chars: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def covered_rules(self) -> set[str]:
        return {rule for scenario in self.scenarios for rule in scenario.rules}


def normalize(title: str) -> str:
    """Заголовок без номера и регистра: «2. Модель данных» совпадает с «Модель данных»."""
    title = re.sub(r"^\d+[.)]\s*", "", title.strip())
    return re.sub(r"\s+", " ", title).casefold().replace("ё", "е").rstrip(":.")


def plural(count: int, one: str, few: str, many: str) -> str:
    """Русская форма счёта: 1 строка, 2 строки, 5 строк, 21 строка."""
    if count % 100 in (11, 12, 13, 14):
        return many
    if count % 10 == 1:
        return one
    return few if count % 10 in (2, 3, 4) else many


def strip_comments(text: str) -> str:
    """Подсказки в HTML-комментариях не учитываются; строки сохраняют номера."""
    return COMMENT.sub(lambda match: "\n" * match.group().count("\n"), text)


def placeholders(text: str, fenced: Iterable[int] = ()) -> list[int]:
    """Номера строк с незаполненной заглушкой {{…}} вне блоков кода."""
    return [
        number
        for number, line in enumerate(text.split("\n"), start=1)
        if PLACEHOLDER in line and number not in fenced
    ]


# --- Markdown -----------------------------------------------------------------------------------


def split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line)]


def is_separator(line: str) -> bool:
    cells = split_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{1,}:?", cell) for cell in cells)


def parse_markdown(lines: list[str]) -> Structure:
    """Заголовки и таблицы вне блоков кода, а также номера строк блоков кода."""
    structure = Structure()
    index = 0
    while index < len(lines):
        line = lines[index]
        marker = FENCE.match(line.lstrip())
        if marker:
            closing = marker.group(1)[0] * len(marker.group(1))
            index += 1
            while index < len(lines) and not lines[index].lstrip().startswith(closing):
                structure.fenced.add(index + 1)
                index += 1
            index += 1
            continue
        heading = HEADING.match(line)
        if heading:
            structure.headings.append(Heading(index + 1, len(heading.group(1)), heading.group(2)))
        elif (
            line.lstrip().startswith("|")
            and index + 1 < len(lines)
            and is_separator(lines[index + 1])
        ):
            end = index + 2
            while end < len(lines) and lines[end].lstrip().startswith("|"):
                end += 1
            header = split_row(line)
            structure.tables.append(
                Table(header, [split_row(row) for row in lines[index + 2 : end]], index + 1)
            )
            index = end
            continue
        index += 1
    return structure


def column_index(header: list[str]) -> dict[str, int]:
    """Нормализованное имя колонки → её позиция; при повторе имени берётся первая."""
    columns: dict[str, int] = {}
    for position, cell in enumerate(header):
        columns.setdefault(normalize(cell), position)
    return columns


def find_table(tables: list[Table], body: range | None, keys: Iterable[str]) -> Table | None:
    """Первая таблица раздела, в заголовке которой есть все нужные колонки."""
    if body is None:
        return None
    return next(
        (
            table
            for table in tables
            if table.line in body and all(key in column_index(table.header) for key in keys)
        ),
        None,
    )


def missing_columns(columns: dict[str, int], required: Iterable[str]) -> str:
    return ", ".join(f"«{LABELS[key]}»" for key in required if key not in columns)


def section_bodies(headings: list[Heading], count: int, report: Report) -> dict[str, range]:
    """Тела обязательных разделов документа: номер строки заголовка + 1 … до следующего."""
    bodies: dict[str, range] = {}
    for title in DOC_SECTIONS:
        found = [heading for heading in headings if normalize(heading.title) == normalize(title)]
        report.sections[title] = bool(found)
        if not found:
            report.problems.append(f"Нет раздела «{title}».")
            continue
        first = found[0]
        if len(found) > 1:
            numbers = ", ".join(str(heading.line) for heading in found)
            report.problems.append(
                f"Раздел «{title}» встречается несколько раз (строки {numbers}). Оставьте один."
            )
        end = next(
            (h.line for h in headings if h.line > first.line and h.level <= first.level),
            count + 1,
        )
        bodies[title] = range(first.line + 1, end)
    return bodies


def check_document(text: str, operations: list[Operation], report: Report) -> None:
    text = strip_comments(text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n"))
    lines = text.split("\n")
    structure = parse_markdown(lines)
    report.filled_lines = sum(1 for line in lines if line.strip())
    report.chars = len(re.sub(r"\s+", "", text))
    bodies = section_bodies(structure.headings, len(lines), report)

    marks = placeholders(text, structure.fenced)
    for title, body in bodies.items():
        inside = [number for number in marks if number in body]
        if inside:
            shown = ", ".join(str(number) for number in inside[:5])
            if len(inside) > 5:
                shown += "…"
            word = "строка" if len(inside) == 1 else "строки"
            report.problems.append(
                f"В разделе «{title}» осталась незаполненная заглушка {{{{…}}}} ({word} {shown})."
            )
    for title in FREE_FORM_SECTIONS:
        body = bodies.get(title)
        if body is None:
            continue
        content = "".join(lines[number - 1] for number in body if number not in structure.fenced)
        if len(re.sub(r"[\s|#*-]", "", content)) < MIN_SECTION_CHARS:
            report.problems.append(f"Раздел «{title}» пуст или почти пуст.")

    body = bodies.get("Сценарии проверки")
    if body is not None:
        table = find_table(structure.tables, body, ("правило", "ожидаемый результат"))
        if table is None:
            report.problems.append(
                "В разделе «Сценарии проверки» нет таблицы сценариев. "
                f"Образец заголовка: {SCENARIO_HEADER}"
            )
        else:
            read_scenarios(table, operations, report)


def read_scenarios(table: Table, operations: list[Operation], report: Report) -> None:
    columns = column_index(table.header)
    missing = missing_columns(columns, SCENARIO_COLUMNS)
    if missing:
        report.problems.append(
            f"В таблице сценариев не хватает колонок: {missing}. "
            f"Образец заголовка: {SCENARIO_HEADER}"
        )
        return
    known = {item.operation_id for item in operations if item.operation_id}
    seen: set[str] = set()
    used: set[str] = set()
    for offset, row in enumerate(table.rows):
        if not any(row):
            continue
        if len(row) != len(table.header):
            report.problems.append(
                f"Строка {table.line + 2 + offset} таблицы сценариев: "
                f"{len(row)} ячеек вместо {len(table.header)}."
            )
            continue
        scenario = Scenario(line=table.line + 2 + offset)
        scenario.id = row[columns["id"]]
        scenario.expected = row[columns["ожидаемый результат"]]
        cell = row[columns["правило"]].strip()
        tokens = list(dict.fromkeys(token.upper() for token in RULE.findall(cell)))
        scenario.rule = ", ".join(tokens)
        if cell.casefold() not in NO_RULE and not tokens:
            report.problems.append(
                f"{scenario.label}: в колонке «Правило» не распознан номер — "
                "укажите П1–П4 или прочерк."
            )
        if not scenario.expected:
            report.problems.append(f"{scenario.label}: не заполнен ожидаемый результат.")
        elif tokens and not any(
            400 <= int(code) <= 599 for code in STATUS.findall(scenario.expected)
        ):
            report.problems.append(
                f"{scenario.label}: в негативном сценарии назовите код ошибки, например 409."
            )
        scenario.operations = [
            item.strip()
            for item in re.split(r"[,;]", row[columns["операции"]])
            if item.strip() and item.strip() not in NO_RULE
        ]
        if known:
            unknown = sorted(set(scenario.operations) - known)
            if unknown:
                report.problems.append(
                    f"{scenario.label}: в «Операциях» нет такого operationId в спецификации: "
                    + ", ".join(unknown)
                    + "."
                )
        used.update(scenario.operations)
        report.scenarios.append(scenario)
        if not scenario.id:
            report.problems.append(f"Строка {scenario.line} таблицы сценариев: не заполнен ID.")
        elif scenario.id in seen:
            report.problems.append(f"{scenario.label}: ID повторяется.")
        seen.add(scenario.id)
    if not any(not scenario.rule and scenario.id for scenario in report.scenarios):
        report.problems.append(
            "Нет позитивного сценария: нужен успешный путь с прочерком в колонке «Правило»."
        )
    for rule in report.rules:
        if rule not in report.covered_rules:
            report.problems.append(
                f"Нет сценария на нарушение правила {rule}: нужен негативный сценарий с этим номером."
            )
    for item in operations:
        if item.operation_id and item.operation_id not in used:
            report.problems.append(
                f"{item.label} не входит ни в один сценарий: добавьте сценарий с этим operationId."
            )


# --- Спецификация OpenAPI -----------------------------------------------------------------------


def load_spec(text: str) -> tuple[object | None, list[str]]:
    """Читает YAML; вторым — замечания чтения, если файл не разобрался."""
    try:
        spec = yaml.safe_load(text)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None) or getattr(error, "context_mark", None)
        where = f" в строке {mark.line + 1}, колонке {mark.column + 1}" if mark else ""
        problem = getattr(error, "problem", None) or "синтаксическая ошибка"
        return None, [f"Спецификация не читается как YAML{where}: {problem}."]
    if spec is None:
        return None, ["Спецификация пуста: в файле нет YAML-документа."]
    return spec, []


def compose_lines(text: str) -> dict[str, int]:
    """«метод путь» → номер строки operationId: чтобы указывать место замечания."""
    lines: dict[str, int] = {}
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return lines
    if not isinstance(root, yaml.MappingNode):
        return lines

    def value_of(node: yaml.MappingNode, key: str) -> yaml.Node | None:
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
                return value_node
        return None

    paths = value_of(root, "paths")
    if not isinstance(paths, yaml.MappingNode):
        return lines
    for path_node, item in paths.value:
        if not isinstance(item, yaml.MappingNode):
            continue
        for method_node, operation in item.value:
            if not isinstance(operation, yaml.MappingNode):
                continue
            anchor = value_of(operation, "operationId") or path_node
            lines[f"{method_node.value} {path_node.value}"] = anchor.start_mark.line + 1
    return lines


def content_of(container: object) -> dict:
    """Медиатипы блока requestBody или ответа."""
    content = container.get("content") if isinstance(container, dict) else None
    return content if isinstance(content, dict) else {}


def examples_of(media: object) -> list[object]:
    """Примеры медиатипа: поле example или карта examples."""
    if not isinstance(media, dict):
        return []
    if "example" in media:
        return [media["example"]]
    named = media.get("examples")
    if isinstance(named, dict):
        return [
            item["value"] for item in named.values() if isinstance(item, dict) and "value" in item
        ]
    return []


def read_operations(spec: object, lines: dict[str, int]) -> list[Operation]:
    """Операции спецификации без оценки: они нужны для фактов даже при замечаниях."""
    paths = spec.get("paths") if isinstance(spec, dict) else None
    operations = []
    for path, item in paths.items() if isinstance(paths, dict) else []:
        if not isinstance(item, dict):
            continue
        for method, data in item.items():
            if method in METHODS and isinstance(data, dict):
                operations.append(
                    Operation(
                        method,
                        str(path),
                        data,
                        str(data.get("operationId") or ""),
                        lines.get(f"{method} {path}", 0),
                    )
                )
    return operations


def stringify_codes(spec: object) -> None:
    """Коды ответов без кавычек YAML читает как числа: приводим к строкам до проверки."""
    paths = spec.get("paths") if isinstance(spec, dict) else None
    for item in paths.values() if isinstance(paths, dict) else []:
        if not isinstance(item, dict):
            continue
        for data in item.values():
            responses = data.get("responses") if isinstance(data, dict) else None
            if isinstance(responses, dict):
                data["responses"] = {str(code): value for code, value in responses.items()}


def resolve_pointer(pointer: object, spec: dict) -> object | None:
    """Локальная ссылка вида #/components/schemas/Note → фрагмент спецификации."""
    if not isinstance(pointer, str) or not pointer.startswith("#/"):
        return None
    target: object = spec
    for segment in pointer[2:].split("/"):
        segment = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict):
            target = target.get(segment)
        elif isinstance(target, list) and segment.isdigit() and int(segment) < len(target):
            target = target[int(segment)]
        else:
            return None
    return target


def dereference(schema: object, spec: dict, depth: int = 0) -> object:
    """Подставляет схемы вместо локальных $ref, чтобы пример сверялся с полной схемой."""
    if depth > 20:
        return schema
    if isinstance(schema, list):
        return [dereference(item, spec, depth + 1) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        target = resolve_pointer(schema["$ref"], spec)
        if target is not None:
            return dereference(target, spec, depth + 1)
    return {key: dereference(value, spec, depth + 1) for key, value in schema.items()}


def check_examples(spec: dict, operations: list[Operation], report: Report) -> None:
    """Примеры обязаны соответствовать своим схемам, а пример ошибки — иметь detail."""

    def compare(schema: object, example: object, what: str) -> None:
        if schema is None:
            return
        try:
            Draft202012Validator(dereference(schema, spec)).validate(example)
        except ValidationError as error:
            place = "/".join(str(part) for part in error.absolute_path) or "корень"
            report.problems.append(
                f"{what}: пример не соответствует схеме — {error.message} (в примере: {place})."
            )
        except Exception as error:  # Неразрешённая или циклическая ссылка $ref.
            report.problems.append(f"{what}: не удалось сверить пример со схемой — {error}.")

    for item in operations:
        if item.has_request_body:
            for schema, example in item.pairs(item.data["requestBody"]):
                compare(schema, example, f"{item.label}, запрос")
        for code in (*item.success, *item.errors):
            for schema, example in item.pairs(item.responses[code]):
                compare(schema, example, f"{item.label}, ответ {code}")
        for code in item.errors:
            for _, example in item.pairs(item.responses[code]):
                if not isinstance(example, dict) or "detail" not in example:
                    report.problems.append(
                        f"{item.label}, ответ {code}: пример ошибки должен быть объектом с ключом "
                        "detail — так оформлены ошибки существующего API."
                    )


def report_placeholders(marks: list[int], where: str, report: Report) -> None:
    shown = ", ".join(str(number) for number in marks[:8])
    if len(marks) > 8:
        shown += "…"
    word = "строка" if len(marks) == 1 else "строки"
    report.problems.append(
        f"В {where} остались незаполненные заглушки {{{{…}}}} ({word} {shown}). "
        "Замените их своим содержанием."
    )


def check_spec(text: str, report: Report, min_operations: int) -> list[Operation]:
    # Заглушки проверяем до разбора YAML: с ними файл может не читаться или читать странно.
    marks = placeholders(text)
    if marks:
        report_placeholders(marks, "спецификации", report)
        return []
    spec, problems = load_spec(text)
    report.problems.extend(problems)
    lines = compose_lines(text)
    if spec is None:
        return []
    operations = read_operations(spec, lines)
    report.operations = operations
    if not isinstance(spec, dict):
        report.problems.append(
            "Спецификация должна быть объектом OpenAPI и начинаться с openapi: 3.1.0."
        )
        return operations
    report.spec_version = str(spec.get("openapi", ""))
    components = spec.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else None
    report.schemas = sorted(schemas) if isinstance(schemas, dict) else []

    stringify_codes(spec)
    try:
        validate(spec)
    except ValidationError as error:
        place = "/".join(str(part) for part in error.absolute_path) or "корень"
        report.problems.append(
            f"Спецификация не проходит стандартную проверку OpenAPI: {error.message} (место: {place})."
        )
        return operations
    except Exception as error:  # Ссылки $ref и другие ошибки валидатора.
        report.problems.append(f"Спецификация не проходит стандартную проверку OpenAPI: {error}.")
        return operations

    if len(operations) < min_operations:
        report.problems.append(
            f"В спецификации {len(operations)} "
            f"{plural(len(operations), 'операция', 'операции', 'операций')}, а нужно не меньше "
            f"{min_operations}: не все действия администратора покрыты."
        )
    for item in operations:
        at = f" (строка {item.line})" if item.line else ""
        if not item.path.startswith(API_PREFIX):
            report.problems.append(
                f"{item.label}: путь должен начинаться с {API_PREFIX} — там живёт JSON API."
            )
        if not item.operation_id:
            report.problems.append(
                f"{item.label}{at}: нет operationId — по нему сценарии ссылаются на операцию."
            )
        if not item.success:
            report.problems.append(f"{item.label}: нет ответа с кодом успеха 2xx.")
        if not item.errors:
            report.problems.append(f"{item.label}: нет ответа с кодом ошибки 4xx.")
        if item.has_request_body and not item.has_request_example:
            report.problems.append(f"{item.label}: нет примера тела запроса.")
        for code in item.responses_without_example:
            report.problems.append(f"{item.label}: нет примера ответа {code}.")
        if item.errors and not item.has_error_example:
            report.problems.append(f"{item.label}: нет примера ответа с ошибкой.")
        if (item.method, PATH_PARAMETER.sub("{}", item.path)) in EXISTING_OPERATIONS:
            report.problems.append(
                f"{item.label}: операция уже существует в API. Контракт описывает только новые; "
                "изменение существующей опишите словами в разделе «Контракты API»."
            )
    if report.spec_version.startswith(EXAMPLES_VERSION):
        check_examples(spec, operations, report)
    else:
        report.problems.append(
            f"Версия OpenAPI {report.spec_version or 'не указана'}: укажите openapi: 3.1.0 — "
            "в той же версии FastAPI описывает текущий API."
        )
    return operations


def check(
    document: str,
    spec: str,
    *,
    rules: tuple[str, ...] = DEFAULT_RULES,
    min_operations: int = DEFAULT_MIN_OPERATIONS,
) -> Report:
    report = Report(rules=rules)
    operations = check_spec(spec, report, min_operations)
    check_document(document, operations, report)
    return report


def facts(report: Report, document: str, spec: str) -> str:
    """Разобранные операции и сценарии для промпта бота: модель получает факты, а не пересказ."""

    def state(present: object) -> str:
        return "есть" if present else "нет"

    out = [
        f"- Документ: {document}; непустых строк: {report.filled_lines}; знаков без пробелов: {report.chars}",
        "- Разделы: "
        + "; ".join(f"«{title}» — {state(present)}" for title, present in report.sections.items()),
        f"- Спецификация: {spec}; OpenAPI {report.spec_version or '?'}; операций: {len(report.operations)}; "
        f"схемы: {', '.join(report.schemas) or '—'}",
    ]
    for item in report.operations:
        out.append(
            f"  - {item.method.upper()} {item.path} → {item.operation_id or '?'}: "
            f"успех {', '.join(item.success) or '—'}; ошибки {', '.join(item.errors) or '—'}; "
            f"примеры — запрос: {state(item.has_request_example)}, успех: {state(item.has_success_example)}, "
            f"ошибка: {state(item.has_error_example)}"
        )
    positive = [item.id for item in report.scenarios if item.id and not item.rule]
    out.append(
        f"- Сценариев: {len(report.scenarios)}, из них без номера правила: {len(positive)} "
        f"({', '.join(positive) or '—'})"
    )
    for rule in (*report.rules, *sorted(report.covered_rules - set(report.rules))):
        ids = [item.id for item in report.scenarios if item.id and rule in item.rules]
        out.append(f"  - {rule}: {', '.join(ids) or 'нет сценария'}")
    out.append(
        "- Замечаний проверки: " + ("нет" if not report.problems else str(len(report.problems)))
    )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(
        description="Проверить документ проектирования и контракт API."
    )
    parser.add_argument("document", type=Path, help="Markdown, например docs/design/departments.md")
    parser.add_argument(
        "spec", type=Path, help="OpenAPI, например docs/design/departments.openapi.yaml"
    )
    parser.add_argument(
        "--facts", action="store_true", help="вывести разобранные операции и сценарии для бота"
    )
    parser.add_argument(
        "--rules", default=",".join(DEFAULT_RULES), help="номера правил через запятую"
    )
    parser.add_argument("--min-operations", type=int, default=DEFAULT_MIN_OPERATIONS)
    args = parser.parse_args(argv)
    for path, template, what in (
        (args.document, DOC_TEMPLATE, "Документ проектирования"),
        (args.spec, SPEC_TEMPLATE, "Контракт API"),
    ):
        if not path.exists():
            print(f"{what} не найден: {path}. Скопируйте {template} в этот путь и заполните.")
            return 2
    texts = {}
    for path in (args.document, args.spec):
        try:
            texts[path] = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            print(f"Файл не прочитан: {path}: {error}", file=sys.stderr)
            return 2
    rules = tuple(rule.strip().upper() for rule in args.rules.split(",") if rule.strip())
    report = check(
        texts[args.document],
        texts[args.spec],
        rules=rules,
        min_operations=args.min_operations,
    )
    names = (args.document.as_posix(), args.spec.as_posix())
    if args.facts:
        # Режим фактов для бота: код возврата говорит только о том, что файлы прочитаны.
        print(facts(report, *names))
        return 0
    if report.problems:
        print(f"Документ проектирования и контракт не проходят проверку: {names[0]}, {names[1]}")
        for number, problem in enumerate(report.problems[:MAX_REPORTED], start=1):
            print(f" {number}. {problem}")
        if len(report.problems) > MAX_REPORTED:
            print(f" … и ещё {len(report.problems) - MAX_REPORTED}.")
        print(f"Образцы: {DOC_TEMPLATE} и {SPEC_TEMPLATE}")
        return 1
    print(
        f"Документ и контракт в порядке: операций {len(report.operations)}, "
        f"сценариев {len(report.scenarios)}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
