"""Azure Blob Storage for exports (OKF bundles, index profiles).

In Azure the app uses its managed identity (`GB_BLOB_ACCOUNT_URL`; role Storage Blob Data Contributor on the
container). For local development and tests, `GB_BLOB_CONNECTION_STRING` points at Azurite, the storage emulator.
The SDK retries transient failures (timeouts, 408/429/5xx) with exponential backoff; anything still failing is
raised as BlobError with a message that says what to check, never a stack trace for the caller.
"""

from __future__ import annotations

import datetime as dt
import re

from .config import get_settings


class BlobError(RuntimeError):
    pass


def enabled() -> bool:
    st = get_settings()
    return bool(st.blob_account_url or st.blob_connection_string)


def _service():
    from azure.core.exceptions import AzureError
    from azure.storage.blob import BlobServiceClient, ExponentialRetry

    st = get_settings()
    # storage SDK default waits 15 s, 18 s, 24 s ...; 1 s, 3 s, 9 s is enough and keeps API calls responsive
    kw = {"retry_policy": ExponentialRetry(initial_backoff=1, increment_base=3, retry_total=st.blob_retries),
          "connection_timeout": 10, "read_timeout": st.blob_timeout_s}
    try:
        if st.blob_connection_string:
            return BlobServiceClient.from_connection_string(st.blob_connection_string, **kw)
        if st.blob_account_url:
            from azure.identity import DefaultAzureCredential

            return BlobServiceClient(st.blob_account_url, credential=DefaultAzureCredential(), **kw)
    except (AzureError, ValueError) as e:
        raise BlobError(f"blob storage misconfigured: {e}") from e
    raise BlobError("blob storage not configured: set GB_BLOB_ACCOUNT_URL (managed identity) or "
                    "GB_BLOB_CONNECTION_STRING (Azurite)")


def _container():
    from azure.core.exceptions import AzureError, ResourceExistsError

    st = get_settings()
    c = _service().get_container_client(st.blob_container)
    try:
        c.create_container()
    except ResourceExistsError:
        pass
    except AzureError as e:
        if getattr(e, "status_code", None) == 403:       # no create right: the container must already exist
            return c
        raise BlobError(_hint(e)) from e
    return c


def _hint(e: Exception) -> str:
    code = getattr(e, "status_code", None)
    if code in (401, 403):
        return f"blob storage denied access ({code}): give the app identity 'Storage Blob Data Contributor' " \
               "on the container"
    if code == 404:
        return "blob container or account not found: check GB_BLOB_ACCOUNT_URL and GB_BLOB_CONTAINER"
    return f"blob storage unavailable after retries: {str(e).splitlines()[0][:200]}"


def safe_name(*parts: str) -> str:
    return "/".join(re.sub(r"[^A-Za-z0-9_.=-]+", "-", p).strip("-") for p in parts if p)


def stamp() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def upload(name: str, data: bytes, content_type: str = "application/octet-stream") -> dict:
    from azure.core.exceptions import AzureError
    from azure.storage.blob import ContentSettings

    c = _container()
    try:
        b = c.upload_blob(name, data, overwrite=True, content_settings=ContentSettings(content_type=content_type))
    except AzureError as e:
        raise BlobError(_hint(e)) from e
    return {"container": c.container_name, "blob": name, "bytes": len(data), "url": b.url}


def download(name: str) -> bytes:
    from azure.core.exceptions import AzureError

    try:
        return _container().download_blob(name).readall()
    except AzureError as e:
        raise BlobError(_hint(e)) from e
