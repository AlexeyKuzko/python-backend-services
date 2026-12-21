"""Общие query-параметры списков ролей и истории входов."""

from fastapi import Query


class PaginationParams:
    """Единые значения по умолчанию и границы PostgreSQL bigint."""

    def __init__(
        self,
        limit: int = Query(default=20, ge=1, le=100,
                           description="Размер страницы"),
        offset: int = Query(default=0, ge=0, le=2**63 - 1,
                            description="Число пропущенных записей"),
    ):
        """Сохранить проверенные FastAPI параметры."""
        self.limit = limit
        self.offset = offset
