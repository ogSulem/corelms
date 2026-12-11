"""Шифрование секретов, которые администратор задаёт в интерфейсе.

Значения хранятся зашифрованными (Fernet: AES-128-CBC + HMAC). Ключ берётся
из ``SETTINGS_ENCRYPTION_KEY``, а если он не задан — из ``JWT_SECRET_KEY``.
Поэтому смена JWT-секрета обесценивает сохранённые токены, если отдельный ключ
настроек не задан: слой сообщает об этом состоянии вместо падения, и
администратор просто вводит токен заново.
"""
from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

log = logging.getLogger(__name__)

PREFIX = "enc:v1:"
_DERIVATION_CONTEXT = b"corelms/app-settings/v1:"


class SecretDecryptError(ValueError):
    """Сохранённое значение не расшифровывается текущим ключом."""


def _fernet() -> Fernet:
    material = (settings.settings_encryption_key or settings.jwt_secret_key or "").strip()
    if not material:
        raise SecretDecryptError("settings encryption key is not configured")
    digest = hashlib.sha256(_DERIVATION_CONTEXT + material.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return PREFIX + _fernet().encrypt(raw.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not raw.startswith(PREFIX):
        # Values copied from the legacy Redis store or a manual migration.
        return raw
    try:
        return _fernet().decrypt(raw[len(PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise SecretDecryptError("stored secret cannot be decrypted") from exc
