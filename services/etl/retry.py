from __future__ import annotations

import logging
import time
from collections.abc import Callable
from functools import wraps
from typing import Any

logger = logging.getLogger(__name__)


def backoff(
    *,
    exceptions: tuple[type[Exception], ...],
    start_sleep_time: float = 0.1,
    factor: float = 2,
    border_sleep_time: float = 10,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Retry a callable with bounded exponential delays."""

    def decorator(function: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            sleep_time = start_sleep_time
            while True:
                try:
                    return function(*args, **kwargs)
                except exceptions as error:
                    logger.warning(
                        "%s failed with %s; retrying in %.2f seconds",
                        function.__qualname__,
                        type(error).__name__,
                        sleep_time,
                    )
                    time.sleep(sleep_time)
                    sleep_time = min(
                        sleep_time * factor,
                        border_sleep_time,
                    )

        return wrapper

    return decorator
