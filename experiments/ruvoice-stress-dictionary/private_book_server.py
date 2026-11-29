#!/usr/bin/env python3
"""Loopback-only EPUB upload page with background full-book processing jobs."""
from __future__ import annotations

import argparse
import html
import os
import secrets
import sys
import tempfile
import threading
import zipfile
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from local_full_book_workflow import process_book

DEFAULT_PRIVATE_HOME = Path(
    os.environ.get("RUVOICE_PRIVATE_HOME", str(Path.home() / ".ruvoice-book-workflow"))
)
MAX_BYTES = 256 * 1024 * 1024
ALLOWED = {".epub"}


def validate_setup(private_home: Path, required_paths=None) -> Path:
    if required_paths is None:
        from local_full_book_workflow import _require_runtime
        _require_runtime()
    else:
        missing = [str(path) for path in required_paths if not Path(path).is_file()]
        if missing:
            raise FileNotFoundError("Не найдены обязательные файлы RuVoice: " + ", ".join(missing))
    private_home = private_home.expanduser().resolve()
    private_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(private_home, 0o700)
    except OSError:
        pass
    try:
        fd, probe = tempfile.mkstemp(prefix=".ruvoice-write-check-", dir=private_home)
        os.close(fd)
        Path(probe).unlink(missing_ok=True)
    except OSError as exc:
        raise PermissionError(
            f"Нет прав на запись в приватную папку {private_home}: {exc}"
        ) from exc
    return private_home


def parse_multipart(content_type: str, body: bytes):
    envelope = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    msg = BytesParser(policy=policy.default).parsebytes(envelope)
    if not msg.is_multipart():
        raise ValueError("Неверный формат загрузки")
    result = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name:
            result[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
    return result


def page(token, message="", download_href=None, status_href=None):
    feedback = f"<p>{html.escape(message)}</p>" if message else ""
    if download_href:
        feedback += f'<p><a href="{html.escape(download_href, quote=True)}">Скачать ZIP для RuVoice</a></p>'
    if status_href:
        feedback += (
            f'<p>Страница состояния: <a href="{html.escape(status_href, quote=True)}">'
            "Открыть обработку книги</a></p>"
        )
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RuVoice — книга</title><style>body{{font:16px system-ui;max-width:700px;margin:8vh auto;padding:0 20px;line-height:1.55}}main{{border:1px solid #8888;border-radius:16px;padding:26px}}input,button{{font:inherit;margin:14px 0}}input[type=file]{{display:block;width:100%;padding:14px;box-sizing:border-box}}button{{padding:12px 20px}}.notice{{background:#8882;padding:12px;border-radius:10px}}</style>
<main><h1>Дополнение словаря RuVoice</h1><p>Выберите EPUB. Оригинальный RuVoice проверит книгу целиком; обработка выполняется на этом компьютере. Страница состояния покажет этапы обработки и ссылку на ZIP.</p>
<form method="post" action="/upload" enctype="multipart/form-data"><input type="hidden" name="token" value="{html.escape(token)}"><label>Книга EPUB (до 256 МБ)</label><input type="file" name="book" accept=".epub" required><label>Книжные контекстные замены (необязательно, TXT)</label><input type="file" name="replacements" accept=".txt"><button type="submit">Собрать ZIP</button></form>
{feedback}<p class="notice">Обработка большой книги может занять продолжительное время. Не закрывайте это окно и программу до появления ссылки на ZIP.</p></main></html>""".encode("utf-8")


def status_page(token: str, job_id: str, job: dict) -> bytes:
    state = job.get("status", "queued")
    message = html.escape(str(job.get("message", "")))
    error = html.escape(str(job.get("error", "")))
    download = job.get("download_href")
    refresh = '<meta http-equiv="refresh" content="4">' if state in {"queued", "running"} else ""
    result = ""
    if state == "complete" and download:
        result = f'<p><a href="{html.escape(download, quote=True)}">Скачать готовый ZIP для RuVoice</a></p>'
    elif state == "failed":
        result = f'<p><strong>Обработка остановлена:</strong> {error}</p>'
    elif state in {"queued", "running"}:
        result = "<p>Страница обновляется автоматически каждые 4 секунды.</p>"
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{refresh}
<title>RuVoice — обработка книги</title>
<style>body{{font:16px system-ui;max-width:760px;margin:8vh auto;padding:0 20px;line-height:1.6}}main{{border:1px solid #8888;border-radius:16px;padding:26px}}.state{{font-weight:600}}a{{overflow-wrap:anywhere}}</style>
<main><h1>Обработка книги RuVoice</h1><p class="state">Состояние: {html.escape(state)}</p><p>{message}</p>{result}
<p><a href="/">Вернуться к выбору книги</a></p></main></html>""".encode("utf-8")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, home):
        super().__init__(address, Handler)
        self.home = Path(home)
        self.token = secrets.token_urlsafe(32)
        self.downloads: dict[str, Path] = {}
        self.jobs: dict[str, dict] = {}
        self.jobs_lock = threading.RLock()
        self.active_job_id: str | None = None

    def start_job(self, upload: Path, replacement_upload: Path | None, filename: str) -> str | None:
        with self.jobs_lock:
            if self.active_job_id is not None:
                active = self.jobs.get(self.active_job_id, {})
                if active.get("status") in {"queued", "running"}:
                    return None
            job_id = secrets.token_urlsafe(18)
            self.jobs[job_id] = {
                "status": "queued",
                "message": "Книга загружена. Задача поставлена в обработку.",
                "error": "",
                "download_href": None,
            }
            self.active_job_id = job_id
        worker = threading.Thread(
            target=self._process_job,
            args=(job_id, upload, replacement_upload, filename),
            name=f"ruvoice-book-{job_id[:8]}",
            daemon=True,
        )
        try:
            worker.start()
        except Exception:
            with self.jobs_lock:
                self.jobs[job_id]["status"] = "failed"
                self.jobs[job_id]["error"] = "Не удалось запустить фоновую задачу."
                if self.active_job_id == job_id:
                    self.active_job_id = None
            raise
        return job_id

    def update_job(self, job_id: str, *, status=None, message=None, error=None, download_href=None):
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            if status is not None:
                job["status"] = status
            if message is not None:
                job["message"] = str(message)
            if error is not None:
                job["error"] = str(error)
            if download_href is not None:
                job["download_href"] = download_href

    def _process_job(self, job_id: str, upload: Path, replacement_upload: Path | None, filename: str):
        def progress(step: int, total: int, message: str):
            self.update_job(
                job_id,
                status="running",
                message=f"Этап {step} из {total}: {message}",
            )

        try:
            self.update_job(job_id, status="running", message="Подготовка локального движка RuVoice.")
            result = process_book(
                upload,
                private_home=self.home,
                book_name=Path(filename).name,
                replacements=replacement_upload,
                progress=progress,
            )
            upload.unlink(missing_ok=True)
            if replacement_upload is not None:
                replacement_upload.unlink(missing_ok=True)
            key = secrets.token_urlsafe(24)
            archive = Path(result["archive"]).resolve()
            if not archive.is_file():
                raise FileNotFoundError("Полный аудит завершился без ZIP-архива.")
            with self.jobs_lock:
                self.downloads[key] = archive
            note = (
                f"ZIP готов. Проверено словоупотреблений: {result['ledger_coverage_percent']}% покрытия; "
                f"слов для ударения: {result['new_entry_count']}; "
                f"контекстных правил: {result['replacement_rule_count']}."
            )
            if result.get("already_processed"):
                note += " Эта книга уже обрабатывалась ранее; история сохранена."
            self.update_job(
                job_id,
                status="complete",
                message=note,
                download_href=f"/download/{key}",
            )
        except Exception as exc:
            self.update_job(
                job_id,
                status="failed",
                message="Во время полного аудита возникла ошибка.",
                error=str(exc) or exc.__class__.__name__,
            )
        finally:
            cleanup_errors = []
            for temporary in (upload, replacement_upload):
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        cleanup_errors.append(f"{temporary.name}: {cleanup_error}")
            if cleanup_errors:
                self.update_job(
                    job_id,
                    status="failed",
                    message="Не удалось полностью удалить временные файлы загрузки.",
                    error="; ".join(cleanup_errors),
                )
            with self.jobs_lock:
                if self.active_job_id == job_id:
                    self.active_job_id = None


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, fmt, *args):
        return

    def local_host(self):
        return self.headers.get("Host") in {
            f"127.0.0.1:{self.server.server_port}",
            f"localhost:{self.server.server_port}",
        }

    def send_page(self, status, message="", download_href=None, status_href=None):
        data = page(self.server.token, message, download_href, status_href)
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.local_host():
            return self.send_page(403, "Доступ разрешён только с этого компьютера.")
        path = urlparse(self.path).path
        if path == "/":
            return self.send_page(200)
        if path.startswith("/status/"):
            job_id = unquote(path.split("/")[-1])
            with self.server.jobs_lock:
                job = self.server.jobs.get(job_id)
                snapshot = dict(job) if job is not None else None
            if snapshot is None:
                return self.send_page(404, "Задача не найдена. Загрузите книгу ещё раз.")
            data = status_page(self.server.token, job_id, snapshot)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/download/"):
            key = unquote(path.split("/")[-1])
            with self.server.jobs_lock:
                archive = self.server.downloads.get(key)
            if not archive or not archive.is_file():
                return self.send_page(404, "Ссылка не найдена. Обработайте книгу снова.")
            data = archive.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="{archive.name}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_page(404, "Страница не найдена.")

    def do_POST(self):
        if not self.local_host() or urlparse(self.path).path != "/upload":
            return self.send_page(403, "Доступ разрешён только с этого компьютера.")
        origin = self.headers.get("Origin")
        allowed_origins = {
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        }
        if origin and origin not in allowed_origins:
            return self.send_page(403, "Запрос с внешнего сайта отклонён.")
        upload = None
        replacement_upload = None
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > MAX_BYTES:
                raise ValueError("Размер файла должен быть не более 256 МБ.")
            ctype = self.headers.get("Content-Type", "")
            if not ctype.lower().startswith("multipart/form-data;"):
                raise ValueError("Неверный формат формы.")
            fields = parse_multipart(ctype, self.rfile.read(size))
            token = fields.get("token", (None, b""))[1].decode("utf-8", "replace")
            if not secrets.compare_digest(token, self.server.token):
                raise ValueError("Форма устарела. Обновите страницу.")
            filename, data = fields.get("book", (None, b""))
            suffix = Path(filename or "").suffix.lower()
            if not filename or not data or suffix not in ALLOWED:
                raise ValueError("Выберите EPUB.")
            replacement_name, replacement_data = fields.get("replacements", (None, b""))
            if replacement_name and replacement_data and Path(replacement_name).suffix.lower() != ".txt":
                raise ValueError("Файл контекстных замен должен быть TXT.")

            private_home = self.server.home.expanduser().resolve()
            private_home.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(private_home, 0o700)
            except OSError:
                pass
            incoming = private_home / "incoming"
            incoming.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(incoming, 0o700)
            except OSError:
                pass
            fd, name = tempfile.mkstemp(prefix="upload-", suffix=suffix, dir=incoming)
            os.close(fd)
            upload = Path(name)
            upload.write_bytes(data)
            if replacement_name and replacement_data:
                fd, replacement_temp = tempfile.mkstemp(prefix="replacements-", suffix=".txt", dir=incoming)
                os.close(fd)
                replacement_upload = Path(replacement_temp)
                replacement_upload.write_bytes(replacement_data)

            job_id = self.server.start_job(upload, replacement_upload, Path(filename).name)
            if job_id is None:
                raise RuntimeError("Уже обрабатывается другая книга. Дождитесь готового ZIP и повторите загрузку.")
            upload = None
            replacement_upload = None
            status_href = f"/status/{job_id}"
            self.send_page(
                202,
                "Загрузка принята. Полный аудит выполняется в отдельной задаче; соединение можно не удерживать.",
                status_href=status_href,
            )
        except RuntimeError as exc:
            self.send_page(409, str(exc))
        except (ValueError, OSError, KeyError, zipfile.BadZipFile, EOFError) as exc:
            self.send_page(400, str(exc))
        finally:
            if upload is not None:
                upload.unlink(missing_ok=True)
            if replacement_upload is not None:
                replacement_upload.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Локальная страница обработки книг RuVoice")
    parser.add_argument("--private-home", type=Path, default=DEFAULT_PRIVATE_HOME)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("порт должен быть от 1024 до 65535")
    try:
        home = validate_setup(args.private_home)
    except (OSError, FileNotFoundError, PermissionError) as exc:
        print(f"Не удалось запустить инструмент: {exc}", file=sys.stderr)
        return 1
    server = Server(("127.0.0.1", args.port), home)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Откройте {url}. Сервер доступен только на этом компьютере; Ctrl+C — остановить.")
    print(f"Папка книжных отчётов и ZIP: {home}")
    if not args.no_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
