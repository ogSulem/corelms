"""Настройки приложения, которые администратор правит в интерфейсе.

Любая интеграция разрешается одинаково:

1. значения, сохранённые здесь (база, секреты зашифрованы);
2. старые оверрайды Redis (``runtime:llm`` / ``runtime:s3``) для обновления;
3. окружение процесса (``OPENROUTER_*``, ``SALES_LINKS_*``, ``S3_*``).

Значение разрешается в том процессе, которому оно нужно, поэтому воркеры RQ
видят токен, сохранённый в интерфейсе, без перезапуска. Открытый секрет API не
возвращает никогда.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.redis_client import get_redis
from app.core.secrets import SecretDecryptError, decrypt_secret, encrypt_secret
from app.core.timeutil import utc_iso
from app.db.session import SessionLocal
from app.models.app_setting import AppSetting

log = logging.getLogger(__name__)

AI_KEY = "ai"
SALES_KEY = "sales"
STORAGE_KEY = "storage"
PLATFORM_KEY = "platform"

LEGACY_STORAGE_KEY = "runtime:s3"


class SettingsValidationError(ValueError):
    """Присланное значение недопустимо; роутеры превращают это в HTTP 422."""


@dataclass(frozen=True)
class AISettings:
    enabled: bool
    api_key: str
    base_url: str
    model: str
    http_referer: str
    app_title: str
    sources: dict[str, str]
    stored: bool
    updated_at: str | None
    token_error: bool
    # Параметры поведения: .env даёт стартовое значение, экран админки
    # переопределяет его для каждой генерации — значение читается при вызове.
    temperature: float = 0.4
    request_timeout: float = 120.0

    @property
    def token_present(self) -> bool:
        return bool(self.api_key)

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.api_key)


@dataclass(frozen=True)
class SalesSettings:
    spreadsheet_id: str
    service_account_json: str
    api_key: str
    sources: dict[str, str]
    stored: bool
    updated_at: str | None
    credentials_error: str | None = None
    service_account_email: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.spreadsheet_id and (self.service_account_json or self.api_key))


@dataclass
class _RawSetting:
    value: dict = field(default_factory=dict)
    updated_at: str | None = None
    exists: bool = False


def mask_secret(value: str | None, *, keep: int = 4) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    if len(raw) <= keep * 2:
        return "•" * 8
    return raw[:keep] + "…" + raw[-keep:]


def _session(db: Session | None):
    return db if db is not None else SessionLocal()


def _read(db: Session | None, key: str) -> _RawSetting:
    session = _session(db)
    owns = db is None
    try:
        row = session.get(AppSetting, key)
        if row is None:
            return _RawSetting()
        try:
            value = json.loads(row.value or "{}")
        except (TypeError, ValueError):
            log.warning("app_settings: invalid JSON for %s", key)
            value = {}
        if not isinstance(value, dict):
            value = {}
        return _RawSetting(value=value, updated_at=utc_iso(row.updated_at) if row.updated_at else None, exists=True)
    except SQLAlchemyError:
        # Установка, где миграция 0024 ещё не применена, должна отдавать
        # контент из переменных окружения, а не 500 на каждом редакторе.
        log.warning("app_settings: table is unavailable; falling back to environment", exc_info=True)
        try:
            session.rollback()
        except Exception:
            pass
        return _RawSetting()
    finally:
        if owns:
            session.close()


def _write(db: Session, key: str, value: dict, *, actor_id) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value="{}")
        db.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    row.updated_at = datetime.now(timezone.utc)
    row.updated_by = actor_id
    # Сессии запросов работают с autoflush=False: новое значение должно быть
    # видно сразу при чтении, не дожидаясь коммита роутера.
    db.flush()


def delete_setting(db: Session, key: str) -> None:
    row = db.get(AppSetting, key)
    if row is not None:
        db.delete(row)
        db.flush()


def _text(value: object) -> str:
    return str(value or "").strip()


def _bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    raw = _text(value).lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return None


def _legacy_runtime_llm() -> dict[str, str]:
    env = _text(getattr(settings, "app_env", "")).lower()
    if env in {"prod", "production"} and not bool(getattr(settings, "allow_runtime_llm_overrides", False)):
        return {}
    try:
        raw = get_redis().hgetall("runtime:llm") or {}
    except Exception:
        log.debug("app_settings: legacy runtime:llm is unavailable", exc_info=True)
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        k = key.decode("utf-8") if isinstance(key, (bytes, bytearray)) else str(key)
        v = value.decode("utf-8", errors="ignore") if isinstance(value, (bytes, bytearray)) else str(value)
        out[k] = v.strip()
    return out


def _pick(name: str, db_value: object, runtime_value: object, env_value: object, sources: dict[str, str]) -> object:
    if db_value not in (None, ""):
        sources[name] = "database"
        return db_value
    if runtime_value not in (None, ""):
        sources[name] = "runtime"
        return runtime_value
    if env_value not in (None, ""):
        sources[name] = "environment"
        return env_value
    sources[name] = "none"
    return None


def _number(name: str, db_value: object, runtime_value: object, env_value: object,
            sources: dict[str, str], low: float, high: float, default: float) -> float:
    """Числовой параметр: база, затем runtime, затем .env; неверное значение — по умолчанию.

    Значение вне допустимого диапазона не доходит до сетевого вызова, поэтому
    опечатка (например, температура 40) не роняет каждую генерацию.
    """
    picked = _pick(name, db_value, runtime_value, env_value, sources)
    try:
        number = float(picked)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        sources[name] = "default"
        return default
    if number != number or number < low or number > high:
        sources[name] = "default"
        return default
    return number


def get_ai_settings(db: Session | None = None) -> AISettings:
    raw = _read(db, AI_KEY)
    value = raw.value
    runtime = _legacy_runtime_llm()
    sources: dict[str, str] = {}

    token_error = False
    db_token = ""
    if _text(value.get("api_key")):
        try:
            db_token = decrypt_secret(value.get("api_key"))
        except SecretDecryptError:
            token_error = True

    runtime_token = _text(runtime.get("openrouter_api_key"))
    env_token = _text(getattr(settings, "openrouter_api_key", ""))
    token = db_token or runtime_token or env_token
    if db_token:
        sources["api_key"] = "database"
    elif runtime_token:
        sources["api_key"] = "runtime"
    elif env_token:
        sources["api_key"] = "environment"
    elif token_error:
        sources["api_key"] = "unreadable"
    else:
        sources["api_key"] = "none"

    db_enabled = _bool(value.get("enabled"))
    runtime_enabled = _bool(runtime.get("openrouter_enabled"))
    env_enabled = bool(getattr(settings, "openrouter_enabled", False)) or bool(env_token)
    if db_enabled is not None:
        enabled, sources["enabled"] = db_enabled, "database"
    elif db_token:
        # Токен без явного флага (старый импорт, ручной SQL) означает, что
        # администратор хочет пользоваться генерацией.
        enabled, sources["enabled"] = True, "database"
    elif runtime_enabled is not None:
        enabled, sources["enabled"] = runtime_enabled, "runtime"
    else:
        enabled, sources["enabled"] = env_enabled, "environment"

    base_url = str(_pick("base_url", _text(value.get("base_url")), _text(runtime.get("openrouter_base_url")),
                         _text(getattr(settings, "openrouter_base_url", "")), sources) or "")
    model = str(_pick("model", _text(value.get("model")), _text(runtime.get("openrouter_model")),
                      _text(getattr(settings, "openrouter_model", "")), sources) or "")
    referer = str(_pick("http_referer", _text(value.get("http_referer")), _text(runtime.get("openrouter_http_referer")),
                        _text(getattr(settings, "openrouter_http_referer", "")), sources) or "")
    app_title = str(_pick("app_title", _text(value.get("app_title")), _text(runtime.get("openrouter_app_title")),
                          _text(getattr(settings, "openrouter_app_title", "")), sources) or "")
    temperature = _number("temperature", value.get("temperature"), None,
                          getattr(settings, "openrouter_temperature", 0.4), sources, 0.0, 2.0, 0.4)
    request_timeout = _number("request_timeout", value.get("request_timeout"), None,
                              getattr(settings, "openrouter_timeout_read", 120.0), sources, 5.0, 900.0, 120.0)

    return AISettings(
        enabled=bool(enabled),
        api_key=token,
        base_url=base_url.rstrip("/"),
        model=model,
        http_referer=referer,
        app_title=app_title,
        sources=sources,
        stored=raw.exists,
        updated_at=raw.updated_at,
        # A saved-but-unreadable token is only a problem when no fallback token exists.
        token_error=bool(token_error and not token),
        temperature=temperature,
        request_timeout=request_timeout,
    )


def _validate_http_url(value: str, *, field: str, allow_empty: bool = True) -> str:
    raw = _text(value)
    if not raw:
        if allow_empty:
            return ""
        raise SettingsValidationError(f"{field} обязателен")
    if len(raw) > 500:
        raise SettingsValidationError(f"{field} слишком длинный")
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError as exc:
        raise SettingsValidationError(f"{field}: некорректный URL") from exc
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise SettingsValidationError(f"{field}: разрешены только http(s) URL без логина и пароля")
    return raw.rstrip("/")


def save_ai_settings(
    db: Session,
    *,
    actor_id,
    enabled: bool,
    api_key: str | None = None,
    clear_api_key: bool = False,
    base_url: str = "",
    model: str = "",
    http_referer: str = "",
    app_title: str = "",
    temperature: float | None = None,
    request_timeout: float | None = None,
) -> AISettings:
    current = _read(db, AI_KEY)
    value = dict(current.value)
    value["enabled"] = bool(enabled)
    for key, raw in (("base_url", base_url), ("model", model), ("http_referer", http_referer), ("app_title", app_title)):
        cleaned = _text(raw)
        if len(cleaned) > (300 if key == "model" else 500 if key == "base_url" else 200):
            raise SettingsValidationError("Слишком длинное значение настройки")
        if cleaned:
            value[key] = cleaned
        else:
            value.pop(key, None)
    value["base_url"] = _validate_http_url(str(value.get("base_url") or ""), field="Адрес API")
    if value.get("http_referer"):
        value["http_referer"] = _validate_http_url(str(value["http_referer"]), field="HTTP-Referer")

    if clear_api_key:
        value.pop("api_key", None)
    elif api_key is not None and str(api_key).strip():
        raw = str(api_key).strip()
        if len(raw) > 4000:
            raise SettingsValidationError("Токен слишком длинный")
        if any(ch.isspace() for ch in raw):
            raise SettingsValidationError("Токен не должен содержать пробелы")
        value["api_key"] = encrypt_secret(raw)
    if not value.get("base_url"):
        value.pop("base_url", None)

    # Empty field → fall back to .env ("env задаёт начальные значения").
    if temperature is not None:
        try:
            temp = float(temperature)
        except (TypeError, ValueError) as exc:
            raise SettingsValidationError("Температура должна быть числом") from exc
        if not (0.0 <= temp <= 2.0):
            raise SettingsValidationError("Температура должна быть от 0 до 2")
        value["temperature"] = round(temp, 2)
    if request_timeout is not None:
        try:
            timeout = float(request_timeout)
        except (TypeError, ValueError) as exc:
            raise SettingsValidationError("Таймаут должен быть числом") from exc
        if not (5.0 <= timeout <= 900.0):
            raise SettingsValidationError("Таймаут должен быть от 5 до 900 секунд")
        value["request_timeout"] = int(timeout)
    _write(db, AI_KEY, value, actor_id=actor_id)
    # A token saved in the UI must win over a stale legacy Redis value.
    try:
        get_redis().delete("runtime:llm")
    except Exception:
        log.debug("app_settings: could not clear legacy runtime:llm", exc_info=True)
    return get_ai_settings(db)


def reset_ai_settings(db: Session) -> None:
    delete_setting(db, AI_KEY)
    try:
        get_redis().delete("runtime:llm")
    except Exception:
        log.debug("app_settings: could not clear legacy runtime:llm", exc_info=True)


def _parse_service_account(raw: str) -> dict:
    if not _text(raw):
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SettingsValidationError("JSON сервисного аккаунта не разобран. Скопируйте файл целиком.") from exc
    if not isinstance(data, dict) or not _text(data.get("client_email")) or not _text(data.get("private_key")):
        raise SettingsValidationError("В JSON нужны поля client_email и private_key сервисного аккаунта")
    return data


def get_sales_settings(db: Session | None = None) -> SalesSettings:
    raw = _read(db, SALES_KEY)
    value = raw.value
    sources: dict[str, str] = {}
    credentials_error = None
    service_email = None
    db_creds = ""
    if _text(value.get("service_account_json")):
        try:
            db_creds = decrypt_secret(value.get("service_account_json"))
        except SecretDecryptError:
            credentials_error = "Сохранённый ключ сервисного аккаунта не читается. Введите его заново."
    elif _text(value.get("credentials")):
        # Plain legacy/manual value: keep it usable, but new saves are encrypted.
        db_creds = _text(value.get("credentials"))
    db_api_key = ""
    if _text(value.get("api_key")):
        try:
            db_api_key = decrypt_secret(value.get("api_key"))
        except SecretDecryptError:
            credentials_error = credentials_error or "Сохранённый Google API key не читается. Введите его заново."

    env_creds = _text(getattr(settings, "sales_links_service_account_json", ""))
    env_api_key = _text(getattr(settings, "sales_links_google_api_key", ""))
    spreadsheet_id = str(_pick("spreadsheet_id", _text(value.get("spreadsheet_id")), "",
                               _text(getattr(settings, "sales_links_spreadsheet_id", "")), sources) or "")
    service_account_json = str(_pick("service_account_json", db_creds, "", env_creds, sources) or "")
    api_key = str(_pick("api_key", db_api_key, "", env_api_key, sources) or "")
    if service_account_json:
        try:
            service_email = _text(json.loads(service_account_json).get("client_email")) or None
        except (TypeError, ValueError):
            service_email = None
    return SalesSettings(
        spreadsheet_id=spreadsheet_id,
        service_account_json=service_account_json,
        api_key=api_key,
        sources=sources,
        stored=raw.exists,
        updated_at=raw.updated_at,
        credentials_error=credentials_error,
        service_account_email=service_email,
    )


def save_sales_settings(
    db: Session,
    *,
    actor_id,
    spreadsheet_id: str = "",
    service_account_json: str | None = None,
    api_key: str | None = None,
    clear_service_account: bool = False,
    clear_api_key: bool = False,
) -> SalesSettings:
    current = _read(db, SALES_KEY)
    value = dict(current.value)
    sid = _text(spreadsheet_id)
    if sid and not _valid_spreadsheet_id(sid):
        raise SettingsValidationError("Идентификатор таблицы указан неверно. Это часть ссылки между /d/ и /edit.")
    if sid:
        value["spreadsheet_id"] = sid
    else:
        value.pop("spreadsheet_id", None)

    if clear_service_account:
        value.pop("service_account_json", None)
        value.pop("credentials", None)
    elif service_account_json is not None and str(service_account_json).strip():
        _parse_service_account(str(service_account_json).strip())
        value["service_account_json"] = encrypt_secret(str(service_account_json).strip())
        value.pop("credentials", None)

    if clear_api_key:
        value.pop("api_key", None)
    elif api_key is not None and str(api_key).strip():
        raw = str(api_key).strip()
        if len(raw) > 4000 or any(ch.isspace() for ch in raw):
            raise SettingsValidationError("Google API key указан неверно")
        value["api_key"] = encrypt_secret(raw)

    _write(db, SALES_KEY, value, actor_id=actor_id)
    return get_sales_settings(db)


def reset_sales_settings(db: Session) -> None:
    delete_setting(db, SALES_KEY)


def _valid_spreadsheet_id(value: str) -> bool:
    import re
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value))


def ai_settings_payload(config: AISettings) -> dict:
    """Безопасное представление для администратора: сам токен не попадает никогда."""
    return {
        "configured": config.configured,
        "enabled": config.enabled,
        "api_key_present": config.token_present,
        "api_key_masked": mask_secret(config.api_key),
        "api_key_source": config.sources.get("api_key", "none"),
        "token_error": config.token_error,
        "model": config.model,
        "base_url": config.base_url,
        "http_referer": config.http_referer,
        "app_title": config.app_title,
        "temperature": config.temperature,
        "request_timeout": config.request_timeout,
        "sources": config.sources,
        "stored": config.stored,
        "updated_at": config.updated_at,
        "env": {
            "enabled": bool(getattr(settings, "openrouter_enabled", False)),
            "api_key_present": bool(_text(getattr(settings, "openrouter_api_key", ""))),
            "model": _text(getattr(settings, "openrouter_model", "")),
            "base_url": _text(getattr(settings, "openrouter_base_url", "")),
            "temperature": float(getattr(settings, "openrouter_temperature", 0.4) or 0.4),
            "request_timeout": float(getattr(settings, "openrouter_timeout_read", 120.0) or 120.0),
        },
        "secret_storage": "encrypted",
    }


def sales_settings_payload(config: SalesSettings) -> dict:
    return {
        "configured": config.configured,
        "spreadsheet_id": config.spreadsheet_id,
        "spreadsheet_url": (
            f"https://docs.google.com/spreadsheets/d/{config.spreadsheet_id}/edit"
            if _valid_spreadsheet_id(config.spreadsheet_id) else None
        ),
        "service_account_present": bool(config.service_account_json),
        "service_account_email": config.service_account_email,
        "api_key_present": bool(config.api_key),
        "api_key_masked": mask_secret(config.api_key),
        "credentials_error": config.credentials_error,
        "sources": config.sources,
        "stored": config.stored,
        "updated_at": config.updated_at,
        "env": {
            "spreadsheet_id_present": bool(_text(getattr(settings, "sales_links_spreadsheet_id", ""))),
            "service_account_present": bool(_text(getattr(settings, "sales_links_service_account_json", ""))),
            "api_key_present": bool(_text(getattr(settings, "sales_links_google_api_key", ""))),
        },
    }


# --- Хранилище (S3) --------------------------------------------------------
# Значения лежат рядом с другими интеграциями и шифруются в базе: переживают
# перезапуск Redis, истечение кэша и смену ключа (о которой сообщается, а не
# теряется молча). Слой хранилища читает их при каждом вызове, поэтому
# сохранение не требует перезапуска. Короткий кэш в процессе удешевляет
# многочастные загрузки.

STORAGE_FIELDS = (
    "s3_endpoint_url",
    "s3_public_endpoint_url",
    "s3_bucket",
    "s3_region_name",
    "s3_addressing_style",
)
STORAGE_SECRET_FIELDS = ("s3_access_key_id", "s3_secret_access_key")
_STORAGE_CACHE_TTL_SECONDS = 10.0
_storage_cache: tuple[float, dict[str, str]] | None = None


@dataclass(frozen=True)
class StorageSettings:
    endpoint_url: str
    public_endpoint_url: str
    bucket: str
    region_name: str
    addressing_style: str
    access_key_id: str
    secret_access_key: str
    sources: dict[str, str]
    stored: bool
    updated_at: str | None
    credentials_error: bool = False
    legacy: bool = False

    @property
    def configured(self) -> bool:
        return bool(self.bucket)


def invalidate_storage_cache() -> None:
    global _storage_cache
    _storage_cache = None


def _legacy_storage() -> dict[str, str]:
    """Оверрайды Redis ``runtime:s3``, записанные прошлыми сборками."""
    env = _text(getattr(settings, "app_env", "")).lower()
    if env in {"prod", "production"} and not bool(getattr(settings, "allow_runtime_s3_overrides", False)):
        return {}
    try:
        raw = get_redis().hgetall(LEGACY_STORAGE_KEY) or {}
    except Exception:
        log.debug("app_settings: legacy runtime:s3 is unavailable", exc_info=True)
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        k = key.decode("utf-8") if isinstance(key, (bytes, bytearray)) else str(key)
        v = value.decode("utf-8", errors="ignore") if isinstance(value, (bytes, bytearray)) else str(value)
        if k in STORAGE_FIELDS or k in STORAGE_SECRET_FIELDS:
            out[k] = v.strip()
    return out


def get_storage_settings(db: Session | None = None) -> StorageSettings:
    row = _read(db, STORAGE_KEY)
    value = dict(row.value)
    # Rows written by early builds of this feature used the short names.
    for field in STORAGE_FIELDS + STORAGE_SECRET_FIELDS:
        short = field.replace("s3_", "")
        if field not in value and short in value:
            value[field] = value[short]
    legacy = _legacy_storage()
    sources: dict[str, str] = {}

    credentials_error = False
    stored_access = ""
    stored_secret = ""
    for field, target in (("s3_access_key_id", "access"), ("s3_secret_access_key", "secret")):
        raw = _text(value.get(field))
        if not raw:
            continue
        try:
            decoded = decrypt_secret(raw)
        except SecretDecryptError:
            credentials_error = True
            continue
        if target == "access":
            stored_access = decoded
        else:
            stored_secret = decoded

    env_access = _text(getattr(settings, "s3_access_key_id", ""))
    env_secret = _text(getattr(settings, "s3_secret_access_key", ""))
    legacy_access = _text(legacy.get("s3_access_key_id"))
    legacy_secret = _text(legacy.get("s3_secret_access_key"))

    access_key_id = str(_pick("access", stored_access, legacy_access, env_access, sources) or "")
    secret_access_key = str(_pick("secret", stored_secret, legacy_secret, env_secret, sources) or "")

    env_values = {
        "s3_endpoint_url": _text(getattr(settings, "s3_endpoint_url", "")),
        "s3_public_endpoint_url": _text(getattr(settings, "s3_public_endpoint_url", "")),
        "s3_bucket": _text(getattr(settings, "s3_bucket", "")),
        "s3_region_name": _text(getattr(settings, "s3_region_name", "")),
        "s3_addressing_style": _text(getattr(settings, "s3_addressing_style", "")),
    }
    resolved: dict[str, str] = {}
    for field in STORAGE_FIELDS:
        resolved[field] = str(
            _pick(field, _text(value.get(field)), _text(legacy.get(field)), env_values[field], sources) or ""
        )

    return StorageSettings(
        endpoint_url=resolved["s3_endpoint_url"],
        public_endpoint_url=resolved["s3_public_endpoint_url"],
        bucket=resolved["s3_bucket"],
        region_name=resolved["s3_region_name"],
        addressing_style=resolved["s3_addressing_style"],
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        sources=sources,
        stored=row.exists,
        updated_at=row.updated_at,
        # An unreadable stored key is only a problem when no fallback exists.
        credentials_error=bool(credentials_error and not (access_key_id or secret_access_key)),
        legacy=bool(legacy),
    )


def storage_overrides(db: Session | None = None) -> dict[str, str]:
    """Оверрайды, которые перекрывают значения ``S3_*`` из окружения.

    Возвращаются только явно сохранённые или старые значения, поэтому вызовы
    сохраняют привычный вид ``override or settings.s3_...``. Кэш короткий:
    значение нужно при каждом обращении к S3.
    """
    global _storage_cache
    now = time.monotonic()
    if db is None and _storage_cache is not None and now - _storage_cache[0] < _STORAGE_CACHE_TTL_SECONDS:
        return dict(_storage_cache[1])

    saved = _read(db, STORAGE_KEY).value
    for field in STORAGE_FIELDS + STORAGE_SECRET_FIELDS:
        short = field.replace("s3_", "")
        if field not in saved and short in saved:
            saved[field] = saved[short]
    out: dict[str, str] = {}
    for field in STORAGE_FIELDS:
        value = _text(saved.get(field))
        if value:
            out[field] = value
    for field in STORAGE_SECRET_FIELDS:
        raw = _text(saved.get(field))
        if not raw:
            continue
        try:
            out[field] = decrypt_secret(raw)
        except SecretDecryptError:
            log.warning("app_settings: stored S3 secret cannot be decrypted; enter it again", exc_info=False)
    # Старые значения из Redis читаются во время обновления, но никогда не
    # перебивают то, что сохранено в интерфейсе.
    for field, value in _legacy_storage().items():
        out.setdefault(field, value)

    if db is None:
        _storage_cache = (now, dict(out))
    return out


def save_storage_settings(
    db: Session,
    *,
    actor_id,
    endpoint_url: str = "",
    public_endpoint_url: str = "",
    bucket: str = "",
    region_name: str = "",
    addressing_style: str = "",
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    clear_credentials: bool = False,
) -> StorageSettings:
    current = _read(db, STORAGE_KEY)
    value = dict(current.value)
    cleaned = {
        "s3_endpoint_url": _text(endpoint_url),
        "s3_public_endpoint_url": _text(public_endpoint_url),
        "s3_bucket": _text(bucket),
        "s3_region_name": _text(region_name),
        "s3_addressing_style": _text(addressing_style),
    }
    if not cleaned["s3_bucket"]:
        raise SettingsValidationError("Укажите имя bucket")
    for field, raw in cleaned.items():
        if len(raw) > 500:
            raise SettingsValidationError(f"{field}: слишком длинное значение")
    for field in ("s3_endpoint_url", "s3_public_endpoint_url"):
        cleaned[field] = _validate_http_url(cleaned[field], field=field.replace("s3_", "").replace("_", " ").capitalize())
    if cleaned["s3_addressing_style"] and cleaned["s3_addressing_style"] not in {"path", "virtual", "auto"}:
        raise SettingsValidationError("Стиль адресации: path, virtual или auto")
    if len(cleaned["s3_region_name"]) > 100:
        raise SettingsValidationError("Регион указан неверно")

    # Канонические ключи ``s3_*`` общие для слоя хранилища, старого хэша в
    # Redis и этой строки, поэтому имя одно и то же везде.
    for field, raw in cleaned.items():
        if raw:
            value[field] = raw
        else:
            value.pop(field, None)

    if clear_credentials:
        value.pop("s3_access_key_id", None)
        value.pop("s3_secret_access_key", None)
    for field, raw in (("s3_access_key_id", access_key_id), ("s3_secret_access_key", secret_access_key)):
        candidate = _text(raw)
        if not candidate:
            continue
        if len(candidate) > 2000 or any(ch.isspace() for ch in candidate):
            raise SettingsValidationError(f"{field}: неверный формат ключа")
        value[field] = encrypt_secret(candidate)

    _write(db, STORAGE_KEY, value, actor_id=actor_id)
    invalidate_storage_cache()
    return get_storage_settings(db)


def reset_storage_settings(db: Session) -> None:
    delete_setting(db, STORAGE_KEY)
    try:
        get_redis().delete(LEGACY_STORAGE_KEY)
    except Exception:
        log.debug("app_settings: could not clear legacy runtime:s3", exc_info=True)
    invalidate_storage_cache()


def storage_settings_payload(config: StorageSettings) -> dict:
    """Безопасное представление для интерфейса: наружу уходят только маскированные учётные данные."""
    return {
        "configured": config.configured,
        "stored": config.stored,
        "updated_at": config.updated_at,
        "fields": {
            "s3_endpoint_url": config.endpoint_url if config.sources.get("s3_endpoint_url") == "database" else "",
            "s3_public_endpoint_url": config.public_endpoint_url if config.sources.get("s3_public_endpoint_url") == "database" else "",
            "s3_bucket": config.bucket if config.sources.get("s3_bucket") == "database" else "",
            "s3_region_name": config.region_name if config.sources.get("s3_region_name") == "database" else "",
            "s3_addressing_style": config.addressing_style if config.sources.get("s3_addressing_style") == "database" else "",
        },
        "access_key_masked": mask_secret(config.access_key_id),
        "secret_key_masked": mask_secret(config.secret_access_key),
        "sources": config.sources,
        "credentials_error": config.credentials_error,
        "legacy": config.legacy,
        "resolved": {
            "bucket": config.bucket,
            "endpoint_url": config.endpoint_url,
            "public_endpoint_url": config.public_endpoint_url,
            "region_name": config.region_name,
            "addressing_style": config.addressing_style,
        },
        "env": {
            "bucket": _text(getattr(settings, "s3_bucket", "")),
            "endpoint_url": _text(getattr(settings, "s3_endpoint_url", "")),
            "credentials_present": bool(_text(getattr(settings, "s3_access_key_id", ""))),
        },
        "secret_storage": "encrypted",
    }


# --- Platform limits --------------------------------------------------------


@dataclass(frozen=True)
class PlatformSettings:
    upload_max_bytes: int
    allow_public_register: bool
    sources: dict[str, str]
    stored: bool
    updated_at: str | None
    # Сроки жизни сессии: админ может ужесточить их без правки .env.
    # Значения по умолчанию совпадают с конфигом, чтобы старые вызовы не ломались.
    session_idle_hours: int = 12
    session_absolute_days: int = 30
    session_refresh_days: int = 30
    # Предел ZIP-архива модуля: тот же лимит проверяют предподписанная загрузка,
    # multipart, повторный импорт и воркер распаковки.
    zip_max_archive_bytes: int = 1024 ** 3
    # Политика входа: минимальная длина пароля и предел попыток входа в минуту.
    password_min_length: int = 8
    login_attempts_per_minute: int = 10


MIN_UPLOAD_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 20 * 1024 * 1024 * 1024
MIN_ZIP_BYTES = 100 * 1024 * 1024
MAX_ZIP_BYTES = 20 * 1024 * 1024 * 1024
DEFAULT_ZIP_BYTES = 1024 ** 3
MIN_IDLE_HOURS, MAX_IDLE_HOURS = 1, 168
# Ниже 8 символов политику не опускаем даже из интерфейса.
MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH = 8, 64
MIN_LOGIN_ATTEMPTS, MAX_LOGIN_ATTEMPTS = 3, 60
MIN_SESSION_DAYS, MAX_SESSION_DAYS = 1, 365


def get_platform_settings(db: Session | None = None) -> PlatformSettings:
    row = _read(db, PLATFORM_KEY)
    value = row.value
    sources: dict[str, str] = {}

    env_upload = int(getattr(settings, "content_upload_max_bytes", 512 * 1024 * 1024) or 512 * 1024 * 1024)
    stored_upload = value.get("upload_max_bytes")
    upload = env_upload
    if isinstance(stored_upload, int) and MIN_UPLOAD_BYTES <= stored_upload <= MAX_UPLOAD_BYTES:
        upload, sources["upload_max_bytes"] = stored_upload, "database"
    else:
        sources["upload_max_bytes"] = "environment"

    env_register = bool(getattr(settings, "allow_public_register", False))
    stored_register = _bool(value.get("allow_public_register"))
    if stored_register is None:
        allow_register, sources["allow_public_register"] = env_register, "environment"
    else:
        allow_register, sources["allow_public_register"] = stored_register, "database"

    def _bounded(key: str, env_value: int, low: int, high: int) -> int:
        stored = value.get(key)
        if isinstance(stored, int) and low <= stored <= high:
            sources[key] = "database"
            return stored
        sources[key] = "environment"
        return max(low, min(high, int(env_value)))

    # Предел ZIP-архива: сохранённое значение важнее env, но env не зажимается в
    # диапазон интерфейса — окружение может задавать и меньшее значение (так
    # работают тесты и «строгий» серверный конфиг).
    env_zip = int(getattr(settings, "import_zip_max_archive_bytes", DEFAULT_ZIP_BYTES) or DEFAULT_ZIP_BYTES)
    stored_zip = value.get("zip_max_archive_bytes")
    if isinstance(stored_zip, int) and MIN_ZIP_BYTES <= stored_zip <= MAX_ZIP_BYTES:
        zip_bytes, sources["zip_max_archive_bytes"] = stored_zip, "database"
    else:
        zip_bytes, sources["zip_max_archive_bytes"] = (env_zip if env_zip > 0 else DEFAULT_ZIP_BYTES), "environment"

    idle_hours = _bounded("session_idle_hours", int(f"{getattr(settings, 'session_idle_timeout_hours', 12)}"),
                          MIN_IDLE_HOURS, MAX_IDLE_HOURS)
    absolute_days = _bounded("session_absolute_days", int(f"{getattr(settings, 'session_absolute_timeout_days', 30)}"),
                             MIN_SESSION_DAYS, MAX_SESSION_DAYS)
    refresh_days = _bounded("session_refresh_days", int(f"{getattr(settings, 'session_refresh_token_days', 30)}"),
                            MIN_SESSION_DAYS, MAX_SESSION_DAYS)
    password_length = _bounded("password_min_length", int(getattr(settings, "password_min_length", 8) or 8),
                               MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH)
    login_attempts = _bounded("login_attempts_per_minute", int(getattr(settings, "login_attempts_per_minute", 10) or 10),
                              MIN_LOGIN_ATTEMPTS, MAX_LOGIN_ATTEMPTS)

    return PlatformSettings(
        upload_max_bytes=upload,
        allow_public_register=allow_register,
        session_idle_hours=idle_hours,
        session_absolute_days=absolute_days,
        session_refresh_days=refresh_days,
        zip_max_archive_bytes=zip_bytes,
        password_min_length=password_length,
        login_attempts_per_minute=login_attempts,
        sources=sources,
        stored=row.exists,
        updated_at=row.updated_at,
    )


def save_platform_settings(
    db: Session,
    *,
    actor_id,
    upload_max_bytes: int,
    allow_public_register: bool,
    session_idle_hours: int | None = None,
    session_absolute_days: int | None = None,
    session_refresh_days: int | None = None,
    zip_max_archive_bytes: int | None = None,
    password_min_length: int | None = None,
    login_attempts_per_minute: int | None = None,
) -> PlatformSettings:
    if not isinstance(upload_max_bytes, int) or not (MIN_UPLOAD_BYTES <= upload_max_bytes <= MAX_UPLOAD_BYTES):
        raise SettingsValidationError("Размер файла должен быть от 1 МБ до 20 ГБ")
    for value, low, high, label in ((session_idle_hours, MIN_IDLE_HOURS, MAX_IDLE_HOURS, "Простой сессии"),
                                    (session_absolute_days, MIN_SESSION_DAYS, MAX_SESSION_DAYS, "Срок сессии"),
                                    (session_refresh_days, MIN_SESSION_DAYS, MAX_SESSION_DAYS, "Обновление входа"),
                                    (zip_max_archive_bytes, MIN_ZIP_BYTES, MAX_ZIP_BYTES, "Предел ZIP-архива"),
                                    (password_min_length, MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH,
                                     "Минимальная длина пароля"),
                                    (login_attempts_per_minute, MIN_LOGIN_ATTEMPTS, MAX_LOGIN_ATTEMPTS,
                                     "Попыток входа в минуту")):
        if value is not None and (not isinstance(value, int) or not (low <= value <= high)):
            raise SettingsValidationError(f"{label}: допустимо от {low} до {high}")
    current = _read(db, PLATFORM_KEY)
    value = dict(current.value)
    value["upload_max_bytes"] = int(upload_max_bytes)
    value["allow_public_register"] = bool(allow_public_register)
    # None = «не менять»: старые клиенты присылают только лимит и регистрацию.
    if session_idle_hours is not None:
        value["session_idle_hours"] = int(session_idle_hours)
    if session_absolute_days is not None:
        value["session_absolute_days"] = int(session_absolute_days)
    if session_refresh_days is not None:
        value["session_refresh_days"] = int(session_refresh_days)
    if zip_max_archive_bytes is not None:
        value["zip_max_archive_bytes"] = int(zip_max_archive_bytes)
    if password_min_length is not None:
        value["password_min_length"] = int(password_min_length)
    if login_attempts_per_minute is not None:
        value["login_attempts_per_minute"] = int(login_attempts_per_minute)
    _write(db, PLATFORM_KEY, value, actor_id=actor_id)
    return get_platform_settings(db)


def reset_platform_settings(db: Session) -> None:
    delete_setting(db, PLATFORM_KEY)


def platform_settings_payload(config: PlatformSettings) -> dict:
    return {
        "upload_max_bytes": config.upload_max_bytes,
        "allow_public_register": config.allow_public_register,
        "session_idle_hours": config.session_idle_hours,
        "session_absolute_days": config.session_absolute_days,
        "session_refresh_days": config.session_refresh_days,
        "zip_max_archive_bytes": config.zip_max_archive_bytes,
        "password_min_length": config.password_min_length,
        "login_attempts_per_minute": config.login_attempts_per_minute,
        "sources": config.sources,
        "stored": config.stored,
        "updated_at": config.updated_at,
        "env": {
            "upload_max_bytes": int(getattr(settings, "content_upload_max_bytes", 0) or 0),
            "allow_public_register": bool(getattr(settings, "allow_public_register", False)),
            "session_idle_hours": int(getattr(settings, "session_idle_timeout_hours", 12) or 12),
            "session_absolute_days": int(getattr(settings, "session_absolute_timeout_days", 30) or 30),
            "session_refresh_days": int(getattr(settings, "session_refresh_token_days", 30) or 30),
            "zip_max_archive_bytes": int(getattr(settings, "import_zip_max_archive_bytes", DEFAULT_ZIP_BYTES) or DEFAULT_ZIP_BYTES),
            "password_min_length": int(getattr(settings, "password_min_length", 8) or 8),
            "login_attempts_per_minute": int(getattr(settings, "login_attempts_per_minute", 10) or 10),
        },
        "limits": {"min_upload_bytes": MIN_UPLOAD_BYTES, "max_upload_bytes": MAX_UPLOAD_BYTES,
                   "min_session_idle_hours": MIN_IDLE_HOURS, "max_session_idle_hours": MAX_IDLE_HOURS,
                   "min_session_days": MIN_SESSION_DAYS, "max_session_days": MAX_SESSION_DAYS,
                   "min_zip_bytes": MIN_ZIP_BYTES, "max_zip_bytes": MAX_ZIP_BYTES,
                   "min_password_length": MIN_PASSWORD_LENGTH, "max_password_length": MAX_PASSWORD_LENGTH,
                   "min_login_attempts": MIN_LOGIN_ATTEMPTS, "max_login_attempts": MAX_LOGIN_ATTEMPTS},
    }
