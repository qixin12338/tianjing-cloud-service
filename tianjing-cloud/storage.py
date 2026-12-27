"""Unified thread-safe object storage adapter (local filesystem or S3)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import uuid
from typing import Any

_DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "var"


def _validate_key(key: str) -> str:
    if not isinstance(key, str) or not key or "/" in key or "\\" in key or ".." in key:
        raise ValueError("存储键必须为无路径分隔符的 UUID 字符串")
    try:
        parsed = uuid.UUID(key)
    except ValueError as exc:
        raise ValueError("存储键不是有效的 UUID") from exc
    if str(parsed) != key.lower():
        raise ValueError("存储键必须为标准 UUID 字符串")
    return str(parsed)


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=".tj_tmp_")
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copyfile(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class LocalStore:
    mode = "local"

    def __init__(self, data_dir: Path | None = None) -> None:
        base = Path(data_dir) if data_dir is not None else _DEFAULT_DATA_DIR
        self.root = (base.resolve() / "objects")
        self.root.mkdir(parents=True, exist_ok=True)

    def _path_for(self, key: str) -> Path:
        valid_key = _validate_key(key)
        candidate = self.root / valid_key
        if not candidate.is_relative_to(self.root):
            raise ValueError("检测到非法越界存储路径")
        if candidate.is_symlink():
            raise ValueError("禁止使用符号链接对象")
        return candidate

    def put(self, key: str, source: Path) -> None:
        src = Path(source)
        if src.is_symlink() or not src.is_file():
            raise ValueError("上传源文件无效或为符号链接")
        dst = self._path_for(key)
        _atomic_copy(src, dst)

    def fetch(self, key: str, dest: Path) -> None:
        src = self._path_for(key)
        if not src.is_file():
            raise FileNotFoundError("存储对象不存在")
        dst = Path(dest)
        if dst.exists() and dst.is_symlink():
            raise ValueError("目标路径禁止为符号链接")
        _atomic_copy(src, dst)

    def delete(self, key: str) -> None:
        target = self._path_for(key)
        target.unlink(missing_ok=True)


class S3Store:
    mode = "s3"

    def __init__(
        self,
        bucket: str,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        client: Any = None,
    ) -> None:
        if not bucket or not isinstance(bucket, str) or not bucket.strip():
            raise ValueError("S3 存储模式必须配置 TJ_S3_BUCKET")
        self.bucket = bucket.strip()
        if client is not None:
            self._client = client
        else:
            import boto3  # lazy import so local mode does not require boto3

            kwargs: dict[str, Any] = {}
            if endpoint_url:
                kwargs["endpoint_url"] = endpoint_url.strip()
            if region_name:
                kwargs["region_name"] = region_name.strip()
            self._client = boto3.client("s3", **kwargs)

    def put(self, key: str, source: Path) -> None:
        valid_key = _validate_key(key)
        src = Path(source)
        if src.is_symlink() or not src.is_file():
            raise ValueError("上传源文件无效或为符号链接")
        self._client.upload_file(str(src), self.bucket, valid_key)

    def fetch(self, key: str, dest: Path) -> None:
        valid_key = _validate_key(key)
        dst = Path(dest)
        if dst.exists() and dst.is_symlink():
            raise ValueError("目标路径禁止为符号链接")
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=".tj_s3_")
        tmp_path = Path(tmp_name)
        try:
            os.close(fd)
            self._client.download_file(self.bucket, valid_key, str(tmp_path))
            os.replace(tmp_path, dst)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def delete(self, key: str) -> None:
        valid_key = _validate_key(key)
        try:
            self._client.delete_object(Bucket=self.bucket, Key=valid_key)
        except Exception as exc:
            # S3 delete_object is normally idempotent; treat NoSuchKey / 404 as success
            resp = getattr(exc, "response", None) or {}
            code = str((resp.get("Error") or {}).get("Code", ""))
            status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
            if code in ("NoSuchKey", "404") or status == 404:
                return
            raise


def get_store() -> LocalStore | S3Store:
    mode = os.environ.get("TJ_STORAGE", "local").strip().lower() or "local"
    if mode == "local":
        raw_dir = os.environ.get("TJ_DATA_DIR", "").strip()
        return LocalStore(Path(raw_dir) if raw_dir else _DEFAULT_DATA_DIR)
    if mode == "s3":
        bucket = os.environ.get("TJ_S3_BUCKET", "").strip()
        endpoint = os.environ.get("TJ_S3_ENDPOINT", "").strip() or None
        region = os.environ.get("TJ_S3_REGION", "").strip() or None
        return S3Store(bucket=bucket, endpoint_url=endpoint, region_name=region)
    raise ValueError(f"不支持的存储模式 TJ_STORAGE={mode}，仅支持 local 或 s3")
