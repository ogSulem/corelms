from __future__ import annotations

import boto3
import json
import logging
from botocore.client import Config
from botocore.exceptions import ClientError
from boto3.s3.transfer import TransferConfig

from app.core.config import settings
from app.core.domains import split_origins
from app.core.redis_client import get_redis


log = logging.getLogger(__name__)


def _runtime_s3() -> dict[str, str]:
    """Storage overrides saved by an administrator (database before legacy Redis).

    Values are stored encrypted next to the other integrations, so they survive
    Redis restarts. Resolution is cached for a few seconds per process because
    every S3 call needs it; saving settings invalidates the cache immediately.
    """
    try:
        from app.services.app_settings import storage_overrides

        return storage_overrides()
    except Exception:
        log.debug("_runtime_s3: falling back to environment", exc_info=True)
        return {}


def s3_invalidate_common_prefixes(*, prefix: str, delimiter: str = "/") -> None:
    pfx = str(prefix or "").strip().lstrip("/")
    if pfx and (not pfx.endswith(delimiter)):
        pfx = pfx + delimiter

    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    cache_key = f"s3:common_prefixes:{bucket}:{pfx}:{delimiter}"
    try:
        r = get_redis()
        r.delete(cache_key)
    except Exception:
        log.debug("s3_invalidate_common_prefixes: redis delete failed", exc_info=True)


def s3_invalidate_prefix_has_objects(*, prefix: str) -> None:
    pfx = str(prefix or "").strip().lstrip("/")
    if not pfx:
        return

    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    cache_key = f"s3:prefix_has_objects:{bucket}:{pfx}"
    try:
        r = get_redis()
        r.delete(cache_key)
    except Exception:
        log.debug("s3_invalidate_prefix_has_objects: redis delete failed", exc_info=True)


def _rt_str(rt: dict[str, str], key: str) -> str:
    return str(rt.get(key) or "").strip()


def _rt_opt(rt: dict[str, str], key: str) -> str | None:
    v = str(rt.get(key) or "").strip()
    return v or None


def get_s3_client(*, endpoint_url: str | None = None):
    rt = _runtime_s3()

    ep = (endpoint_url or "").strip() or None
    if not ep:
        ep = _rt_opt(rt, "s3_endpoint_url")
    # Для AWS S3 endpoint_url должен быть None; S3-совместимым провайдерам
    # (R2, YC, REG.RU) endpoint_url обязателен.
    return boto3.client(
        "s3",
        endpoint_url=ep or (str(getattr(settings, "s3_endpoint_url", "") or "").strip() or None),
        aws_access_key_id=_rt_str(rt, "s3_access_key_id") or settings.s3_access_key_id,
        aws_secret_access_key=_rt_str(rt, "s3_secret_access_key") or settings.s3_secret_access_key,
        region_name=_rt_str(rt, "s3_region_name") or settings.s3_region_name,
        config=Config(
            signature_version="s3v4",
            connect_timeout=float(getattr(settings, "s3_connect_timeout_seconds", 3.0)),
            read_timeout=float(getattr(settings, "s3_read_timeout_seconds", 60.0)),
            tcp_keepalive=True,
            retries={
                "max_attempts": int(getattr(settings, "s3_max_attempts", 5)),
                "mode": "standard",
            },
            max_pool_connections=int(getattr(settings, "s3_max_pool_connections", 50)),
            s3={
                "addressing_style": _rt_str(rt, "s3_addressing_style") or str(getattr(settings, "s3_addressing_style", "path")),
            },
        ),
    )


def effective_bucket() -> str:
    return _rt_str(_runtime_s3(), "s3_bucket") or settings.s3_bucket


def effective_endpoint() -> str:
    return _rt_str(_runtime_s3(), "s3_endpoint_url") or str(getattr(settings, "s3_endpoint_url", "") or "")


def effective_public_endpoint() -> str:
    return (_rt_str(_runtime_s3(), "s3_public_endpoint_url")
            or str(getattr(settings, "s3_public_endpoint_url", "") or ""))


def upload_fileobj_with_retry(
    *,
    s3,
    object_key: str,
    fileobj,
    content_type: str,
    size_bytes: int | None = None,
    multipart_threshold_bytes: int = 8 * 1024 * 1024,
    multipart_chunksize_bytes: int = 8 * 1024 * 1024,
    max_concurrency: int = 4,
    cache_control: str | None = "private, max-age=31536000, immutable",
) -> None:
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket

    # Часть S3-совместимых провайдеров рвёт соединение на больших многочастных
    # загрузках. Настройки вынесены в переменные, править код не нужно.
    try:
        multipart_chunksize_bytes = int(_rt_str(rt, "s3_multipart_chunksize_bytes") or multipart_chunksize_bytes)
    except Exception:
        log.debug("upload_fileobj_with_retry: invalid s3_multipart_chunksize_bytes runtime override", exc_info=True)
    try:
        multipart_threshold_bytes = int(_rt_str(rt, "s3_multipart_threshold_bytes") or multipart_threshold_bytes)
    except Exception:
        log.debug("upload_fileobj_with_retry: invalid s3_multipart_threshold_bytes runtime override", exc_info=True)
    try:
        max_concurrency = int(_rt_str(rt, "s3_multipart_max_concurrency") or max_concurrency)
    except Exception:
        log.debug("upload_fileobj_with_retry: invalid s3_multipart_max_concurrency runtime override", exc_info=True)

    threshold = int(multipart_threshold_bytes)
    chunksize = int(multipart_chunksize_bytes)
    use_multipart = (size_bytes is None) or (int(size_bytes) >= threshold)

    config = (
        TransferConfig(
            multipart_threshold=threshold,
            multipart_chunksize=chunksize,
            max_concurrency=int(max_concurrency),
            use_threads=True,
        )
        if use_multipart
        else None
    )

    # More retries + slower backoff to survive transient network/S3 hiccups.
    tries = 7
    base = 1.0
    last: Exception | None = None
    for attempt in range(1, tries + 1):
        try:
            try:
                fileobj.seek(0)
            except Exception:
                log.debug("upload_fileobj_with_retry: failed to seek fileobj", exc_info=True)
            extra_args = {"ContentType": str(content_type or "application/octet-stream")}
            # Ключ объекта уникален и никогда не перезаписывается, поэтому
            # производные файлы можно кэшировать надолго, но только приватно.
            if cache_control:
                extra_args["CacheControl"] = str(cache_control)
            if config is not None:
                s3.upload_fileobj(fileobj, bucket, object_key, ExtraArgs=extra_args, Config=config)
            else:
                s3.upload_fileobj(fileobj, bucket, object_key, ExtraArgs=extra_args)
            return
        except Exception as e:
            last = e
            if attempt >= tries:
                raise
            try:
                import time, random

                time.sleep(base * (2 ** (attempt - 1)) + random.random() * 0.5)
            except Exception:
                log.debug("upload_fileobj_with_retry: backoff sleep failed", exc_info=True)
    if last is not None:
        raise last


def _get_presign_client():
    rt = _runtime_s3()
    pub = _rt_str(rt, "s3_public_endpoint_url") or (settings.s3_public_endpoint_url or "").strip()
    try:
        env = (getattr(settings, "app_env", "") or "").strip().lower()
    except Exception:
        env = ""
    if env in {"prod", "production"} and not pub:
        try:
            log.warning(
                "S3_PUBLIC_ENDPOINT_URL is empty in production; presigned URLs may use internal endpoint and fail in browser"
            )
        except Exception:
            log.debug("_get_presign_client: failed to log missing public endpoint warning", exc_info=True)
    # Presign client does not contact S3; endpoint_url affects only the signed host.
    ep = pub or _rt_str(rt, "s3_endpoint_url") or settings.s3_endpoint_url
    return get_s3_client(endpoint_url=ep)


def ensure_bucket_cors() -> None:
    s3 = get_s3_client()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    # S3 тоже сравнивает origin строками: кириллический домен нужно привести к ASCII,
    # иначе браузер с punycode получит отказ CORS при прямой загрузке.
    raw_origins = str(getattr(settings, "cors_allow_origins", "") or "")
    origins = split_origins(raw_origins) or [o.strip() for o in raw_origins.split(",") if o.strip()]
    if not origins:
        origins = ["*"]
        try:
            env = (getattr(settings, "app_env", "") or "").strip().lower()
        except Exception:
            env = ""
        if env in {"prod", "production"}:
            try:
                log.warning("ensure_bucket_cors: CORS_ALLOW_ORIGINS is empty; applying AllowedOrigins=['*'] to bucket=%s", str(bucket))
            except Exception:
                log.debug("ensure_bucket_cors: failed to log empty CORS_ALLOW_ORIGINS warning", exc_info=True)
    try:
        s3.put_bucket_cors(
            Bucket=bucket,
            CORSConfiguration={
                "CORSRules": [
                    {
                        "AllowedOrigins": origins,
                        "AllowedMethods": ["GET", "PUT", "POST", "HEAD"],
                        "AllowedHeaders": ["*"],
                        "ExposeHeaders": ["ETag", "x-amz-request-id", "x-amz-id-2"],
                        "MaxAgeSeconds": 3600,
                    }
                ]
            },
        )
    except ClientError:
        raise
    except Exception:
        raise


def ensure_bucket_exists() -> None:
    s3 = get_s3_client()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    try:
        s3.head_bucket(Bucket=bucket)
    except Exception:
        env = (getattr(settings, "app_env", "") or "").strip().lower()
        # На проде бакеты автоматически не создаются: иначе при неверных
        # ключах или регионе появится пустой бакет не там, где нужно.
        if env in {"prod", "production"}:
            raise

        # Удобство разработки: бакет создаётся сам. AWS требует
        # LocationConstraint для любого региона, кроме us-east-1.
        region = str(getattr(settings, "s3_region_name", "") or "").strip() or "us-east-1"
        ep = str(getattr(settings, "s3_endpoint_url", "") or "").strip()
        is_aws = not ep
        if is_aws and region not in {"us-east-1", ""}:
            s3.create_bucket(
                Bucket=bucket,
                CreateBucketConfiguration={"LocationConstraint": region},
            )
        else:
            s3.create_bucket(Bucket=bucket)

    env = (getattr(settings, "app_env", "") or "").strip().lower()
    try:
        ensure_bucket_cors()
    except Exception:
        log.debug("ensure_bucket_exists: ensure_bucket_cors failed", exc_info=True)


def s3_prefix_has_objects(*, prefix: str, cache_seconds: int = 600, bypass_cache: bool = False) -> bool:
    pfx = str(prefix or "").strip().lstrip("/")
    if not pfx:
        return False

    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket

    cache_key = f"s3:prefix_has_objects:{bucket}:{pfx}"
    if not bypass_cache:
        try:
            r = get_redis()
            cached = r.get(cache_key)
            if cached is not None:
                return str(cached).strip() == "1"
        except Exception:
            log.debug("s3_prefix_has_objects: redis get failed", exc_info=True)

    ok = False
    try:
        ensure_bucket_exists()
        s3 = get_s3_client()
        resp = s3.list_objects_v2(Bucket=bucket, Prefix=pfx, MaxKeys=1)
        contents = resp.get("Contents") or []
        ok = bool(contents)
    except Exception:
        ok = False

    if not bypass_cache:
        try:
            r = get_redis()
            ttl = int(max(10, min(int(cache_seconds or 600), 3600)))
            if not ok:
                ttl = min(ttl, 30)
            r.setex(cache_key, ttl, "1" if ok else "0")
        except Exception:
            log.debug("s3_prefix_has_objects: redis setex failed", exc_info=True)

    return ok


def s3_list_common_prefixes(
    *,
    prefix: str,
    delimiter: str = "/",
    cache_seconds: int = 300,
    bypass_cache: bool = False,
) -> set[str]:
    """List direct child prefixes under a prefix.

    Intended for fast module storage checks without N calls.
    """

    pfx = str(prefix or "").strip().lstrip("/")
    if pfx and (not pfx.endswith(delimiter)):
        pfx = pfx + delimiter

    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket

    cache_key = f"s3:common_prefixes:{bucket}:{pfx}:{delimiter}"
    if not bypass_cache:
        try:
            r = get_redis()
            raw = r.get(cache_key)
            if raw:
                obj = json.loads(str(raw))
                if isinstance(obj, list):
                    return {str(x) for x in obj if str(x).strip()}
        except Exception:
            log.debug("s3_list_common_prefixes: redis read cache failed", exc_info=True)

    ensure_bucket_exists()
    s3 = get_s3_client()

    out: set[str] = set()
    token: str | None = None
    while True:
        kwargs: dict[str, object] = {
            "Bucket": bucket,
            "Prefix": pfx,
            "Delimiter": delimiter,
            "MaxKeys": 1000,
        }
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        for cp in (resp.get("CommonPrefixes") or []):
            try:
                key = str((cp or {}).get("Prefix") or "").strip()
                if key:
                    out.add(key)
            except Exception:
                continue
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
        if not token:
            break

    if not bypass_cache:
        try:
            r = get_redis()
            ttl = int(max(10, min(int(cache_seconds or 300), 3600)))
            r.setex(cache_key, ttl, json.dumps(sorted(out)))
        except Exception:
            log.debug("s3_list_common_prefixes: redis write cache failed", exc_info=True)

    return out


def s3_list_objects(
    *,
    prefix: str,
    limit: int = 50,
    suffix: str | None = None,
) -> list[dict[str, object]]:
    """List objects under a prefix.

    Intended for admin UI (pick already uploaded ZIPs).
    Returns a stable subset of metadata needed for display.
    """

    pfx = str(prefix or "").strip().lstrip("/")
    if not pfx:
        return []
    take = max(1, min(int(limit or 50), 200))
    # Читаем с запасом (нужна сортировка по дате), но не весь префикс:
    # без этого «показать 50 последних» тянуло до 1000 ключей на каждый запрос.
    scan_cap = int(min(1000, max(take * 4, 200)))
    suf = (suffix or "").strip().lower() or None

    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    ensure_bucket_exists()
    s3 = get_s3_client()

    out: list[dict[str, object]] = []
    token: str | None = None
    zip_mode = bool(suf == ".zip")
    while True:
        kwargs: dict[str, object] = {"Bucket": bucket, "Prefix": pfx, "MaxKeys": 1000}
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        contents = resp.get("Contents") or []
        for it in contents:
            try:
                key = str((it or {}).get("Key") or "")
                if not key:
                    continue
                kl = key.lower()
                
                # Идеальная логика фильтрации ZIP:
                # 1. Если задан suffix .zip, ищем файлы заканчивающиеся на .zip ИЛИ папки, содержащие .zip/
                # 2. Если файл сам является .zip, он подходит.
                if suf:
                    if zip_mode:
                        # Поддерживаем и файлы .zip, и структуру префиксов некоторых загрузчиков
                        if not (kl.endswith(".zip") or ".zip/" in kl):
                            continue
                    else:
                        if not kl.endswith(suf):
                            continue
                
                out.append(
                    {
                        "key": key,
                        "size": int((it or {}).get("Size") or 0),
                        "last_modified": (it or {}).get("LastModified"),
                        "etag": str((it or {}).get("ETag") or "").replace('"', ''),
                    }
                )
            except Exception:
                continue
            # Не ограничиваем сбор на этапе цикла, если нам нужна сортировка по дате позже
            # Но ограничиваем общим разумным пределом (например, 1000 объектов для админки)
            if len(out) >= scan_cap:
                break

        if len(out) >= scan_cap:
            break
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
        if not token:
            break

    # Newest first (best-effort).
    try:
        out.sort(key=lambda x: str(x.get("last_modified") or ""), reverse=True)
    except Exception:
        log.debug("s3_list_objects: sort failed", exc_info=True)
    return out[:take]


def presign_put(*, object_key: str, content_type: str | None, expires_seconds: int | None = None) -> str:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = _get_presign_client()
    params: dict[str, object] = {"Bucket": bucket, "Key": object_key}
    if content_type:
        params["ContentType"] = content_type

    try:
        alg = str(getattr(settings, "s3_sse_algorithm", None) or "").strip()
    except Exception:
        alg = ""
    if alg:
        params["ServerSideEncryption"] = alg
        if alg.lower() in {"aws:kms", "aws_kms", "kms"}:
            try:
                kms = str(getattr(settings, "s3_sse_kms_key_id", None) or "").strip()
            except Exception:
                kms = ""
            if kms:
                params["SSEKMSKeyId"] = kms

    if expires_seconds is None:
        try:
            cfg = int(getattr(settings, "s3_presign_upload_expires_seconds", 0) or 0)
            if cfg > 0:
                expires_seconds = cfg
        except Exception:
            expires_seconds = 3600
    expires_seconds = int(expires_seconds or 3600)

    return s3.generate_presigned_url(
        "put_object",
        Params=params,
        ExpiresIn=expires_seconds,
    )


def presign_get(
    *,
    object_key: str,
    bucket: str | None = None,
    expires_seconds: int | None = None,
    response_content_type: str | None = None,
    response_content_disposition: str | None = None,
) -> str:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = bucket or _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = _get_presign_client()
    # Срок ссылки: явный аргумент важнее настройки, настройка важнее 15 минут.
    # При S3_PRESIGN_DOWNLOAD_EXPIRES_SECONDS=0 и вызове без срока int(None)
    # давал TypeError, ExpiresIn оставался None, а boto3 отвечал ошибкой.
    caller_provided = expires_seconds is not None
    if not caller_provided:
        try:
            cfg = int(getattr(settings, "s3_presign_download_expires_seconds", 0) or 0)
        except (TypeError, ValueError):
            cfg = 0
        expires_seconds = cfg if cfg > 0 else 900
        if (getattr(settings, "app_env", "") or "").strip().lower() in {"prod", "production"}:
            # В продакшене ссылка на файл не должна жить долго даже при настройке больше.
            expires_seconds = max(60, min(int(expires_seconds), 300))
    expires_seconds = max(1, int(expires_seconds))
    params: dict[str, object] = {"Bucket": bucket, "Key": object_key}
    if response_content_type:
        params["ResponseContentType"] = str(response_content_type)
    if response_content_disposition:
        params["ResponseContentDisposition"] = str(response_content_disposition)

    return s3.generate_presigned_url(
        "get_object",
        Params=params,
        ExpiresIn=expires_seconds,
    )


def multipart_create(*, object_key: str, content_type: str | None = None) -> str:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = get_s3_client()
    params: dict[str, object] = {"Bucket": bucket, "Key": object_key}
    if content_type:
        params["ContentType"] = content_type

    try:
        alg = str(getattr(settings, "s3_sse_algorithm", None) or "").strip()
    except Exception:
        alg = ""
    if alg:
        params["ServerSideEncryption"] = alg
        if alg.lower() in {"aws:kms", "aws_kms", "kms"}:
            try:
                kms = str(getattr(settings, "s3_sse_kms_key_id", None) or "").strip()
            except Exception:
                kms = ""
            if kms:
                params["SSEKMSKeyId"] = kms
    resp = s3.create_multipart_upload(**params)
    return str(resp.get("UploadId") or "")


def multipart_abort(*, object_key: str, upload_id: str) -> None:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = get_s3_client()
    s3.abort_multipart_upload(Bucket=bucket, Key=object_key, UploadId=upload_id)


def multipart_upload_exists(*, object_key: str, upload_id: str) -> bool:
    """Return True if the multipart upload session exists on S3.

    Some S3-compatible providers return different error codes (NoSuchUpload, NoSuchKey, InternalError).
    We treat any ClientError with those codes as "does not exist".
    """

    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = get_s3_client()
    try:
        s3.list_parts(Bucket=bucket, Key=object_key, UploadId=upload_id, MaxParts=1)
        return True
    except ClientError as e:
        try:
            code = str((e.response or {}).get("Error", {}).get("Code") or "").strip()
        except Exception:
            code = ""
        if code in {"NoSuchUpload", "NoSuchKey"}:
            return False
        # For ambiguous provider errors, assume it does not exist to force a clean restart.
        return False
    except Exception:
        return False


def multipart_list_parts(*, object_key: str, upload_id: str) -> list[dict[str, object]]:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = get_s3_client()
    out: list[dict[str, object]] = []
    marker = 0
    while True:
        kwargs: dict[str, object] = {"Bucket": bucket, "Key": object_key, "UploadId": upload_id}
        if marker:
            kwargs["PartNumberMarker"] = int(marker)
        try:
            resp = s3.list_parts(**kwargs)
        except ClientError as e:
            # Часть S3-совместимых провайдеров отвечает ошибкой на list_parts
            # (NoSuchUpload, NotImplemented, InternalError). Для админки лучше
            # не падать, а показать состояние и дать перезапустить загрузку.
            try:
                code = str((e.response or {}).get("Error", {}).get("Code") or "")
                msg = str((e.response or {}).get("Error", {}).get("Message") or "")
            except Exception:
                code = ""
                msg = ""
            log.warning(
                "multipart_list_parts failed: code=%s message=%s bucket=%s key=%s upload_id=%s",
                code,
                msg,
                bucket,
                object_key,
                upload_id,
            )
            return []
        except Exception as e:
            log.warning(
                "multipart_list_parts failed: err=%s bucket=%s key=%s upload_id=%s",
                type(e).__name__,
                bucket,
                object_key,
                upload_id,
            )
            return []
        parts = resp.get("Parts") or []
        for p in parts:
            try:
                out.append(
                    {
                        "part_number": int(p.get("PartNumber") or 0),
                        "etag": str(p.get("ETag") or ""),
                        "size": int(p.get("Size") or 0),
                    }
                )
            except Exception:
                continue
        nxt = resp.get("NextPartNumberMarker")
        truncated = bool(resp.get("IsTruncated"))
        if not truncated or not nxt:
            break
        try:
            marker = int(nxt)
        except Exception:
            break
    out.sort(key=lambda x: int(x.get("part_number") or 0))
    return out


def multipart_presign_upload_part(
    *,
    object_key: str,
    upload_id: str,
    part_number: int,
    expires_seconds: int | None = None,
) -> str:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = _get_presign_client()
    if expires_seconds is None:
        try:
            cfg = int(getattr(settings, "s3_presign_multipart_part_expires_seconds", 0) or 0)
            if cfg > 0:
                expires_seconds = cfg
        except Exception:
            expires_seconds = 3600
    expires_seconds = int(expires_seconds or 3600)
    return s3.generate_presigned_url(
        "upload_part",
        Params={
            "Bucket": bucket,
            "Key": object_key,
            "UploadId": upload_id,
            "PartNumber": int(part_number),
        },
        ExpiresIn=expires_seconds,
    )


def multipart_complete(
    *,
    object_key: str,
    upload_id: str,
    parts: list[dict[str, object]],
) -> None:
    ensure_bucket_exists()
    rt = _runtime_s3()
    bucket = _rt_str(rt, "s3_bucket") or settings.s3_bucket
    s3 = get_s3_client()
    normalized: list[dict[str, object]] = []
    for p in parts or []:
        try:
            pn = int(p.get("part_number") or p.get("PartNumber") or 0)
            et = str(p.get("etag") or p.get("ETag") or "").strip()
            if not pn or not et:
                continue
            normalized.append({"PartNumber": pn, "ETag": et})
        except Exception:
            continue
    normalized.sort(key=lambda x: int(x.get("PartNumber") or 0))
    if not normalized:
        raise ValueError("no parts to complete")
    s3.complete_multipart_upload(
        Bucket=bucket,
        Key=object_key,
        UploadId=upload_id,
        MultipartUpload={"Parts": normalized},
    )
