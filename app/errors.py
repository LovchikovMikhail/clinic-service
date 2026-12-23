"""Ошибки предметной области без зависимости от HTTP и HTML."""

from datetime import datetime


class NotFoundError(LookupError):
    """Запрошенная сущность не существует."""


class ConflictError(ValueError):
    """Операция противоречит текущему состоянию данных."""


class ScheduleValidationError(ValueError):
    """Ошибка расписания, которую нужно показать у конкретного поля формы."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class ScheduleConflictError(ConflictError):
    """Новый интервал пересекается с существующими слотами врача."""

    def __init__(self, intervals: list[tuple[datetime, datetime]]) -> None:
        super().__init__("У врача уже есть расписание на это время.")
        self.intervals = intervals


class DepartmentIssue(Exception):
    def __init__(self, code: str, detail: str, field: str | None = None):
        super().__init__(detail)
        self.code = code
        self.field = field
