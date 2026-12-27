"""Source-file storage abstraction.

Two backends behind one interface:
- ``local`` (default): files under UPLOAD_DIR on a shared volume.
- ``s3``: S3-compatible object storage (AWS S3, GCS XML API, MinIO) with
  presigned PUT URLs so clients upload bytes straight to the bucket and the
  API never sees the payload. Enable with STORAGE_BACKEND=s3 + S3_BUCKET.

Keys are logical (``<prefix>/<job_id>_<filename>``); each backend maps them
to its own namespace/directory.
"""

import logging
import os
import shutil
from pathlib import Path
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger("app.services.storage")


class StorageError(Exception):
    pass


def make_storage_key(job_id: str, filename: str) -> str:
    safe = Path(filename).name or "upload.csv"
    prefix = settings.STORAGE_PREFIX.strip("/")
    return f"{prefix}/{job_id}_{safe}" if prefix else f"{job_id}_{safe}"


class LocalStorage:
    backend = "local"

    def __init__(self, root: Optional[str] = None):
        self.root = root or settings.UPLOAD_DIR

    def local_path(self, key: str) -> str:
        # Keys are server-generated; basename keeps them inside the root.
        return os.path.join(self.root, Path(key).name)

    def ensure_local_copy(self, key: str, dest_dir: str) -> str:
        """Return a local path for `key`, copying into dest_dir if needed."""
        src = self.local_path(key)
        dest = os.path.join(dest_dir, Path(key).name)
        os.makedirs(dest_dir, exist_ok=True)
        if os.path.abspath(src) != os.path.abspath(dest):
            if not os.path.exists(src):
                raise StorageError(f"Source file not found for key {key}")
            shutil.copyfile(src, dest)
        return dest

    def exists(self, key: str) -> bool:
        return os.path.exists(self.local_path(key))

    def delete(self, key: str) -> None:
        try:
            os.remove(self.local_path(key))
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"Failed to delete stored object {key}: {e}")

    def generate_presigned_put_url(self, key: str, content_type: str) -> str:
        # Local backend has no presigned URLs; direct multipart upload is used.
        raise StorageError("Presigned uploads require STORAGE_BACKEND=s3")

    def upload_file(self, local_path: str, key: str) -> None:
        dest = self.local_path(key)
        if os.path.abspath(local_path) != os.path.abspath(dest):
            os.makedirs(self.root, exist_ok=True)
            shutil.copyfile(local_path, dest)

    def object_size(self, key: str) -> int:
        return os.path.getsize(self.local_path(key))


class S3Storage:
    backend = "s3"

    def __init__(self, client: Any = None):
        self._client = client
        self.bucket = settings.S3_BUCKET

    @property
    def client(self):
        if self._client is None:
            import boto3

            kwargs: dict[str, Any] = {}
            if settings.S3_REGION:
                kwargs["region_name"] = settings.S3_REGION
            if settings.S3_ENDPOINT_URL:
                kwargs["endpoint_url"] = settings.S3_ENDPOINT_URL
            self._client = boto3.client("s3", **kwargs)
        return self._client

    def ensure_local_copy(self, key: str, dest_dir: str) -> str:
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, Path(key).name)
        try:
            self.client.download_file(self.bucket, key, dest)
        except Exception as e:
            raise StorageError(f"Failed to download {key} from bucket {self.bucket}: {e}") from e
        return dest

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:
            return False

    def delete(self, key: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            logger.warning(f"Failed to delete stored object {key}: {e}")

    def generate_presigned_put_url(self, key: str, content_type: str) -> str:
        return self.client.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=settings.PRESIGNED_URL_EXPIRE_SECONDS,
        )

    def upload_file(self, local_path: str, key: str) -> None:
        self.client.upload_file(local_path, self.bucket, key)

    def object_size(self, key: str) -> int:
        return int(self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"])


def get_storage():
    if settings.STORAGE_BACKEND.lower() == "s3":
        if not settings.S3_BUCKET:
            raise StorageError("S3_BUCKET is required when STORAGE_BACKEND=s3")
        return S3Storage()
    return LocalStorage()


def delete_job_source(job) -> None:
    """Best-effort removal of a job's source bytes (local file or object)."""
    try:
        storage = get_storage()
    except Exception:
        # Fall back to the recorded local path.
        if getattr(job, "file_path", None):
            try:
                os.remove(job.file_path)
            except OSError:
                pass
        return
    if getattr(job, "storage_key", None):
        storage.delete(job.storage_key)
    elif getattr(job, "file_path", None):
        # Local backend: file_path IS the storage location.
        try:
            os.remove(job.file_path)
        except OSError:
            pass
