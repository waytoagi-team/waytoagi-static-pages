"""Upload offloaded files to OSS (content-addressed, immutable). Runs in deploy, before the Pages deploy."""
import os
import time

from . import creds
from .assemble import MEDIA_CACHE

CACHE_CONTROL = "public, max-age=31536000, immutable"  # served as-is through the www /_media/* rule
MULTIPART_THRESHOLD = 16 * 1024 * 1024
PART_SIZE = 8 * 1024 * 1024
SOCKET_TIMEOUT = (10, 60)  # requests: connect timeout, read inactivity timeout (seconds)
MAX_ATTEMPTS = 3
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}


def bucket(manifest):
    import oss2

    kid, secret = creds.media_upload()
    md = manifest.media
    return oss2.Bucket(oss2.Auth(kid, secret), f"https://{md['endpoint']}", md["bucket"],
                       connect_timeout=SOCKET_TIMEOUT)


class _Progress:
    """One flushed, rate-limited byte counter per file; retries never double-count bytes."""
    def __init__(self, index, count, size):
        self.label = f"media [{index}/{count}]"
        self.size = size
        self.sent = 0
        self.last = float("-inf")

    def report(self, status):
        print(f"{self.label} {status} {self.sent}/{self.size} bytes", flush=True)
        self.last = time.monotonic()

    def update(self, sent, _total=None):
        self.sent = min(self.size, max(self.sent, sent))
        if time.monotonic() - self.last >= 1:
            self.report("uploading")


def _retry(operation, stage, progress, *, missing_ok=False):
    import oss2
    from requests import exceptions as network

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return operation()
        except Exception as error:
            if missing_ok and isinstance(error, oss2.exceptions.NotFound):
                return None
            transient_network = (
                isinstance(error, oss2.exceptions.RequestError) and
                isinstance(error.exception, (network.Timeout, network.ConnectionError, TimeoutError, ConnectionError)) and
                not isinstance(error.exception, network.SSLError)
            )
            transient = (transient_network or
                         isinstance(error, oss2.exceptions.ServerError) and error.status in TRANSIENT_STATUS)
            if not transient or attempt == MAX_ATTEMPTS:
                # SDK exceptions can contain signed URLs, headers and response bodies.
                raise RuntimeError(f"{progress.label} {stage} failed (attempt {attempt}/{MAX_ATTEMPTS})") from None
            progress.report(f"{stage} retry {attempt}/{MAX_ATTEMPTS - 1}")
            time.sleep(2 ** (attempt - 1))


def _multipart(bk, key, filename, size, headers, progress):
    import oss2

    part_size = oss2.determine_part_size(size, preferred_size=PART_SIZE)
    result = _retry(lambda: bk.init_multipart_upload(key, headers=headers), "init", progress)
    upload_id = result.upload_id
    parts = []
    # Explicit ETags avoid resumable_upload's ListParts permission. No abort call:
    # AbortMultipartUpload also requires a permission our uploader does not have.
    with open(filename, "rb") as source:
        for offset in range(0, size, part_size):
            number = len(parts) + 1
            length = min(part_size, size - offset)

            def upload_part():
                source.seek(offset)  # retries must start at the same byte, not the failed read position
                return bk.upload_part(key, upload_id, number, oss2.SizedFileAdapter(source, length),
                                      progress_callback=lambda sent, total: progress.update(offset + sent))

            result = _retry(upload_part, f"part {number}", progress)
            parts.append(oss2.models.PartInfo(number, result.etag, size=length, part_crc=result.crc))
            progress.update(offset + length)
    progress.report("completing")
    _retry(lambda: bk.complete_multipart_upload(key, upload_id, parts), "complete", progress)


def offloaded(state, paths=None):
    """{key: entry} for every offloaded file in the given mounts (all mounts by default)."""
    out = {}
    for path, mount in state["mounts"].items():
        if paths is None or path in paths:
            for entry in mount.get("offloaded", {}).values():
                out[entry["key"]] = entry
    return out


def upload_missing(manifest, state):
    """Put objects that are not in the bucket yet; an existing key already holds identical content."""
    items = offloaded(state)
    if not items:
        return []
    bk = bucket(manifest)
    uploaded = []
    for index, (key, e) in enumerate(sorted(items.items()), 1):
        progress = _Progress(index, len(items), e["size"])
        progress.report("checking")
        meta = _retry(lambda: bk.head_object(key), "head", progress, missing_ok=True)
        if meta is not None and meta.headers.get("x-oss-meta-sha256") == e["sha256"]:
            progress.report("skipped")
            continue
        filename = MEDIA_CACHE / os.path.basename(key)
        if filename.stat().st_size != e["size"]:
            raise RuntimeError(f"{progress.label} local size does not match manifest")
        headers = {
            "Content-Type": e["content_type"],
            "Cache-Control": CACHE_CONTROL,
            "x-oss-meta-sha256": e["sha256"],
        }
        progress.report("uploading")
        if e["size"] >= MULTIPART_THRESHOLD:
            _multipart(bk, key, filename, e["size"], headers, progress)
        else:
            _retry(lambda: bk.put_object_from_file(key, str(filename), headers=headers,
                                                  progress_callback=progress.update), "put", progress)
        progress.sent = e["size"]
        progress.report("uploaded")
        uploaded.append(key)
    return uploaded
