import contextlib
import http.client
import io
import os
import re
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import private_book_server
from private_book_server import Server, page, parse_multipart, validate_setup


def multipart_body(boundary, token, *, filename="A.epub", book=b"synthetic-epub", replacements=None):
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="token"\r\n\r\n'
        f"{token}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="book"; filename="{filename}"\r\n'
        "Content-Type: application/epub+zip\r\n\r\n"
    ).encode() + book
    if replacements is not None:
        body += f"\r\n--{boundary}\r\n".encode() + (
            'Content-Disposition: form-data; name="replacements"; filename="A_rules.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n"
        ).encode() + replacements
    return body + f"\r\n--{boundary}--\r\n".encode()


def get_response(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path)
    response = conn.getresponse()
    payload = response.read()
    status = response.status
    headers = dict(response.getheaders())
    conn.close()
    return status, headers, payload.decode("utf-8", "replace")


def post_upload(port, token, *, filename="A.epub", book=b"synthetic-epub", replacements=None):
    boundary = "ruvoice-background-upload"
    body = multipart_body(boundary, token, filename=filename, book=book, replacements=replacements)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(
        "POST", "/upload", body=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Origin": f"http://127.0.0.1:{port}",
        },
    )
    response = conn.getresponse()
    payload = response.read().decode("utf-8", "replace")
    status = response.status
    conn.close()
    return status, payload


def wait_for_status(port, status_path, expected_text, timeout=5):
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        status, _, last = get_response(port, status_path)
        if status == 200 and expected_text in last:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {expected_text!r}; last status page: {last}")


class PrivateUploadFormTests(unittest.TestCase):
    def test_multipart_parser_reads_token_book_and_optional_replacements(self):
        boundary = "ruvoice-test-boundary"
        body = multipart_body(
            boundary, "secret-token", filename="my-book.epub",
            book=b"fake-epub-bytes", replacements=b"word = w+ord",
        )
        fields = parse_multipart(f"multipart/form-data; boundary={boundary}", body)
        self.assertEqual(fields["token"], (None, b"secret-token"))
        self.assertEqual(fields["book"], ("my-book.epub", b"fake-epub-bytes"))
        self.assertEqual(fields["replacements"], ("A_rules.txt", b"word = w+ord"))

    def test_startup_preflight_checks_required_files_and_private_writability(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            required = root / "pipeline.txt"
            required.write_text("ready", encoding="utf-8")
            private = root / "private"
            result = validate_setup(private, required_paths=[required])
            self.assertEqual(result, private.resolve())
            self.assertTrue(private.is_dir())
            self.assertFalse(list(private.glob(".ruvoice-write-check-*")))
            if os.name == "posix":
                self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileNotFoundError):
                validate_setup(root / "bad-private", required_paths=[root / "missing.txt"])

    def test_startup_error_is_reported_and_returns_nonzero(self):
        stderr = io.StringIO()
        with (
            patch("private_book_server.validate_setup", side_effect=FileNotFoundError("pipeline missing")),
            patch("sys.argv", ["private_book_server.py", "--no-browser"]),
            contextlib.redirect_stderr(stderr),
        ):
            result = private_book_server.main()
        self.assertEqual(result, 1)
        self.assertIn("Не удалось запустить инструмент", stderr.getvalue())

    def test_page_escapes_token_and_shows_download_link(self):
        rendered = page('"><script>alert(1)</script>', "ZIP готов", "/download/key").decode()
        self.assertNotIn('value=""><script>', rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertIn('href="/download/key"', rendered)

    def test_invalid_epub_failure_is_shown_on_background_status_page_and_upload_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "private"
            server = Server(("127.0.0.1", 0), home)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                _, _, html_page = get_response(server.server_port, "/")
                token = re.search(r'name="token" value="([^"]+)"', html_page).group(1)
                with patch(
                    "private_book_server.process_book",
                    side_effect=zipfile.BadZipFile("Invalid EPUB archive"),
                ):
                    response_status, response_page = post_upload(
                        server.server_port, token, filename="broken.epub", book=b"not-a-valid-zip"
                    )
                    self.assertEqual(response_status, 202)
                    status_path = re.search(r'href="(/status/[^"]+)"', response_page).group(1)
                    status_page = wait_for_status(
                        server.server_port, status_path, "Обработка остановлена"
                    )
                self.assertIn("Invalid EPUB archive", status_page)
                self.assertEqual(list((home / "incoming").glob("upload-*")), [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_upload_returns_immediately_then_reports_progress_and_provides_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "private"
            server = Server(("127.0.0.1", 0), home)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            started = threading.Event()
            release = threading.Event()
            seen = {}
            try:
                _, _, html_page = get_response(server.server_port, "/")
                token = re.search(r'name="token" value="([^"]+)"', html_page).group(1)

                def fake_process(upload, *, private_home, book_name, replacements=None, progress=None):
                    seen["upload"] = Path(upload)
                    seen["replacement"] = Path(replacements) if replacements else None
                    seen["book_name"] = book_name
                    self.assertEqual(Path(upload).read_bytes(), b"synthetic-epub")
                    self.assertEqual(Path(replacements).read_bytes(), b"synthetic-rules")
                    if progress:
                        progress(2, 6, "Первый полный проход оригинального RuVoice.")
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release the worker")
                    package_dir = Path(private_home) / "packages"
                    package_dir.mkdir(parents=True, exist_ok=True)
                    archive_path = package_dir / "result.zip"
                    with zipfile.ZipFile(archive_path, "w") as archive:
                        archive.writestr("IMPORT.txt", "test")
                    return {
                        "archive": str(archive_path),
                        "new_entry_count": 2,
                        "cumulative_entry_count": 7,
                        "ledger_coverage_percent": 100.0,
                        "replacement_rule_count": 3,
                        "already_processed": False,
                    }

                with patch("private_book_server.process_book", side_effect=fake_process):
                    response_status, response_page = post_upload(
                        server.server_port, token, replacements=b"synthetic-rules"
                    )
                    self.assertEqual(response_status, 202)
                    self.assertIn("Загрузка принята", response_page)
                    status_path = re.search(r'href="(/status/[^"]+)"', response_page).group(1)
                    self.assertTrue(started.wait(5), "background worker did not begin")
                    active_page = wait_for_status(
                        server.server_port, status_path, "Первый полный проход"
                    )
                    self.assertIn("running", active_page)

                    # A second full-book job must be rejected while the memory-heavy models are active.
                    second_status, second_page = post_upload(server.server_port, token, filename="B.epub")
                    self.assertEqual(second_status, 409)
                    self.assertIn("Уже обрабатывается другая книга", second_page)

                    release.set()
                    result_page = wait_for_status(server.server_port, status_path, "ZIP готов")
                self.assertIn("слов для ударения: 2", result_page)
                self.assertIn("контекстных правил: 3", result_page)
                self.assertEqual(seen["book_name"], "A.epub")
                self.assertFalse(seen["upload"].exists())
                self.assertFalse(seen["replacement"].exists())
                link = re.search(r'href="(/download/[^"]+)"', result_page)
                self.assertIsNotNone(link)
                download_conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                download_conn.request("GET", link.group(1))
                downloaded = download_conn.getresponse()
                payload = downloaded.read()
                self.assertEqual(downloaded.status, 200)
                self.assertEqual(downloaded.getheader("Content-Type"), "application/zip")
                with zipfile.ZipFile(__import__("io").BytesIO(payload)) as archive:
                    self.assertIn("IMPORT.txt", archive.namelist())
                download_conn.close()
                if os.name == "posix":
                    self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                    self.assertEqual((home / "incoming").stat().st_mode & 0o777, 0o700)
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
