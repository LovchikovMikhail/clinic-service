"""Ошибки предметной области без зависимости от HTTP и HTML."""


class NotFoundError(LookupError):
    """Запрошенная сущность не существует."""


class ConflictError(ValueError):
    """Операция противоречит текущему состоянию данных."""


class DepartmentIssue(Exception):
    def __init__(self, code: str, detail: str, field: str | None = None):
        super().__init__(detail)
        self.code = code
        self.field = field
