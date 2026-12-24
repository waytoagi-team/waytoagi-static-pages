"""OSS upload contracts; all storage calls are mocked (no credentials or OSS writes)."""
import io
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import oss2
from staticpages import media


def service_error(status):
    return oss2.exceptions.ServerError(status, {}, b"", {"Code": "TestError", "Message": "SECRET"})


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)
        self.key = "_media/hash.mp4"
        self.entry = {"key": self.key, "sha256": "hash", "content_type": "video/mp4", "size": 19}
        self.state = {"mounts": {"/a/": {"offloaded": {"a.mp4": self.entry}},
                                 "/b/": {"offloaded": {"duplicate.mp4": self.entry}}}}
        (self.cache / "hash.mp4").write_bytes(b"abcdefghijklmnopqrs")
        self.bk = Mock(spec=oss2.Bucket)
        self.bk.head_object.side_effect = oss2.exceptions.NotFound(404, {}, b"", {})
        self.bk.init_multipart_upload.return_value = SimpleNamespace(upload_id="PRIVATE-ID")
        self.bk.upload_part.return_value = SimpleNamespace(etag="etag", crc=123)
        for p in [patch.object(media, "bucket", return_value=self.bk),
                  patch.object(media, "MEDIA_CACHE", self.cache)]:
            p.start()
            self.addCleanup(p.stop)
        self.output = io.StringIO()

    def upload(self):
        with redirect_stdout(self.output):
            return media.upload_missing(SimpleNamespace(media={}), self.state)

    @property
    def headers(self):
        return {"Content-Type": "video/mp4", "Cache-Control": media.CACHE_CONTROL,
                "x-oss-meta-sha256": "hash"}

    def test_small_upload_headers_progress_and_deduplication(self):
        def put(key, filename, headers, progress_callback):
            self.assertEqual(Path(filename).read_bytes(), b"abcdefghijklmnopqrs")
            progress_callback(7, 19)
            self.assertIn("uploading", self.output.getvalue())
        self.bk.put_object_from_file.side_effect = put
        self.assertEqual(self.upload(), [self.key])
        self.assertEqual(self.bk.put_object_from_file.call_count, 1)
        self.assertEqual(self.bk.put_object_from_file.call_args.kwargs["headers"], self.headers)
        self.assertIn("uploaded 19/19", self.output.getvalue())

    def test_matching_sha_skips_without_local_file(self):
        (self.cache / "hash.mp4").unlink()
        self.bk.head_object.side_effect = None
        self.bk.head_object.return_value.headers = {"x-oss-meta-sha256": "hash"}
        self.assertEqual(self.upload(), [])
        self.bk.put_object_from_file.assert_not_called()
        self.bk.init_multipart_upload.assert_not_called()
        self.assertIn("skipped", self.output.getvalue())

    def test_multipart_streams_ordered_parts_and_preserves_metadata(self):
        seen = []
        def part(key, upload_id, number, data, progress_callback):
            payload = data.read()
            seen.append((number, payload))
            progress_callback(len(payload), len(payload))
            self.assertNotIn(" uploaded ", self.output.getvalue())
            return SimpleNamespace(etag=f"etag-{number}", crc=number)
        self.bk.upload_part.side_effect = part
        with patch.object(media, "MULTIPART_THRESHOLD", 19), patch.object(media, "PART_SIZE", 8), \
                patch("oss2.determine_part_size", return_value=8):
            self.assertEqual(self.upload(), [self.key])
        self.assertEqual(seen, [(1, b"abcdefgh"), (2, b"ijklmnop"), (3, b"qrs")])
        self.bk.init_multipart_upload.assert_called_once_with(self.key, headers=self.headers)
        parts = self.bk.complete_multipart_upload.call_args.args[2]
        self.assertEqual([(p.part_number, p.etag) for p in parts],
                         [(1, "etag-1"), (2, "etag-2"), (3, "etag-3")])
        self.bk.put_object_from_file.assert_not_called()
        self.bk.list_parts.assert_not_called()
        self.bk.abort_multipart_upload.assert_not_called()
        self.assertNotIn("PRIVATE-ID", self.output.getvalue())

    def test_transient_part_retry_reopens_same_slice(self):
        seen = []
        def part(key, upload_id, number, data, progress_callback):
            seen.append((number, data.read()))
            if len(seen) == 1:
                progress_callback(8, 8)
                raise oss2.exceptions.RequestError(TimeoutError("SECRET"))
            return SimpleNamespace(etag="ok", crc=123)
        self.bk.upload_part.side_effect = part
        with patch.object(media, "MULTIPART_THRESHOLD", 1), patch("oss2.determine_part_size", return_value=8), \
                patch.object(media.time, "sleep") as sleep:
            self.assertEqual(self.upload(), [self.key])
        self.assertEqual(seen[:2], [(1, b"abcdefgh"), (1, b"abcdefgh")])
        self.assertEqual(b"".join(p for _, p in seen[1:]), b"abcdefghijklmnopqrs")
        sleep.assert_called_once_with(1)
        self.assertNotIn("SECRET", self.output.getvalue())

    def test_retry_exhaustion_and_permanent_failures_do_not_complete(self):
        for status, attempts in [(408, 3), (429, 3), (500, 3), (502, 3), (503, 3), (504, 3),
                                 (400, 1), (403, 1), (404, 1), (501, 1)]:
            with self.subTest(status=status):
                self.bk.reset_mock()
                self.bk.upload_part.side_effect = service_error(status)
                with patch.object(media, "MULTIPART_THRESHOLD", 1), patch.object(media.time, "sleep"), \
                        self.assertRaises(RuntimeError) as error:
                    self.upload()
                self.assertEqual(self.bk.upload_part.call_count, attempts)
                self.bk.complete_multipart_upload.assert_not_called()
                self.bk.abort_multipart_upload.assert_not_called()
                self.assertNotIn("SECRET", str(error.exception))

    def test_head_transient_retry_but_permission_error_is_not_missing(self):
        self.bk.head_object.side_effect = [service_error(503), SimpleNamespace(headers={})]
        with patch.object(media.time, "sleep"):
            self.assertEqual(self.upload(), [self.key])
        self.bk.reset_mock()
        self.bk.head_object.side_effect = service_error(403)
        with self.assertRaises(RuntimeError):
            self.upload()
        self.bk.put_object_from_file.assert_not_called()
        self.bk.init_multipart_upload.assert_not_called()

    def test_completion_failure_never_reports_uploaded(self):
        self.bk.complete_multipart_upload.side_effect = service_error(503)
        with patch.object(media, "MULTIPART_THRESHOLD", 1), patch.object(media.time, "sleep"), \
                self.assertRaises(RuntimeError):
            self.upload()
        self.assertEqual(self.bk.complete_multipart_upload.call_count, 3)
        self.assertNotIn(" uploaded ", self.output.getvalue())

    def test_lost_completion_response_then_no_such_upload_fails_closed(self):
        self.bk.complete_multipart_upload.side_effect = [
            oss2.exceptions.RequestError(TimeoutError("SECRET")),
            oss2.exceptions.NoSuchUpload(404, {}, b"", {}),
        ]
        with patch.object(media, "MULTIPART_THRESHOLD", 1), patch.object(media.time, "sleep"), \
                self.assertRaises(RuntimeError):
            self.upload()
        self.assertEqual(self.bk.complete_multipart_upload.call_count, 2)
        self.assertNotIn(" uploaded ", self.output.getvalue())

    def test_mismatched_sha_is_uploaded(self):
        self.bk.head_object.side_effect = None
        self.bk.head_object.return_value.headers = {"x-oss-meta-sha256": "other"}
        self.assertEqual(self.upload(), [self.key])
        self.bk.put_object_from_file.assert_called_once()

    def test_small_retry_sends_full_file_and_stops_at_limit(self):
        seen = []
        def put(key, filename, headers, progress_callback):
            seen.append(Path(filename).read_bytes())
            progress_callback(19, 19)
            raise oss2.exceptions.RequestError(TimeoutError("SECRET"))
        self.bk.put_object_from_file.side_effect = put
        with patch.object(media.time, "sleep") as sleep, self.assertRaises(RuntimeError):
            self.upload()
        self.assertEqual(seen, [b"abcdefghijklmnopqrs"] * 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        self.assertNotIn(" uploaded ", self.output.getvalue())

    def test_init_failure_is_bounded_and_does_not_upload_parts(self):
        self.bk.init_multipart_upload.side_effect = service_error(503)
        with patch.object(media, "MULTIPART_THRESHOLD", 1), patch.object(media.time, "sleep"), \
                self.assertRaises(RuntimeError):
            self.upload()
        self.assertEqual(self.bk.init_multipart_upload.call_count, 3)
        self.bk.upload_part.assert_not_called()
        self.bk.complete_multipart_upload.assert_not_called()

    def test_local_size_mismatch_fails_before_writing(self):
        self.entry["size"] = 20
        with self.assertRaisesRegex(RuntimeError, "local size"):
            self.upload()
        self.bk.put_object_from_file.assert_not_called()
        self.bk.init_multipart_upload.assert_not_called()

    def test_zero_byte_file_uses_simple_put(self):
        self.entry["size"] = 0
        (self.cache / "hash.mp4").write_bytes(b"")
        self.assertEqual(self.upload(), [self.key])
        self.bk.put_object_from_file.assert_called_once()
        self.bk.init_multipart_upload.assert_not_called()

    def test_real_sdk_over_local_http_only(self):
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def respond(self, status, body=b"", headers=None):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self):
                requests.append(("HEAD", self.path, dict(self.headers), b""))
                self.respond(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append(("POST", self.path, dict(self.headers), body))
                if "uploads" in self.path:
                    self.respond(200, b"<InitiateMultipartUploadResult><UploadId>local-id</UploadId>"
                                 b"</InitiateMultipartUploadResult>")
                else:
                    self.respond(200, b"<CompleteMultipartUploadResult><ETag>done</ETag>"
                                 b"</CompleteMultipartUploadResult>")

            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append(("PUT", self.path, dict(self.headers), body))
                number = parse_qs(urlsplit(self.path).query).get("partNumber", ["0"])[0]
                self.respond(200, headers={"ETag": f'"etag-{number}"'})

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Dummy credentials, loopback endpoint and no OSS access, exercising the real SDK adapters/XML.
            bk = oss2.Bucket(oss2.Auth("dummy", "dummy"), f"http://127.0.0.1:{server.server_port}",
                             "local", connect_timeout=media.SOCKET_TIMEOUT)
            with patch.object(media, "bucket", return_value=bk), \
                    patch.object(media, "MULTIPART_THRESHOLD", 1), \
                    patch("oss2.determine_part_size", return_value=8), \
                    patch.object(bk.session, "do_request", wraps=bk.session.do_request) as send:
                self.assertEqual(self.upload(), [self.key])
            self.assertTrue(all(c.kwargs["timeout"] == (10, 60) for c in send.call_args_list))
            self.assertEqual([r[0] for r in requests], ["HEAD", "POST", "PUT", "PUT", "PUT", "POST"])
            self.assertEqual(b"".join(r[3] for r in requests if r[0] == "PUT"), b"abcdefghijklmnopqrs")
            for key, value in self.headers.items():
                self.assertEqual(requests[1][2][key], value)
            self.assertIn(b"<PartNumber>3</PartNumber>", requests[-1][3])
            self.assertIn(b"etag-3", requests[-1][3])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_no_items_never_opens_bucket(self):
        self.state = {"mounts": {}}
        with patch.object(media, "bucket") as factory:
            self.assertEqual(self.upload(), [])
        factory.assert_not_called()


class ConfigurationTest(unittest.TestCase):
    def test_nontransient_client_errors_are_not_retried(self):
        from requests import exceptions as network
        for cause in [network.SSLError("SECRET"), network.InvalidURL("SECRET"), ValueError("SECRET")]:
            with self.subTest(cause=type(cause).__name__):
                operation = Mock(side_effect=oss2.exceptions.RequestError(cause))
                with patch.object(media.time, "sleep") as sleep, self.assertRaises(RuntimeError) as error:
                    media._retry(operation, "head", media._Progress(1, 1, 0))
                operation.assert_called_once()
                sleep.assert_not_called()
                self.assertNotIn("SECRET", str(error.exception))

    def test_real_sdk_read_timeout_has_finite_attempts(self):
        calls = []
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                calls.append(self.path)
                release.wait(2)  # client must stop waiting for the response headers
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            bk = oss2.Bucket(oss2.Auth("dummy", "dummy"), f"http://127.0.0.1:{server.server_port}",
                             "local", connect_timeout=(0.1, 0.1))
            progress = media._Progress(1, 1, 1)
            with patch.object(media.time, "sleep") as sleep, redirect_stdout(io.StringIO()), \
                    self.assertRaises(RuntimeError):
                media._retry(lambda: bk.head_object("local"), "head", progress, missing_ok=True)
            self.assertEqual(len(calls), 3)
            self.assertEqual(sleep.call_count, 2)
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join()

    def test_progress_is_monotonic_throttled_and_flushed(self):
        with patch.object(media.time, "monotonic", return_value=0) as now, patch("builtins.print") as output:
            progress = media._Progress(1, 2, 100)
            progress.report("uploading")
            progress.update(30)
            now.return_value = 1
            progress.update(20)  # retried bytes must not move backwards
            progress.update(50)
            now.return_value = 2
            progress.update(1000)
        self.assertEqual([c.args[0] for c in output.call_args_list],
                         ["media [1/2] uploading 0/100 bytes", "media [1/2] uploading 30/100 bytes",
                          "media [1/2] uploading 100/100 bytes"])
        self.assertTrue(all(c.kwargs["flush"] for c in output.call_args_list))

    def test_explicit_socket_timeout(self):
        m = SimpleNamespace(media={"endpoint": "oss.invalid", "bucket": "bucket"})
        with patch.object(media.creds, "media_upload", return_value=("id", "secret")), \
                patch("oss2.Bucket") as factory:
            media.bucket(m)
        self.assertEqual(factory.call_args.kwargs["connect_timeout"], (10, 60))

    def test_upload_failure_blocks_deploy_purge_and_notification(self):
        from staticpages import __main__ as cli
        m = SimpleNamespace(media={"bucket": "bucket"}, origin="origin.invalid")
        args = SimpleNamespace(smoke=False, origin_url=None, force=False)
        with patch.object(cli, "build", return_value={}), \
                patch.object(cli.verify, "live_state", return_value={}), \
                patch.object(cli.verify, "diff", return_value={"changed": ["/a/"], "removed": []}), \
                patch.object(media, "upload_missing", side_effect=RuntimeError("upload failed")), \
                patch("staticpages.edgeone.deploy") as deploy, \
                patch("staticpages.edgeone.purge_prefixes") as purge, \
                patch("staticpages.notify.send") as notify, redirect_stdout(io.StringIO()), \
                self.assertRaises(RuntimeError):
            cli.cmd_deploy(m, args)
        deploy.assert_not_called()
        purge.assert_not_called()
        notify.assert_not_called()
