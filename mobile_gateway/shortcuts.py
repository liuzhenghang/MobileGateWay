import json
import re
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from .control import key_report


FKEYS = {f"F{i}" for i in range(1, 13)}
SYSTEM_KEYS = {"Home", "AppSwitcher"}


class ShortcutInput(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    key: str = Field(min_length=1, max_length=20)
    modifiers: set[str] = Field(default_factory=set, max_length=4)
    trigger: str | None = None

    @field_validator("name")
    @classmethod
    def normalize_label(cls, value):
        if not value.strip():
            raise ValueError("Provide a shortcut name")
        return value.strip()

    @model_validator(mode="after")
    def validate_mapping(self):
        if self.trigger is not None and self.trigger not in FKEYS:
            raise ValueError("Browser trigger must be F1 through F12")
        if self.key in SYSTEM_KEYS:
            if self.modifiers:
                raise ValueError("System buttons do not take modifiers")
            return self
        try:
            key_report(self.key, self.modifiers)
        except KeyError as exc:
            raise ValueError("Unsupported modifier") from exc
        return self


class Shortcut(ShortcutInput):
    id: str

    @field_validator("id")
    @classmethod
    def validate_id(cls, value):
        if not re.fullmatch(r"[a-z0-9-]{1,32}", value):
            raise ValueError("Invalid shortcut ID")
        return value


class ShortcutStore:
    def __init__(self, path: Path):
        self.path = path
        if path.exists():
            entries = [Shortcut.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]
        else:
            entries = [Shortcut(id="spotlight", name="聚焦搜索", key="Space", modifiers={"Meta"})]
        self.entries = {entry.id: entry for entry in entries}

    def _save(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = self.path.with_suffix(".tmp")
        payload = [entry.model_dump(mode="json") for entry in entries.values()]
        pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(self.path)
        self.entries = entries

    def put(self, shortcut, shortcut_id=None):
        if shortcut_id is None and len(self.entries) >= 32:
            raise ValueError("At most 32 custom shortcuts are supported")
        for entry in self.entries.values():
            if entry.id != shortcut_id and shortcut.trigger and entry.trigger == shortcut.trigger:
                raise ValueError("This function key is already assigned")
        entry = Shortcut(id=shortcut_id or uuid4().hex, **shortcut.model_dump())
        self._save({**self.entries, entry.id: entry})
        return entry

    def remove(self, shortcut_id):
        self._save({key: entry for key, entry in self.entries.items() if key != shortcut_id})
