"""Точка совместимости для устаревших заданий миграции, уже попавших в очередь."""
from __future__ import annotations


def migrate_legacy_submodule_content_job(*, limit: int = 200) -> dict:
    # Текст теперь в транзакционной записи урока. Позиционные ключи S3 после
    # перестановки перезаписывают материал, поэтому старый мигратор не запускается.
    return {"ok": True, "migrated": 0, "errors": 0, "remaining_count": 0, "finished": True,
            "skipped": "deprecated: edit lesson content in the module editor"}
