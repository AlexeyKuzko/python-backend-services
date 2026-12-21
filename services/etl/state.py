from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from copy import deepcopy
from pathlib import Path
from typing import Any


class BaseStorage(ABC):
    @abstractmethod
    def save_state(self, state: dict[str, Any]) -> None:
        pass

    @abstractmethod
    def retrieve_state(self) -> dict[str, Any]:
        pass


class JsonFileStorage(BaseStorage):
    def __init__(self, file_path: str | Path) -> None:
        self.file_path = Path(file_path)

    def save_state(self, state: dict[str, Any]) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.file_path.with_suffix(f"{self.file_path.suffix}.tmp")
        with temporary_path.open("w", encoding="utf-8") as state_file:
            json.dump(
                state,
                state_file,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            state_file.flush()
            os.fsync(state_file.fileno())
        os.replace(temporary_path, self.file_path)

    def retrieve_state(self) -> dict[str, Any]:
        if not self.file_path.exists():
            return {}
        with self.file_path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
        if not isinstance(state, dict):
            raise TypeError("ETL state must be a JSON object")
        return state


class State:
    def __init__(self, storage: BaseStorage) -> None:
        self.storage = storage
        self._state = storage.retrieve_state()

    def set_state(self, key: str, value: Any) -> None:
        updated = {**self._state, key: deepcopy(value)}
        self.storage.save_state(updated)
        self._state = updated

    def reset(self) -> None:
        self.storage.save_state({})
        self._state = {}

    def get_state(self, key: str) -> Any | None:
        return deepcopy(self._state.get(key))
