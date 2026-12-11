from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_bool_annotation(annotation: object) -> bool:
    """bool, bool | None, Optional[bool] — всё, что не примет пустую строку."""
    if annotation is bool:
        return True
    args = getattr(annotation, "__args__", ()) or ()
    return bool in args


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    app_env: str = Field(default="development", validation_alias="APP_ENV")

    enable_api_docs: bool = Field(default=False, validation_alias="ENABLE_API_DOCS")

    allow_runtime_llm_overrides: bool = Field(default=False, validation_alias="ALLOW_RUNTIME_LLM_OVERRIDES")

    allow_runtime_s3_overrides: bool = Field(default=False, validation_alias="ALLOW_RUNTIME_S3_OVERRIDES")

    allow_public_register: bool = Field(default=False, validation_alias="ALLOW_PUBLIC_REGISTER")
    password_min_length: int = Field(default=8, validation_alias="PASSWORD_MIN_LENGTH")
    # Сколько неудачных попыток входа в минуту допускается на один логин.
    # Значение из админки важнее env; env — только начальное.
    login_attempts_per_minute: int = Field(default=10, validation_alias="LOGIN_ATTEMPTS_PER_MINUTE")

    public_app_url: str | None = Field(default=None, validation_alias="PUBLIC_APP_URL")

    bootstrap_admin_name: str | None = Field(default=None, validation_alias="BOOTSTRAP_ADMIN_NAME")
    bootstrap_admin_password: str | None = Field(default=None, validation_alias="BOOTSTRAP_ADMIN_PASSWORD")

    quickstart_object_key: str | None = Field(default=None, validation_alias="QUICKSTART_OBJECT_KEY")
    quickstart_mime_type: str | None = Field(default="video/mp4", validation_alias="QUICKSTART_MIME_TYPE")

    database_url: str = Field(validation_alias="DATABASE_URL")
    redis_url: str = Field(validation_alias="REDIS_URL")

    rq_queue_import: str = Field(default="corelms_import", validation_alias="RQ_QUEUE_IMPORT")
    rq_queue_regen: str = Field(default="corelms_regen", validation_alias="RQ_QUEUE_REGEN")
    rq_queue_cleanup: str = Field(default="corelms_cleanup", validation_alias="RQ_QUEUE_CLEANUP")
    rq_queue_default: str = Field(default="corelms", validation_alias="RQ_QUEUE_DEFAULT")

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_database_url(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        s = v.strip()
        if not s:
            return v
        if s.startswith("postgres://"):
            # Heroku-style
            s = "postgresql://" + s[len("postgres://") :]
        if s.startswith("postgresql://") and "+" not in s.split("://", 1)[0]:
            # Force psycopg v3 driver to avoid implicit psycopg2 dependency.
            s = "postgresql+psycopg://" + s[len("postgresql://") :]
        return s

    @model_validator(mode="before")
    @classmethod
    def _blank_env_means_default(cls, data: object) -> object:
        """Пустая строка в .env для флага — это «не задано», а не ошибка разбора.

        `COOKIE_SECURE=` или `TRUST_PROXY_HEADERS=` в .env роняли backend на
        старте: pydantic не может превратить "" в bool. Контейнер падал, сайт
        отвечал 502, а причина была не видна. Такой ключ просто игнорируется и
        остаётся значение по умолчанию.
        """
        if not isinstance(data, dict):
            return data
        cleaned = dict(data)
        for name, field in cls.model_fields.items():
            annotation = field.annotation
            if not _is_bool_annotation(annotation):
                continue
            alias = field.validation_alias
            for key in {name, alias if isinstance(alias, str) else None}:
                if key and isinstance(cleaned.get(key), str) and not str(cleaned[key]).strip():
                    cleaned.pop(key)
        return cleaned

    @field_validator("cookie_secure", "cookie_domain", mode="before")
    @classmethod
    def _empty_means_unset(cls, v: object) -> object:
        """Пустое значение в .env — это «не задано», а не ошибка.

        Пустое `COOKIE_SECURE=` (рекомендуемое значение: Secure только на HTTPS)
        роняет backend на старте с ValidationError bool_parsing. Контейнер
        падает, весь сайт отвечает 502, а причина не видна.
        """
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                return None
            low = stripped.lower()
            if low in {"true", "1", "yes", "on"}:
                return True
            if low in {"false", "0", "no", "off"}:
                return False
            return stripped
        return v

    jwt_secret_key: str = Field(validation_alias="JWT_SECRET_KEY")
    jwt_algorithm: str = Field(default="HS256", validation_alias="JWT_ALGORITHM")

    @field_validator("jwt_algorithm", mode="before")
    @classmethod
    def _validate_jwt_algorithm(cls, value: object) -> str:
        """Разрешены только HMAC-подписи, которыми этот код умеет подписывать.

        Токен подписывается общим секретом (`HS256/384/512`). Если в `.env`
        попадёт `none`, библиотека перестанет проверять подпись — любой, кто
        соберёт токен вручную, войдёт под кем угодно. Асимметричные алгоритмы
        (`RS*`, `ES*`) здесь тоже не работают: секрет — не пара ключей.
        Поэтому неподдерживаемое значение — отказ на старте, а не тихая дыра.
        """
        algo = str(value or "").strip().upper() or "HS256"
        if algo not in {"HS256", "HS384", "HS512"}:
            raise ValueError(
                f"JWT_ALGORITHM={algo!r} не поддерживается: нужен HS256, HS384 или HS512"
            )
        return algo
    jwt_access_token_minutes: int = Field(default=15, validation_alias="JWT_ACCESS_TOKEN_MINUTES")
    jwt_issuer: str = Field(default="corelms", validation_alias="JWT_ISSUER")

    # Отдельный ключ для шифрования секретов из админки (токен AI,
    # сервисный аккаунт Google). Если не задан — используется JWT_SECRET_KEY.
    settings_encryption_key: str | None = Field(default=None, validation_alias="SETTINGS_ENCRYPTION_KEY")

    session_refresh_token_days: int = Field(default=30, validation_alias="SESSION_REFRESH_TOKEN_DAYS")
    session_idle_timeout_hours: int = Field(default=12, validation_alias="SESSION_IDLE_TIMEOUT_HOURS")
    session_absolute_timeout_days: int = Field(default=30, validation_alias="SESSION_ABSOLUTE_TIMEOUT_DAYS")

    cors_allow_origins: str = Field(validation_alias="CORS_ALLOW_ORIGINS")
    cors_allow_methods: str = Field(default="*", validation_alias="CORS_ALLOW_METHODS")
    cors_allow_headers: str = Field(default="*", validation_alias="CORS_ALLOW_HEADERS")

    enable_inprocess_scheduler: bool = Field(default=False, validation_alias="ENABLE_INPROCESS_SCHEDULER")
    cron_secret: str | None = Field(default=None, validation_alias="CRON_SECRET")

    health_ready_check_s3: bool = Field(default=True, validation_alias="HEALTH_READY_CHECK_S3")

    auto_migrate_on_start: bool = Field(default=False, validation_alias="AUTO_MIGRATE_ON_START")

    trust_proxy_headers: bool = Field(default=False, validation_alias="TRUST_PROXY_HEADERS")
    trusted_proxy_ips: str | None = Field(default=None, validation_alias="TRUSTED_PROXY_IPS")

    # Те же переменные читает фронтенд, который ставит куку. Дублируем их здесь,
    # чтобы «Безопасность и доступ» показывала администратору реальный режим,
    # а не догадку по NODE_ENV.
    cookie_secure: bool | None = Field(default=None, validation_alias="COOKIE_SECURE")
    cookie_domain: str | None = Field(default=None, validation_alias="COOKIE_DOMAIN")
    core_token_max_age_seconds: int | None = Field(default=None, validation_alias="CORE_TOKEN_MAX_AGE_SECONDS")

    s3_endpoint_url: str = Field(validation_alias="S3_ENDPOINT_URL")
    s3_public_endpoint_url: str | None = Field(default=None, validation_alias="S3_PUBLIC_ENDPOINT_URL")
    s3_access_key_id: str = Field(validation_alias="S3_ACCESS_KEY_ID")
    s3_secret_access_key: str = Field(validation_alias="S3_SECRET_ACCESS_KEY")
    s3_bucket: str = Field(validation_alias="S3_BUCKET")
    s3_region_name: str = Field(default="us-east-1", validation_alias="S3_REGION_NAME")

    s3_sse_algorithm: str | None = Field(default=None, validation_alias="S3_SSE_ALGORITHM")
    s3_sse_kms_key_id: str | None = Field(default=None, validation_alias="S3_SSE_KMS_KEY_ID")

    s3_presign_download_expires_seconds: int = Field(default=900, validation_alias="S3_PRESIGN_DOWNLOAD_EXPIRES_SECONDS")
    s3_presign_upload_expires_seconds: int = Field(default=3600, validation_alias="S3_PRESIGN_UPLOAD_EXPIRES_SECONDS")
    s3_presign_multipart_part_expires_seconds: int = Field(default=3600, validation_alias="S3_PRESIGN_MULTIPART_PART_EXPIRES_SECONDS")

    media_dispatcher_enabled: bool = Field(default=True, validation_alias="MEDIA_DISPATCHER_ENABLED")
    rq_queue_media: str = Field(default="corelms_media", validation_alias="RQ_QUEUE_MEDIA")
    media_timeout_seconds: int = Field(default=2700, ge=30, le=7200, validation_alias="MEDIA_TIMEOUT_SECONDS")
    ffmpeg_binary: str = Field(default="ffmpeg", validation_alias="FFMPEG_BINARY")
    ffprobe_binary: str = Field(default="ffprobe", validation_alias="FFPROBE_BINARY")
    libreoffice_binary: str = Field(default="libreoffice", validation_alias="LIBREOFFICE_BINARY")
    media_encoder_threads: int = Field(default=2, ge=1, le=8, validation_alias="MEDIA_ENCODER_THREADS")

    sales_links_spreadsheet_id: str | None = Field(default=None, validation_alias="SALES_LINKS_SPREADSHEET_ID")
    sales_links_service_account_json: str | None = Field(default=None, validation_alias="SALES_LINKS_SERVICE_ACCOUNT_JSON")
    sales_links_google_api_key: str | None = Field(default=None, validation_alias="SALES_LINKS_GOOGLE_API_KEY")

    s3_connect_timeout_seconds: float = Field(default=3.0, validation_alias="S3_CONNECT_TIMEOUT_SECONDS")
    s3_read_timeout_seconds: float = Field(default=60.0, validation_alias="S3_READ_TIMEOUT_SECONDS")
    s3_max_attempts: int = Field(default=5, validation_alias="S3_MAX_ATTEMPTS")
    s3_max_pool_connections: int = Field(default=50, validation_alias="S3_MAX_POOL_CONNECTIONS")
    s3_addressing_style: str = Field(default="path", validation_alias="S3_ADDRESSING_STYLE")

    # Сколько дней серверные ошибки видны в админке: старые записи не должны
    # выглядеть как текущая поломка. 0 — показывать всё, что есть в файле.
    error_log_retention_days: int = Field(default=7, validation_alias="ERROR_LOG_RETENTION_DAYS")
    uploads_admin_ttl_hours: int = Field(default=6, validation_alias="UPLOADS_ADMIN_TTL_HOURS")
    uploads_admin_cleanup_interval_minutes: int = Field(default=15, validation_alias="UPLOADS_ADMIN_CLEANUP_INTERVAL_MINUTES")

    # Срок жизни ссылки «задать пароль» из админки (1–168 часов).
    password_reset_link_ttl_hours: int = Field(default=24, validation_alias="PASSWORD_RESET_LINK_TTL_HOURS")

    uploads_admin_multipart_ttl_hours: int = Field(default=12, validation_alias="UPLOADS_ADMIN_MULTIPART_TTL_HOURS")
    uploads_admin_multipart_max_abort: int = Field(default=200, validation_alias="UPLOADS_ADMIN_MULTIPART_MAX_ABORT")

    # По умолчанию 5 ГБ: видео уроков редко бывает меньше, а ограничение можно
    # изменить в «Админ-центр → Настройки» вплоть до 20 ГБ.
    content_upload_max_bytes: int = Field(default=5 * 1024 * 1024 * 1024, ge=1, validation_alias="CONTENT_UPLOAD_MAX_BYTES")

    # Большие файлы принимаются частями: один длинный запрос обрывают прокси.
    upload_staging_dir: str = Field(default="/data/upload-staging", validation_alias="UPLOAD_STAGING_DIR")
    upload_chunk_bytes: int = Field(default=8 * 1024 * 1024, ge=256 * 1024, le=64 * 1024 * 1024, validation_alias="UPLOAD_CHUNK_BYTES")
    upload_session_ttl_hours: int = Field(default=24, ge=1, le=168, validation_alias="UPLOAD_SESSION_TTL_HOURS")

    import_zip_max_uncompressed_bytes: int = Field(default=10_000_000_000, validation_alias="IMPORT_ZIP_MAX_UNCOMPRESSED_BYTES")
    import_zip_max_files: int = Field(default=20000, validation_alias="IMPORT_ZIP_MAX_FILES")
    import_zip_max_entry_bytes: int = Field(default=3_000_000_000, validation_alias="IMPORT_ZIP_MAX_ENTRY_BYTES")
    import_zip_max_compression_ratio: int = Field(default=250, validation_alias="IMPORT_ZIP_MAX_COMPRESSION_RATIO")
    # Предел самого ZIP-архива (сжатого). Отдельно от лимита материалов: архив
    # распаковывается воркером на диск, поэтому у него свой потолок.
    import_zip_max_archive_bytes: int = Field(default=1024 ** 3, validation_alias="IMPORT_ZIP_MAX_ARCHIVE_BYTES")

    openrouter_enabled: bool = Field(default=False, validation_alias="OPENROUTER_ENABLED")
    openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1", validation_alias="OPENROUTER_BASE_URL")
    openrouter_model: str = Field(default="openai/gpt-4o-mini", validation_alias="OPENROUTER_MODEL")
    openrouter_api_key: str | None = Field(default=None, validation_alias="OPENROUTER_API_KEY")
    openrouter_http_referer: str | None = Field(default=None, validation_alias="OPENROUTER_HTTP_REFERER")
    openrouter_app_title: str | None = Field(default=None, validation_alias="OPENROUTER_APP_TITLE")

    @field_validator("openrouter_enabled", mode="after")
    @classmethod
    def _auto_enable_openrouter(cls, v: bool, info):
        try:
            if bool(v):
                return True
            # Check if API key is present in validation info
            key = str(getattr(info, "data", {}).get("openrouter_api_key") or "").strip()
            return bool(key)
        except Exception:
            return v

    openrouter_timeout_connect: float = Field(default=3.0, validation_alias="OPENROUTER_TIMEOUT_CONNECT")
    openrouter_timeout_read: float = Field(default=90.0, validation_alias="OPENROUTER_TIMEOUT_READ")
    openrouter_timeout_write: float = Field(default=15.0, validation_alias="OPENROUTER_TIMEOUT_WRITE")
    openrouter_temperature: float = Field(default=0.2, validation_alias="OPENROUTER_TEMPERATURE")

    llm_provider_order: str = Field(default="openrouter", validation_alias="LLM_PROVIDER_ORDER")

    llm_debug_save: bool = Field(default=False, validation_alias="LLM_DEBUG_SAVE")
    llm_debug_log: bool = Field(default=False, validation_alias="LLM_DEBUG_LOG")
    # Предел длины диагностических сниппетов (тело ошибки провайдера, сырой ответ
    # модели). Срезы попадают в логи и в meta задачи, поэтому длина настраиваемая.
    llm_debug_max_chars: int = Field(default=2000, validation_alias="LLM_DEBUG_MAX_CHARS")


settings = Settings()


def _is_prod() -> bool:
    return (settings.app_env or "").strip().lower() in {"prod", "production"}


if _is_prod():
    if not settings.jwt_secret_key or settings.jwt_secret_key.strip().lower() in {"change-me", "your-secret", "secret"}:
        raise RuntimeError("JWT_SECRET_KEY must be set to a strong value in production")
    if bool(settings.allow_public_register):
        raise RuntimeError("ALLOW_PUBLIC_REGISTER must be false in production")

    if settings.database_url.strip() == "postgresql+psycopg://sdlp:sdlp@postgres:5432/sdlp":
        raise RuntimeError("DATABASE_URL must be set to a non-default value in production")
    if settings.redis_url.strip() == "redis://redis:6379/0":
        raise RuntimeError("REDIS_URL must be set to a non-default value in production")

    # Падаем на старте, если в строке подключения остались дефолтные учётные данные.
    # Проверяем всю строку URL целиком: так проверка остаётся дешёвой.
    db_url_l = (settings.database_url or "").strip().lower()
    if any(s in db_url_l for s in {"//sdlp:sdlp@", "//postgres:postgres@", "//admin:admin@"}):
        raise RuntimeError("DATABASE_URL must not use default credentials in production")

    if (settings.s3_access_key_id or "").strip().lower() in {"change-me", "your-access-key"}:
        raise RuntimeError("S3_ACCESS_KEY_ID must be set to a non-default value in production")
    if (settings.s3_secret_access_key or "").strip() in {"change-me", "your-secret-key"}:
        raise RuntimeError("S3_SECRET_ACCESS_KEY must be set to a non-default value in production")
