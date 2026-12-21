from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    body: Any
    headers: dict[str, str]
