from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import io
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urlencode, urlparse

from curl_cffi import requests
from fastapi import HTTPException
from PIL import Image

from services.config import DATA_DIR, config
from services.json_file import read_json_object, write_json_file
from utils.timezone import beijing_datetime_from_timestamp, beijing_now, beijing_now_str

IMAGE_INDEX_FILE = DATA_DIR / "image_index.json"
IMAGE_INDEX_LOCK = Lock()
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
_EXT_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_CONTENT_TYPE_EXTS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
}


def content_type_for_image_path(rel: str) -> str:
    return _EXT_CONTENT_TYPES.get(Path(str(rel or "")).suffix.lower(), "image/png")


def _resolve_image_format(image_data: bytes, ext: str = "", content_type: str = "") -> tuple[str, str]:
    raw_ext = _clean(ext).lower()
    raw_ct = _clean(content_type).split(";", 1)[0].strip().lower()
    if raw_ext:
        if not raw_ext.startswith("."):
            raw_ext = f".{raw_ext}"
        if raw_ext == ".jpeg":
            raw_ext = ".jpg"
        if raw_ext not in {".png", ".jpg", ".webp"}:
            raw_ext = ".png"
        return raw_ext, raw_ct if raw_ct in _CONTENT_TYPE_EXTS else _EXT_CONTENT_TYPES[raw_ext]
    if raw_ct in _CONTENT_TYPE_EXTS:
        mapped_ext = _CONTENT_TYPE_EXTS[raw_ct]
        return mapped_ext, _EXT_CONTENT_TYPES[mapped_ext]
    if image_data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(image_data) >= 12 and image_data[:4] == b"RIFF" and image_data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return ".png", "image/png"


class ImageStorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class StoredImage:
    rel: str
    url: str
    storage: str
    size: int


def _clean(value: object) -> str:
    return str(value or "").strip()


def _now_iso() -> str:
    return beijing_now_str()


def _mtime_date(path: Path) -> str:
    return beijing_datetime_from_timestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


def _mtime_datetime(path: Path) -> str:
    return beijing_datetime_from_timestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")


def _safe_relative_path(path: str) -> str:
    value = str(path or "").strip().replace("\\", "/").lstrip("/")
    if not value:
        raise HTTPException(status_code=404, detail="image not found")
    parts = Path(value).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise HTTPException(status_code=404, detail="image not found")
    return Path(*parts).as_posix()


def _image_dimensions(payload: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(payload)) as image:
            return image.size
    except Exception:
        return None


def _is_image_rel(path: str) -> bool:
    try:
        safe_rel = _safe_relative_path(path)
    except HTTPException:
        return False
    return Path(safe_rel).suffix.lower() in IMAGE_EXTENSIONS


def _local_image_path(relative_path: str) -> Path:
    rel = _safe_relative_path(relative_path)
    root = config.images_dir.resolve()
    path = (root / rel).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="image not found") from exc
    return path


def _read_json_object(path: Path) -> dict[str, object]:
    data = read_json_object(path, name=path.name)
    return data if isinstance(data, dict) else {}


def _write_json_object(path: Path, data: dict[str, object]) -> None:
    write_json_file(path, data)


class WebDAVClient:
    def __init__(self, settings: dict[str, object]):
        self.url = _clean(settings.get("webdav_url")).rstrip("/")
        self.username = _clean(settings.get("webdav_username"))
        self.password = _clean(settings.get("webdav_password"))
        self.root_path = _clean(settings.get("webdav_root_path")).strip("/")
        self.session = requests.Session()

    def _auth_kwargs(self) -> dict[str, object]:
        return {"auth": (self.username, self.password)} if self.username or self.password else {}

    def _request(self, method: str, url: str, **kwargs):
        response = self.session.request(method, url, timeout=30, **self._auth_kwargs(), **kwargs)
        if response.status_code >= 400 and not (method == "MKCOL" and response.status_code in {405}):
            raise ImageStorageError(f"WebDAV {method} failed: HTTP {response.status_code}")
        return response

    def remote_url(self, rel: str = "") -> str:
        parts = [part for part in [self.root_path, _safe_relative_path(rel) if rel else ""] if part]
        encoded = "/".join(quote(part, safe="") for item in parts for part in item.split("/") if part)
        return f"{self.url}/{encoded}" if encoded else self.url

    def ensure_dirs(self, rel: str) -> None:
        parts = [part for part in [self.root_path, Path(_safe_relative_path(rel)).parent.as_posix()] if part and part != "."]
        current = self.url
        for item in "/".join(parts).split("/"):
            if not item:
                continue
            current = f"{current}/{quote(item, safe='')}"
            response = self.session.request("MKCOL", current, timeout=30, **self._auth_kwargs())
            if response.status_code in {201, 405}:
                continue
            if response.status_code >= 400:
                raise ImageStorageError(f"WebDAV MKCOL failed: HTTP {response.status_code}")

    def put(self, rel: str, payload: bytes, content_type: str = "image/png") -> str:
        self.ensure_dirs(rel)
        url = self.remote_url(rel)
        self._request("PUT", url, data=payload, headers={"Content-Type": content_type})
        return url

    def get(self, rel: str) -> bytes:
        response = self._request("GET", self.remote_url(rel))
        return bytes(response.content)

    def delete(self, rel: str) -> bool:
        response = self.session.request("DELETE", self.remote_url(rel), timeout=30, **self._auth_kwargs())
        if response.status_code in {200, 202, 204, 404}:
            return response.status_code != 404
        raise ImageStorageError(f"WebDAV DELETE failed: HTTP {response.status_code}")

    def test(self) -> dict[str, object]:
        if not self.url:
            return {"ok": False, "status": 0, "error": "WebDAV URL is required"}
        if urlparse(self.url).scheme not in {"http", "https"}:
            return {"ok": False, "status": 0, "error": "invalid WebDAV URL"}
        test_rel = ".chatgpt2api_webdav_test.txt"
        try:
            self.put(test_rel, b"chatgpt2api webdav test\n", content_type="text/plain")
            self.delete(test_rel)
            return {"ok": True, "status": 200, "error": None}
        except ImageStorageError as exc:
            return {"ok": False, "status": 0, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": 0, "error": str(exc) or exc.__class__.__name__}
        finally:
            self.session.close()



def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class S3ImageClient:
    """Path-style AWS SigV4 client compatible with Cloudflare R2, Qiniu Kodo S3, and MinIO."""

    def __init__(self, settings: dict[str, object]):
        self.endpoint = _clean(settings.get("s3_endpoint")).rstrip("/")
        self.region = _clean(settings.get("s3_region")) or "auto"
        self.bucket = _clean(settings.get("s3_bucket")).strip("/")
        self.access_key_id = _clean(settings.get("s3_access_key_id"))
        self.secret_access_key = _clean(settings.get("s3_secret_access_key"))
        self.prefix = _clean(settings.get("s3_prefix")).strip("/")
        self.session = requests.Session()

    def _validate(self) -> None:
        parsed = urlparse(self.endpoint)
        if not self.endpoint or parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ImageStorageError("invalid S3 endpoint URL")
        missing = []
        if not self.bucket:
            missing.append("Bucket")
        if not self.access_key_id:
            missing.append("Access Key ID")
        if not self.secret_access_key:
            missing.append("Secret Access Key")
        if missing:
            raise ImageStorageError("S3 配置不完整：缺少 " + "、".join(missing))

    def object_key(self, rel: str) -> str:
        safe_rel = _safe_relative_path(rel)
        return f"{self.prefix}/{safe_rel}" if self.prefix else safe_rel

    def _canonical_path(self, key: str = "") -> str:
        base_path = urlparse(self.endpoint).path.rstrip("/")
        path = f"{base_path}/{quote(self.bucket, safe='')}"
        if key:
            path += f"/{quote(key.lstrip('/'), safe='/')}"
        return path

    def remote_url(self, rel: str = "") -> str:
        parsed = urlparse(self.endpoint)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return f"{origin}{self._canonical_path(self.object_key(rel) if rel else '')}"

    def _aws_v4_headers(
        self,
        method: str,
        canonical_uri: str,
        *,
        query: dict[str, str] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[str, dict[str, str]]:
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        encoded_query = urlencode(sorted((query or {}).items()))
        payload_hash = _sha256_hex(body)
        host = urlparse(self.endpoint).netloc
        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = str(v).strip()
        sorted_items = sorted((k.lower(), " ".join(str(v).strip().split())) for k, v in headers.items())
        canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted_items)
        signed_headers = ";".join(k for k, _ in sorted_items)
        canonical_request = "\n".join([
            method.upper(),
            canonical_uri,
            encoded_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ])
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            _sha256_hex(canonical_request.encode("utf-8")),
        ])
        k_date = _hmac_sha256(("AWS4" + self.secret_access_key).encode("utf-8"), date_stamp)
        k_region = _hmac_sha256(k_date, self.region)
        k_service = _hmac_sha256(k_region, "s3")
        k_signing = _hmac_sha256(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        request_headers = dict(headers)
        request_headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return encoded_query, request_headers

    def _request(
        self,
        method: str,
        key: str = "",
        *,
        query: dict[str, str] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ):
        self._validate()
        parsed = urlparse(self.endpoint)
        canonical_uri = self._canonical_path(key)
        encoded_query, headers = self._aws_v4_headers(
            method, canonical_uri, query=query, body=body, extra_headers=extra_headers
        )
        url = f"{parsed.scheme}://{parsed.netloc}{canonical_uri}"
        if encoded_query:
            url += f"?{encoded_query}"
        return self.session.request(method.upper(), url, headers=headers, data=body, timeout=timeout)

    def put(self, rel: str, payload: bytes, content_type: str = "image/png") -> str:
        key = self.object_key(rel)
        resp = self._request("PUT", key, body=payload, extra_headers={"Content-Type": content_type})
        if resp.status_code >= 400:
            detail = (resp.text or "").strip().replace("\n", " ")[:180]
            raise ImageStorageError(f"S3 PUT failed: HTTP {resp.status_code}" + (f" ({detail})" if detail else ""))
        return self.remote_url(rel)

    def get(self, rel: str) -> bytes:
        resp = self._request("GET", self.object_key(rel))
        if resp.status_code == 404:
            raise HTTPException(status_code=404, detail="image not found")
        if resp.status_code >= 400:
            raise ImageStorageError(f"S3 GET failed: HTTP {resp.status_code}")
        return bytes(resp.content)

    def delete(self, rel: str) -> bool:
        resp = self._request("DELETE", self.object_key(rel))
        if resp.status_code in {200, 202, 204, 404}:
            return resp.status_code != 404
        raise ImageStorageError(f"S3 DELETE failed: HTTP {resp.status_code}")

    def test(self) -> dict[str, object]:
        test_rel = ".chatgpt2api_s3_test.txt"
        try:
            self.put(test_rel, b"chatgpt2api s3 test\n", content_type="text/plain")
            self.delete(test_rel)
            return {"ok": True, "status": 200, "error": None}
        except ImageStorageError as exc:
            return {"ok": False, "status": 0, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": 0, "error": str(exc) or exc.__class__.__name__}
        finally:
            self.session.close()


class ImageStorageService:
    def __init__(self, index_file: Path = IMAGE_INDEX_FILE):
        self.index_file = index_file
        self._index_lock = IMAGE_INDEX_LOCK

    def settings(self) -> dict[str, object]:
        return config.get_image_storage_settings()

    def provider(self) -> str:
        prov = _clean(self.settings().get("provider")).lower()
        return "s3" if prov == "s3" else "webdav"

    def mode(self) -> str:
        return _clean(self.settings().get("mode")) or "local"

    def _remote_client(self, settings: dict[str, object] | None = None, provider: str | None = None):
        cfg = settings if settings is not None else self.settings()
        prov = (provider or _clean(cfg.get("provider")) or "webdav").lower()
        return S3ImageClient(cfg) if prov == "s3" else WebDAVClient(cfg)

    def _load_index(self) -> dict[str, dict[str, object]]:
        raw = _read_json_object(self.index_file)
        items = raw.get("items")
        if not isinstance(items, dict):
            return {}
        return {str(key): value for key, value in items.items() if isinstance(value, dict)}

    def _load_clean_index(self) -> dict[str, dict[str, object]]:
        items = self._load_index()
        return {rel: item for rel, item in items.items() if _is_image_rel(rel)}

    def _save_index(self, items: dict[str, dict[str, object]]) -> None:
        _write_json_object(self.index_file, {"items": items})

    def _public_url(self, rel: str, base_url: str | None = None) -> str:
        settings = self.settings()
        safe_rel = _safe_relative_path(rel).lstrip("/")
        pub = _clean(settings.get("public_base_url")).rstrip("/")
        if pub:
            enabled = bool(settings.get("enabled"))
            prov = _clean(settings.get("provider")).lower()
            mode = _clean(settings.get("mode")).lower()
            prefix = _clean(settings.get("s3_prefix")).strip("/")
            if enabled and prov == "s3" and mode in {"s3", "both"} and prefix:
                if pub.endswith(f"/{prefix}"):
                    return f"{pub}/{safe_rel}"
                return f"{pub}/{prefix}/{safe_rel}"
            return f"{pub}/{safe_rel}"
        return f"{(base_url or config.base_url).rstrip('/')}/images/{safe_rel}"

    def make_relative_path(self, image_data: bytes, ext: str = ".png") -> str:
        norm_ext, _ = _resolve_image_format(image_data, ext=ext)
        file_hash = hashlib.md5(image_data).hexdigest()
        filename = f"{int(time.time())}_{file_hash}{norm_ext}"
        now = beijing_now()
        relative_dir = Path(now.strftime("%Y"), now.strftime("%m"), now.strftime("%d"))
        return f"{relative_dir.as_posix()}/{filename}"

    def save(
        self,
        image_data: bytes,
        base_url: str | None = None,
        *,
        ext: str = "",
        content_type: str = "",
    ) -> StoredImage:
        config.cleanup_old_images()
        resolved_ext, resolved_ct = _resolve_image_format(image_data, ext=ext, content_type=content_type)
        rel = self.make_relative_path(image_data, ext=resolved_ext)
        settings = self.settings()
        prov = "s3" if _clean(settings.get("provider")).lower() == "s3" else "webdav"
        mode = self.mode()
        if mode not in {"local", "webdav", "s3", "both"}:
            mode = "local"
        stored_local = False
        stored_remote = False
        remote_url = ""

        if mode in {"local", "both"}:
            path = _local_image_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image_data)
            stored_local = True

        if mode in {"webdav", "s3", "both"}:
            client = self._remote_client(settings, prov)
            try:
                remote_url = client.put(rel, image_data, content_type=resolved_ct)
            finally:
                client.session.close()
            stored_remote = True

        dimensions = _image_dimensions(image_data)
        item = {
            "rel": rel,
            "path": rel,
            "name": Path(rel).name,
            "date": "-".join(rel.split("/")[:3]),
            "size": len(image_data),
            "created_at": _now_iso(),
            "storage": "both" if stored_local and stored_remote else (prov if stored_remote else "local"),
            "local": stored_local,
            "webdav": stored_remote and prov == "webdav",
            "s3": stored_remote and prov == "s3",
            "remote_provider": prov if stored_remote else "",
            "remote_url": remote_url,
        }
        if dimensions:
            item["width"], item["height"] = dimensions
        with self._index_lock:
            items = self._load_clean_index()
            items[rel] = item
            self._save_index(items)
        return StoredImage(rel=rel, url=self._public_url(rel, base_url), storage=str(item["storage"]), size=len(image_data))

    def get_bytes(self, rel: str) -> bytes:
        safe_rel = _safe_relative_path(rel)
        if not _is_image_rel(safe_rel):
            raise HTTPException(status_code=404, detail="image not found")
        path = _local_image_path(safe_rel)
        if path.is_file():
            return path.read_bytes()
        item = self._load_clean_index().get(safe_rel, {})
        if item.get("s3"):
            client = S3ImageClient(self.settings())
            try:
                return client.get(safe_rel)
            finally:
                client.session.close()
        if item.get("webdav"):
            client = WebDAVClient(self.settings())
            try:
                return client.get(safe_rel)
            finally:
                client.session.close()
        raise HTTPException(status_code=404, detail="image not found")

    def exists(self, rel: str) -> bool:
        safe_rel = _safe_relative_path(rel)
        if not _is_image_rel(safe_rel):
            return False
        if _local_image_path(safe_rel).is_file():
            return True
        item = self._load_clean_index().get(safe_rel, {})
        return bool(item.get("s3") or item.get("webdav"))

    def has_local(self, rel: str) -> bool:
        safe_rel = _safe_relative_path(rel)
        return _is_image_rel(safe_rel) and _local_image_path(safe_rel).is_file()

    def list_items(
        self,
        base_url: str,
        start_date: str = "",
        end_date: str = "",
        *,
        refresh_index: bool = True,
        verify_existing: bool = True,
    ) -> list[dict[str, object]]:
        with self._index_lock:
            indexed = self._load_clean_index()
            root = config.images_dir
            changed = False
            if refresh_index:
                for path in root.rglob("*"):
                    if not path.is_file() or not _is_image_rel(path.name):
                        continue
                    rel = path.relative_to(root).as_posix()
                    if rel in indexed:
                        continue
                    dimensions = None
                    try:
                        dimensions = _image_dimensions(path.read_bytes())
                    except Exception:
                        dimensions = None
                    indexed[rel] = {
                        "rel": rel,
                        "path": rel,
                        "name": path.name,
                        "date": "-".join(rel.split("/")[:3]) if len(rel.split("/")) >= 4 else _mtime_date(path),
                        "size": path.stat().st_size,
                        "created_at": _mtime_datetime(path),
                        "storage": "local",
                        "local": True,
                        "webdav": False,
                        **({"width": dimensions[0], "height": dimensions[1]} if dimensions else {}),
                    }
                    changed = True

            items: list[dict[str, object]] = []
            for rel, item in list(indexed.items()):
                if not _is_image_rel(rel):
                    indexed.pop(rel, None)
                    changed = True
                    continue
                if verify_existing:
                    local = _local_image_path(rel).is_file()
                    webdav = bool(item.get("webdav"))
                    s3 = bool(item.get("s3"))
                    remote_prov = "s3" if s3 else ("webdav" if webdav else "")
                    if not local and not remote_prov:
                        indexed.pop(rel, None)
                        changed = True
                        continue
                    storage = "both" if local and remote_prov else (remote_prov or "local")
                    if item.get("local") != local or item.get("storage") != storage:
                        item = {
                            **item,
                            "local": local,
                            "storage": storage,
                        }
                        indexed[rel] = item
                        changed = True
                day = str(item.get("date") or "")
                if start_date and day < start_date:
                    continue
                if end_date and day > end_date:
                    continue
                items.append({
                    **item,
                    "rel": rel,
                    "path": rel,
                    "url": self._public_url(rel, base_url),
                })
            if changed:
                self._save_index(indexed)
        items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return items

    def delete(self, rel: str) -> bool:
        safe_rel = _safe_relative_path(rel)
        removed = False
        path = _local_image_path(safe_rel)
        if path.is_file():
            path.unlink()
            removed = True
        with self._index_lock:
            items = self._load_clean_index()
            item = items.get(safe_rel, {})
            settings = self.settings()
            for prov in ("s3", "webdav"):
                if not item.get(prov):
                    continue
                client = self._remote_client(settings, prov)
                try:
                    removed = client.delete(safe_rel) or removed
                except ImageStorageError:
                    if not removed:
                        raise
                finally:
                    client.session.close()
            if safe_rel in items:
                items.pop(safe_rel, None)
                self._save_index(items)
        return removed

    def sync_all(self) -> dict[str, int]:
        settings = self.settings()
        prov = "s3" if _clean(settings.get("provider")).lower() == "s3" else "webdav"
        if self.mode() not in {"webdav", "s3", "both"}:
            raise ImageStorageError("云端图片存储未启用")
        uploaded = 0
        skipped = 0
        failed = 0
        with self._index_lock:
            items = self._load_clean_index()
            client = self._remote_client(settings, prov)
            try:
                for path in sorted(config.images_dir.rglob("*")):
                    if not path.is_file() or not _is_image_rel(path.name):
                        continue
                    rel = path.relative_to(config.images_dir).as_posix()
                    item = items.get(rel, {})
                    if item.get(prov):
                        skipped += 1
                        continue
                    try:
                        payload = path.read_bytes()
                        remote_url = client.put(rel, payload, content_type=content_type_for_image_path(rel))
                        dimensions = _image_dimensions(payload)
                        items[rel] = {
                            **item,
                            "rel": rel,
                            "path": rel,
                            "name": path.name,
                            "date": "-".join(rel.split("/")[:3]) if len(rel.split("/")) >= 4 else _mtime_date(path),
                            "size": len(payload),
                            "created_at": str(item.get("created_at") or _mtime_datetime(path)),
                            "storage": "both",
                            "local": True,
                            "webdav": bool(item.get("webdav")) or prov == "webdav",
                            "s3": bool(item.get("s3")) or prov == "s3",
                            "remote_provider": prov,
                            "remote_url": remote_url,
                            **({"width": dimensions[0], "height": dimensions[1]} if dimensions else {}),
                        }
                        uploaded += 1
                    except Exception:
                        failed += 1
                self._save_index(items)
            finally:
                client.session.close()
        return {"uploaded": uploaded, "skipped": skipped, "failed": failed}

    def test_connection(self) -> dict[str, object]:
        return self._remote_client().test()

    def test_webdav(self) -> dict[str, object]:
        return self.test_connection()


image_storage_service = ImageStorageService()
