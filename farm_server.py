from __future__ import annotations

import csv
import io
import json
import logging
import logging.handlers
import math
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import requests

from farm_core import (
    APP_DIR,
    CONFIG_PATH,
    CONTROL_PATHS,
    DEFAULT_PORT,
    MAINSAIL_PORT,
    AppConfig,
    ConfigError,
    ControlError,
    Printer,
    load_config,
    print_action,
    save_config,
)
from farm_history import PERIODS, RETENTION_SECONDS, HistoryStore, _is_numeric_name, _iso_day, qc_position_text
from farm_jobs import JobError, JobManager
from farm_monitor import FarmMonitor
from farm_net import detect_ui, local_subnet, scan_subnet
from farm_files import (
    FARM_DIR,
    FARM_PREFIX,
    FarmFileError,
    delete_from_farm,
    list_farm,
    remote_name,
    upload_to_farm,
)
from farm_plan import PLAN_SUFFIXES, parse_plan_file, part_key, split_code_name
from farm_schedule import build_schedule, estimate_seconds
from farm_thumbs import ThumbCache, thumbnail_from_file

LOGGER = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"
PORT_RANGE = range(8765, 8776)
IDLE_TIMEOUT = 600.0
IDLE_CHECK_SECONDS = 5.0
LOG_MAX_BYTES = 1_048_576
LOG_BACKUPS = 3
MAX_BODY_BYTES = 1_048_576
GCODE_SUFFIX = ".gcode"
JSON_CONTENT_TYPE = "application/json; charset=utf-8"
NO_CACHE = "no-cache, no-store, must-revalidate"
IMAGE_CACHE = "no-cache"
BROWSE_TIMEOUT = 300.0
NAME_MAX_LEN = 60
HISTORY_LIMIT = 500
HISTORY_MAX_LIMIT = 5000
HISTORY_SEGMENT_LIMIT = 2000
DAY_SECONDS = 86400.0
APP_VERSION = "2.11.1"
CONFIG_LOCK = threading.RLock()
FILES_LOCK = threading.RLock()
BROWSE_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
DIALOG_SCRIPT = """
import json
import sys
import tkinter as tk
from tkinter import filedialog

root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
options = {
    "title": "Выберите gcode-файлы",
    "filetypes": [("G-code", "*.gcode")],
}
if len(sys.argv) > 2 and sys.argv[2] == "plan":
    options = {
        "title": "Выберите файл плана",
        "filetypes": [("План", "*.xlsx *.json"), ("Excel", "*.xlsx"), ("JSON", "*.json")],
    }
if len(sys.argv) > 1 and sys.argv[1]:
    options["initialdir"] = sys.argv[1]
paths = filedialog.askopenfilenames(parent=root, **options)
root.destroy()
sys.stdout.write(json.dumps(list(paths)))
"""
CACHE_HEADERS = {
    "Cache-Control": NO_CACHE,
    "X-Content-Type-Options": "nosniff",
}
MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}
STATIC_ROUTES = {"/", "/styles.css", "/app.js"}


def list_drives() -> list[str]:
    lister = getattr(os, "listdrives", None)
    if lister is not None:
        try:
            return list(lister())
        except OSError:
            return []
    if os.name == "nt":
        try:
            import ctypes

            mask = ctypes.windll.kernel32.GetLogicalDrives()
        except Exception:
            return []
        return [f"{chr(65 + index)}:\\" for index in range(26) if mask & (1 << index)]
    return ["/"]


class BrowseError(Exception):
    pass


def _existing_paths(items, suffixes) -> list[str]:
    result = []
    if not isinstance(items, (list, tuple)):
        return result
    for item in items:
        try:
            path = Path(str(item))
        except (TypeError, ValueError):
            continue
        if path.suffix.lower() not in suffixes:
            continue
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        result.append(str(path.resolve()))
    return result


def existing_gcode_paths(items) -> list[str]:
    return _existing_paths(items, (GCODE_SUFFIX,))


def existing_plan_paths(items) -> list[str]:
    return _existing_paths(items, PLAN_SUFFIXES)


def _plan_span(parsed) -> tuple[str, str]:
    days = [day for day in parsed.get("days") or [] if isinstance(day, str) and day]
    if not days:
        days = [parsed.get("week_start") or ""]
    days = [day for day in days if day]
    if not days:
        return "", ""
    try:
        first = date.fromisoformat(min(days))
        last = date.fromisoformat(max(days))
    except ValueError:
        return days[0], days[-1]
    return (
        (first - timedelta(days=first.weekday())).isoformat(),
        (last + timedelta(days=6 - last.weekday())).isoformat(),
    )


def _native_browse_files(initial_dir: str = "", kind: str = "gcode") -> list[str]:
    try:
        completed = subprocess.run(
            [sys.executable, "-c", DIALOG_SCRIPT, str(initial_dir or ""), str(kind)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=BROWSE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BrowseError("Не удалось открыть диалог выбора файлов") from exc
    if completed.returncode != 0:
        raise BrowseError("Диалог выбора файлов завершился ошибкой")
    try:
        raw_paths = json.loads(completed.stdout or "[]")
    except ValueError as exc:
        raise BrowseError("Диалог выбора файлов вернул некорректный ответ") from exc
    if not isinstance(raw_paths, list):
        raise BrowseError("Диалог выбора файлов вернул некорректный ответ")
    return [str(item) for item in raw_paths]


def _native_browse_plan_files(initial_dir: str = "") -> list[str]:
    return _native_browse_files(initial_dir, "plan")


class Journal:
    def __init__(self, maxlen: int = 200) -> None:
        self._items: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._seq = 0

    def add(self, message: str, level: str = "info") -> None:
        with self._lock:
            self._seq += 1
            self._items.append(
                {
                    "id": self._seq,
                    "time": time.time(),
                    "level": level,
                    "message": str(message),
                }
            )

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._items]

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


class FarmApp:
    def __init__(
        self,
        config_path: Path = CONFIG_PATH,
        *,
        monitor: FarmMonitor | None = None,
        job: JobManager | None = None,
        start_monitor: bool = False,
        idle_timeout: float = IDLE_TIMEOUT,
        browse_files=None,
        browse_plan_files=None,
        scan_func=None,
        ui_detect_func=None,
        history=None,
    ) -> None:
        self.config_path = Path(config_path)
        self.idle_timeout = float(idle_timeout)
        self.started_at = time.time()
        self.browse_files = browse_files if browse_files is not None else _native_browse_files
        self.browse_plan_files = (
            browse_plan_files if browse_plan_files is not None else _native_browse_plan_files
        )
        self.scan_func = scan_func if scan_func is not None else scan_subnet
        self.ui_detect_func = ui_detect_func if ui_detect_func is not None else detect_ui
        self.journal = Journal()
        self.thumb_cache = ThumbCache()
        self.history = history if history is not None else HistoryStore()
        self.config_error = ""
        self._stopped = False
        self._shutdown_lock = threading.Lock()
        self.server = None
        self.config = self._load_config()
        if monitor is not None:
            self.monitor = monitor
        else:
            self.monitor = FarmMonitor(
                self.config,
                thumb_cache=self.thumb_cache,
                ui_detect=self.ui_detect_func,
                history=self.history,
            )
        self.job = job if job is not None else JobManager(on_event=self.record_event)
        self.last_heartbeat = time.time()
        if start_monitor:
            self.monitor.start()

    def _load_config(self) -> AppConfig:
        try:
            return load_config(self.config_path)
        except (ConfigError, OSError) as exc:
            self.config_error = str(exc)
            LOGGER.error("Конфигурация не загружена: %s", exc)
            self.journal.add(f"Конфигурация не загружена: {exc}", "error")
            self._quarantine_config()
            return AppConfig()

    def _quarantine_config(self) -> None:
        broken = Path(str(self.config_path) + ".broken")
        try:
            if self.config_path.exists():
                self.config_path.replace(broken)
                self.journal.add(f"Повреждённый конфиг сохранён как {broken.name}", "warning")
        except OSError as exc:
            LOGGER.warning("Не удалось переименовать конфиг: %s", exc)

    def record_event(self, event: object) -> None:
        text = getattr(event, "text", None) or getattr(event, "message", None)
        if text:
            self.journal.add(str(text))

    def attach_server(self, server) -> None:
        self.server = server

    def state_snapshot(self) -> dict:
        snapshot = self.monitor.snapshot()
        try:
            self._enrich_live_parts(snapshot)
        except Exception:
            LOGGER.exception("Не удалось обогатить детали каталогом")
        snapshot["job"] = self.job.snapshot()
        snapshot["config"] = {
            "path": str(self.config_path),
            "printers": len(self.config.printers),
            "refresh_seconds": self.config.refresh_seconds,
            "last_dir": self.config.last_dir,
            "error": self.config_error,
        }
        snapshot["version"] = APP_VERSION
        snapshot["started_at"] = self.started_at
        return snapshot

    def _enrich_live_parts(self, snapshot) -> None:
        printers = snapshot.get("printers") if isinstance(snapshot, dict) else None
        if not isinstance(printers, list):
            return
        history = self.history
        resolve = getattr(history, "resolve_part", None)
        try:
            catalog = history.catalog_map() if hasattr(history, "catalog_map") else {}
        except Exception:
            catalog = {}
        need_map = False
        need_keys = False
        for view in printers:
            if not isinstance(view, dict):
                continue
            for part in view.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                try:
                    if _is_numeric_name(part.get("name") or ""):
                        need_map = True
                    else:
                        need_keys = True
                except Exception:
                    continue
                if need_map and need_keys:
                    break
            if need_map and need_keys:
                break
        batch_map: dict = {}
        if need_map:
            try:
                batch_map = history.number_map() if hasattr(history, "number_map") else {}
            except Exception:
                batch_map = {}
        batch_keys = None
        if need_keys:
            try:
                batch_keys = history.catalog_keys() if hasattr(history, "catalog_keys") else None
            except Exception:
                batch_keys = None
        for view in printers:
            if not isinstance(view, dict):
                continue
            filename = str(view.get("file") or "")
            parts = view.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                raw = str(part.get("name") or "")
                try:
                    count = int(part.get("count") or 0)
                except (TypeError, ValueError):
                    count = 0
                key = ""
                if callable(resolve):
                    try:
                        key = str(resolve(raw, filename, batch_map, batch_keys) or "")
                    except Exception:
                        key = ""
                if not key:
                    try:
                        key = part_key(raw)
                    except Exception:
                        key = raw
                display = raw
                code = str(part.get("code") or "")
                item = catalog.get(key) if isinstance(catalog, dict) else None
                if isinstance(item, dict):
                    if str(item.get("name") or "").strip():
                        display = str(item.get("name") or "").strip()
                        if display.lower().endswith("(3d)"):
                            display = display[: -len("(3D)")].strip()
                    if str(item.get("code") or "").strip():
                        code = str(item.get("code") or "").strip()
                if display == raw and not code and key:
                    try:
                        fallback_code, fallback_name = split_code_name(raw)
                    except Exception:
                        fallback_code, fallback_name = "", raw
                    if fallback_name.lower().endswith(".stl"):
                        fallback_name = fallback_name[:-4]
                    if fallback_name.lower().endswith("(3d)"):
                        fallback_name = fallback_name[: -len("(3D)")].strip()
                    display = fallback_name or raw
                    code = code or fallback_code
                part["name"] = display or raw
                part["code"] = code
                part["count"] = count

    def should_shutdown(self, now: float) -> bool:
        return not self.job.running and now - self.last_heartbeat > self.idle_timeout

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._stopped:
                return
            self._stopped = True
        self.journal.add("Панель останавливается")
        try:
            self.monitor.stop()
        except Exception:
            LOGGER.exception("Не удалось остановить монитор")
        try:
            self.job.cancel()
        except Exception:
            LOGGER.exception("Не удалось отменить задачу")
        server = self.server
        if server is not None:
            server.shutdown()
        try:
            self.history.close()
        except Exception:
            LOGGER.exception("Не удалось закрыть историю")


class FarmHandler(BaseHTTPRequestHandler):
    app = None
    server_version = "PrinterFarm/1.0"
    _body = b""
    _body_error = None

    def do_GET(self) -> None:
        if not self._guard_host():
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        if path == "/api/state":
            self._send_json(self.app.state_snapshot())
            return
        if path == "/api/journal":
            self._api_journal(query)
            return
        if path == "/api/printers":
            self._api_printer_list()
            return
        if path == "/api/fs":
            self._api_fs(query)
            return
        if path == "/api/files/thumb":
            self._api_file_thumb(query)
            return
        if path.startswith("/api/thumb/"):
            self._api_thumb(path[len("/api/thumb/"):])
            return
        if path == "/api/plan":
            self._send_json(self.app.history.plan(live_parts=self._live_parts()))
            return
        if path == "/api/plan/calendar":
            self._api_plan_calendar(query)
            return
        if path == "/api/qc":
            self._api_qc(query)
            return
        if path == "/api/schedule":
            self._api_schedule(query)
            return
        if path == "/api/qc.csv":
            self._api_qc_csv(query)
            return
        if path == "/api/catalog":
            self._api_catalog_get(query)
            return
        if path.startswith("/api/history/"):
            self._api_history(path[len("/api/history/"):], query)
            return
        if path in STATIC_ROUTES:
            target = self._resolve_static(path)
            if target is None:
                self._send_error(404, "Файл не найден")
                return
            self._send_file(target)
            return
        self._send_error(404, "Неизвестный адрес")

    def do_POST(self) -> None:
        if not self._guard_host():
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if not self._guard_origin():
            return
        self._buffer_body()
        if path == "/api/heartbeat":
            self.app.last_heartbeat = time.time()
            self._send_json({"ok": True})
            return
        if path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=self.app.shutdown, name="farm-shutdown", daemon=True).start()
            return
        if path == "/api/send":
            self._api_send()
            return
        if path == "/api/fs/browse":
            self._api_fs_browse()
            return
        if path == "/api/job/cancel":
            self.app.job.cancel()
            self._send_json({"ok": True})
            return
        if path == "/api/printers/rename":
            self._api_printer_rename()
            return
        if path == "/api/printers/import":
            self._api_printer_import()
            return
        if path == "/api/scan":
            self._api_scan()
            return
        if path == "/api/printers":
            self._api_printer_create()
            return
        if path == "/api/plan/import":
            self._api_plan_import()
            return
        if path == "/api/plan":
            self._api_plan()
            return
        if path == "/api/catalog":
            self._api_catalog()
            return
        if path == "/api/schedule/apply":
            self._api_schedule_apply()
            return
        if path == "/api/files/sync":
            self._api_files_sync()
            return
        if path == "/api/files/upload":
            self._api_files_upload()
            return
        if path == "/api/files/delete":
            self._api_files_delete()
            return
        if path.startswith("/api/print/"):
            self._api_print(path[len("/api/print/"):])
            return
        self._send_error(404, "Неизвестный адрес")

    def do_PUT(self) -> None:
        if not self._guard_host():
            return
        path = unquote(urlparse(self.path).path)
        if not self._guard_origin():
            return
        self._buffer_body()
        if path.startswith("/api/printers/"):
            self._api_printer_update(path[len("/api/printers/"):])
            return
        self._send_error(404, "Неизвестный адрес")

    def do_DELETE(self) -> None:
        if not self._guard_host():
            return
        path = unquote(urlparse(self.path).path)
        if not self._guard_origin():
            return
        self._buffer_body()
        if path.startswith("/api/printers/"):
            self._api_printer_delete(path[len("/api/printers/"):])
            return
        self._send_error(404, "Неизвестный адрес")

    def _guard_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if host in allowed:
            return True
        self._send_error(403, "Недопустимый заголовок Host")
        return False

    def _guard_origin(self) -> bool:
        if self._origin_allowed():
            return True
        self._send_error(403, "Запрос с чужого источника отклонён")
        return False

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        port = self.server.server_address[1]
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        return origin in allowed

    def _api_journal(self, query) -> None:
        since = self._query_int(query, "since")
        entries = [entry for entry in self.app.journal.snapshot() if entry["id"] > since]
        last = entries[-1]["id"] if entries else since
        self._send_json({"entries": entries, "next": last})

    def _api_history(self, raw_key: str, query) -> None:
        key = raw_key.strip("/")
        printer = next((item for item in self.app.config.printers if item.key == key), None)
        if printer is None:
            self._send_error(404, "Принтер не найден")
            return
        now = time.time()
        since = self._query_float(query, "since", now - DAY_SECONDS)
        until = self._query_float(query, "until", 0.0)
        if not math.isfinite(since) or since < 0 or not math.isfinite(until) or until < 0:
            self._send_error(400, "since и until должны быть числами не меньше нуля")
            return
        since = max(since, now - RETENTION_SECONDS)
        until_value = until if until > 0 else None
        limit = self._query_int(query, "limit")
        if limit <= 0:
            limit = HISTORY_LIMIT
        history = self.app.history
        segments = history.segments(key, since, until_value)
        if len(segments) > HISTORY_SEGMENT_LIMIT:
            segments = segments[-HISTORY_SEGMENT_LIMIT:]
        state = ""
        for item in self.app.monitor.snapshot().get("printers", []):
            if str(item.get("key") or "") == key:
                state = str(item.get("state") or "")
                break
        self._send_json(
            {
                "printer": {"key": key, "name": printer.name, "state": state},
                "events": history.events(key, since, until_value, min(limit, HISTORY_MAX_LIMIT)),
                "segments": segments,
                "last_completion": history.last_completion(key),
            }
        )

    def _api_plan(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        period = payload.get("period")
        if not isinstance(period, str) or period not in PERIODS:
            self._send_error(400, "Период должен быть day, week или month")
            return
        parts_target = None
        if payload.get("parts_target") is not None:
            parts_target = self._target_int(payload.get("parts_target"))
            if parts_target is None:
                self._send_error(400, "Число деталей должно быть целым и не меньше нуля")
                return
        hours_target = None
        if payload.get("hours_target") is not None:
            hours_target = self._target_float(payload.get("hours_target"))
            if hours_target is None:
                self._send_error(400, "Целевые часы должны быть числом не меньше нуля")
                return
        self.app.history.set_goal(period, parts_target, hours_target)
        self._send_json(self.app.history.plan(live_parts=self._live_parts()))

    def _api_catalog(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_key = payload.get("part_key")
        part_key = str(raw_key or "").strip() if isinstance(raw_key, str) else ""
        if not part_key:
            self._send_error(400, "Не указан part_key")
            return
        number = payload.get("number")
        file_path = payload.get("file_path")
        if file_path is not None and not isinstance(file_path, str):
            self._send_error(400, "Путь к файлу должен быть строкой")
            return
        nozzle = payload.get("nozzle")
        if nozzle is not None:
            try:
                nozzle_value = float(nozzle)
            except (TypeError, ValueError):
                self._send_error(400, "Сопло должно быть числом от 0.1 до 1.2")
                return
            if not 0.1 <= nozzle_value <= 1.2:
                self._send_error(400, "Сопло должно быть числом от 0.1 до 1.2")
                return
            nozzle = round(nozzle_value, 1)
        try:
            item = self.app.history.set_catalog(part_key, number=number, file_path=file_path, nozzle=nozzle)
        except ValueError as exc:
            self._send_error(400, str(exc) or "Некорректные данные каталога")
            return
        self._send_json({"ok": True, "item": item})

    def _api_catalog_get(self, query) -> None:
        items = self.app.history.catalog()
        if self._query_text(query, "sync") != "1":
            self._send_json({"items": items})
            return
        self._send_json(
            {
                "items": items,
                "statuses": self._catalog_statuses(),
                "checked_at": self.app.history.files_checked(),
            }
        )

    def _file_views(self) -> dict:
        try:
            views = self.app.monitor.snapshot().get("printers") or []
        except Exception:
            return {}
        result = {}
        for view in views:
            if isinstance(view, dict) and view.get("key"):
                result[str(view.get("key"))] = view
        return result

    @staticmethod
    def _part_number(name: str) -> str:
        base = str(name or "").replace("\\", "/").split("/")[-1]
        match = re.match(r"N(\d+)", base, re.IGNORECASE)
        return match.group(1) if match else base

    def _is_printing_remote(self, current: str, remote: str) -> bool:
        if not current or not remote:
            return False
        return self._part_number(current) == self._part_number(remote)

    def _catalog_statuses(self) -> dict:
        catalog = self.app.history.catalog_map()
        stored = self.app.history.registry()
        views = self._file_views()
        result = {}
        for printer in self.app.config.printers:
            key = printer.key
            current = str((views.get(key) or {}).get("file") or "")
            files = stored.get(key, {})
            by_base = {}
            for entry in files.values():
                if not isinstance(entry, dict):
                    continue
                base = str(entry.get("name") or "")
                if base and base not in by_base:
                    by_base[base] = entry
            per = {}
            for part_key, item in catalog.items():
                number = item.get("number") if isinstance(item, dict) else None
                if number is None:
                    continue
                try:
                    remote = remote_name(int(number))
                except (TypeError, ValueError):
                    continue
                if self._is_printing_remote(current, remote):
                    per[part_key] = "printing"
                    continue
                entry = by_base.get(remote)
                if entry is None:
                    want = self._part_number(remote)
                    for name, candidate in by_base.items():
                        if self._part_number(name) == want:
                            entry = candidate
                            break
                if entry is None:
                    per[part_key] = "missing"
                    continue
                ref_size = item.get("file_size")
                try:
                    ref_size = int(ref_size) if ref_size is not None else None
                except (TypeError, ValueError):
                    ref_size = None
                try:
                    actual = int((entry or {}).get("size") or 0)
                except (TypeError, ValueError):
                    actual = 0
                if remote in by_base and ref_size is not None and actual != ref_size:
                    per[part_key] = "stale"
                    continue
                per[part_key] = "ok"
            result[key] = per
        return result

    def _api_files_sync(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw = payload.get("printers")
        if raw is None:
            keys = [printer.key for printer in self.app.config.printers]
        elif isinstance(raw, list):
            keys = []
            for item in raw:
                if not isinstance(item, str) or not item.strip():
                    self._send_error(400, "Ожидался список printers")
                    return
                if item.strip() not in keys:
                    keys.append(item.strip())
        else:
            self._send_error(400, "Ожидался список printers")
            return
        known = {printer.key: printer for printer in self.app.config.printers}
        result = {}
        for key in keys:
            printer = known.get(key)
            if printer is None:
                result[key] = {"ok": False, "error": f"Принтер не найден: {key}", "files": []}
                continue
            mode = self.app.history.printer_mode(key)
            try:
                files = list_farm(printer, mode)
            except FarmFileError as exc:
                result[key] = {"ok": False, "error": str(exc), "files": []}
                continue
            except Exception as exc:
                result[key] = {
                    "ok": False,
                    "error": str(exc) or "Не удалось получить список файлов",
                    "files": [],
                }
                continue
            if mode == "folder" and not files:
                try:
                    prefixed = list_farm(printer, "prefix")
                except (FarmFileError, Exception):
                    prefixed = None
                if prefixed:
                    mode = "prefix"
                    files = prefixed
            now = time.time()
            entries = [
                {
                    "name": str(item.get("name") or ""),
                    "path": str(item.get("path") or ""),
                    "size": item.get("size") or 0,
                    "modified": item.get("modified") or 0.0,
                    "seen_at": now,
                }
                for item in files
                if isinstance(item, dict) and item.get("name")
            ]
            with FILES_LOCK:
                self.app.history.set_registry(key, entries)
                self.app.history.printer_files(key, mode, now)
            result[key] = {"ok": True, "files": files if isinstance(files, list) else []}
        self._send_json({"printers": result})

    def _file_action_targets(self, payload: dict):
        raw_parts = payload.get("parts")
        raw_printers = payload.get("printers")
        if not isinstance(raw_parts, list) or not raw_parts:
            self._send_error(400, "Ожидался непустой список parts")
            return None
        if not isinstance(raw_printers, list) or not raw_printers:
            self._send_error(400, "Ожидался непустой список printers")
            return None
        parts = []
        for item in raw_parts:
            if not isinstance(item, str) or not item.strip():
                self._send_error(400, "Ожидался непустой список parts")
                return None
            if item.strip() not in parts:
                parts.append(item.strip())
        keys = []
        for item in raw_printers:
            if not isinstance(item, str) or not item.strip():
                self._send_error(400, "Ожидался непустой список printers")
                return None
            if item.strip() not in keys:
                keys.append(item.strip())
        return parts, keys

    def _run_file_action(self, kind: str, parts: list, keys: list) -> list:
        catalog = self.app.history.catalog_map()
        views = self._file_views()
        known = {printer.key: printer for printer in self.app.config.printers}
        rows = []
        for key in keys:
            printer = known.get(key)
            for part in parts:
                if printer is None:
                    rows.append(
                        {"printer": key, "part": part, "ok": False, "error": f"Принтер не найден: {key}"}
                    )
                    continue
                item = catalog.get(part)
                number = item.get("number") if isinstance(item, dict) else None
                if number is None:
                    rows.append(
                        {"printer": key, "part": part, "ok": False, "error": f"Нет эталона для детали {part}"}
                    )
                    continue
                try:
                    remote = remote_name(int(number))
                except (TypeError, ValueError):
                    rows.append(
                        {"printer": key, "part": part, "ok": False, "error": f"Нет эталона для детали {part}"}
                    )
                    continue
                current = str((views.get(key) or {}).get("file") or "")
                if self._is_printing_remote(current, remote):
                    rows.append(
                        {"printer": key, "part": part, "ok": False, "error": f"Файл {remote} сейчас печатается"}
                    )
                    continue
                if kind == "upload":
                    rows.append(self._upload_one(printer, key, part, item, remote))
                else:
                    rows.append(self._delete_one(printer, key, part, remote))
        return rows

    def _upload_one(self, printer, key: str, part: str, item: dict, remote: str) -> dict:
        local = item.get("file_path") if isinstance(item, dict) else None
        if not local:
            return {"printer": key, "part": part, "ok": False, "error": f"Нет локального файла для детали {part}"}
        target = Path(str(local))
        try:
            exists = target.is_file()
        except OSError:
            exists = False
        if not exists:
            return {"printer": key, "part": part, "ok": False, "error": f"Файл не найден: {local}"}
        mode = self.app.history.printer_mode(key)
        nozzle = 0.4
        if isinstance(item, dict) and item.get("nozzle") is not None:
            try:
                nozzle = float(item.get("nozzle"))
            except (TypeError, ValueError):
                nozzle = 0.4
        try:
            used = upload_to_farm(printer, target, remote, mode, nozzle)
        except FarmFileError as exc:
            return {"printer": key, "part": part, "ok": False, "error": str(exc)}
        except Exception as exc:
            return {
                "printer": key,
                "part": part,
                "ok": False,
                "error": str(exc) or f"Не удалось загрузить файл {remote}",
            }
        try:
            stat = target.stat()
            size, modified = stat.st_size, stat.st_mtime
        except OSError:
            size, modified = 0, 0.0
        now = time.time()
        with FILES_LOCK:
            self.app.history.printer_files(key, used, now)
            if used == "prefix":
                stored_path = f"{FARM_PREFIX}{remote}"
            else:
                try:
                    from farm_files import format_nozzle as _format_nozzle
                    stored_path = f"{FARM_DIR}/{_format_nozzle(nozzle)}/{remote}"
                except Exception:
                    stored_path = f"{FARM_DIR}/{remote}"
            self.app.history.file_registry(key, remote, size, modified, now, stored_path)
        return {"printer": key, "part": part, "ok": True}

    def _delete_one(self, printer, key: str, part: str, remote: str) -> dict:
        mode = self.app.history.printer_mode(key)
        stored_path = ""
        try:
            entry = (self.app.history.registry().get(key, {}) or {}).get(remote)
            if isinstance(entry, dict):
                stored_path = str(entry.get("path") or "")
        except Exception:
            stored_path = ""
        candidates: list[str] = []
        if stored_path:
            candidates.append(stored_path)
        for guess in (
            f"{FARM_DIR}/0.4/{remote}",
            f"{FARM_DIR}/0.8/{remote}",
            f"{FARM_DIR}/{remote}",
            f"{FARM_PREFIX}{remote}",
        ):
            if guess not in candidates:
                candidates.append(guess)
        used = None
        last_error = ""
        for candidate in candidates:
            candidate_mode = "prefix" if candidate.startswith(FARM_PREFIX) else "folder"
            try:
                deleted = delete_from_farm(printer, [candidate], candidate_mode)
            except FarmFileError as exc:
                last_error = str(exc)
                continue
            except Exception as exc:
                last_error = str(exc) or f"Не удалось удалить файл {remote}"
                continue
            if deleted:
                used = candidate_mode
                break
        now = time.time()
        with FILES_LOCK:
            snapshot_mode = used or mode
        current = self.app.history.registry().get(key, {}) or {}
        remaining = [entry for name, entry in current.items() if name != remote]
        self.app.history.set_registry(key, remaining)
        self.app.history.printer_files(key, snapshot_mode, now)
        if used is None:
            if last_error:
                return {"printer": key, "part": part, "ok": False, "error": last_error}
            return {
                "printer": key,
                "part": part,
                "ok": False,
                "error": f"Файл не найден на принтере: {remote}",
            }
        return {"printer": key, "part": part, "ok": True}

    def _api_files_upload(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        targets = self._file_action_targets(payload)
        if targets is None:
            return
        parts, keys = targets
        self._send_json({"results": self._run_file_action("upload", parts, keys)})

    def _api_files_delete(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        targets = self._file_action_targets(payload)
        if targets is None:
            return
        parts, keys = targets
        self._send_json({"results": self._run_file_action("delete", parts, keys)})

    def _live_parts(self) -> list[dict]:
        parts: dict[str, dict] = {}
        history = self.app.history
        resolve = getattr(history, "resolve_part", None)
        try:
            catalog = history.catalog_map() if hasattr(history, "catalog_map") else {}
        except Exception:
            catalog = {}
        live_map: dict = {}
        live_keys = None
        need_live_map = False
        need_live_keys = False
        try:
            snapshot_views = self.app.monitor.snapshot().get("printers") or []
        except Exception:
            snapshot_views = []
        for view in snapshot_views:
            if not isinstance(view, dict):
                continue
            for item in view.get("parts") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    if _is_numeric_name(item.get("name") or ""):
                        need_live_map = True
                    else:
                        need_live_keys = True
                except Exception:
                    continue
                if need_live_map and need_live_keys:
                    break
            if need_live_map and need_live_keys:
                break
        if need_live_map:
            try:
                live_map = history.number_map() if hasattr(history, "number_map") else {}
            except Exception:
                live_map = {}
        if need_live_keys:
            try:
                live_keys = history.catalog_keys() if hasattr(history, "catalog_keys") else None
            except Exception:
                live_keys = None
        for view in snapshot_views:
            if str(view.get("state") or "") not in ("printing", "paused"):
                continue
            filename = str(view.get("file") or "")
            for item in view.get("parts") or []:
                if not isinstance(item, dict):
                    continue
                raw = str(item.get("name") or "")
                key = ""
                if callable(resolve):
                    try:
                        key = str(resolve(raw, filename, live_map, live_keys) or "")
                    except Exception:
                        key = ""
                if not key:
                    try:
                        key = part_key(raw)
                    except Exception:
                        key = ""
                if not key:
                    continue
                try:
                    count = int(item.get("count") or 0)
                except (TypeError, ValueError):
                    continue
                if count <= 0:
                    continue
                entry = parts.setdefault(key, {"key": key, "code": "", "name": "", "count": 0})
                if not entry["name"]:
                    catalog_item = catalog.get(key) if isinstance(catalog, dict) else None
                    if isinstance(catalog_item, dict) and (
                        str(catalog_item.get("name") or "").strip()
                        or str(catalog_item.get("code") or "").strip()
                    ):
                        name = str(catalog_item.get("name") or "").strip()
                        if name.lower().endswith("(3d)"):
                            name = name[: -len("(3D)")].strip()
                        entry["code"] = str(catalog_item.get("code") or "")
                        entry["name"] = name or key
                    else:
                        code, name = split_code_name(item.get("name") or raw)
                        entry["code"] = code
                        entry["name"] = name[:-4] if name.lower().endswith(".stl") else name
                        if entry["name"].lower().endswith("(3d)"):
                            entry["name"] = entry["name"][: -len("(3D)")].strip()
                entry["count"] += count
        return [parts[key] for key in sorted(parts)]

    def _api_plan_calendar(self, query) -> None:
        month = self._query_text(query, "month").strip()
        try:
            payload = self.app.history.calendar(month or None, live_parts=self._live_parts())
        except ValueError as exc:
            self._send_error(400, str(exc) or "Некорректный месяц")
            return
        self._send_json(payload)

    def _api_qc(self, query) -> None:
        day = self._qc_day(query)
        if day is None:
            return
        self._send_json(self.app.history.qc(day))

    def _api_qc_csv(self, query) -> None:
        day = self._qc_day(query)
        if day is None:
            return
        report = self.app.history.qc(day)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Позиция", "Количество"])
        for item in report.get("items") or []:
            writer.writerow([qc_position_text(item), item.get("count") or 0])
        self._send_csv(buf.getvalue())

    def _qc_day(self, query) -> str | None:
        raw = self._query_text(query, "date")
        day = _iso_day(raw) if raw else date.today().isoformat()
        if not day:
            self._send_error(400, "Неверная дата")
            return None
        return day

    def _api_schedule(self, query) -> None:
        raw = self._query_text(query, "date")
        day = _iso_day(raw) if raw else date.today().isoformat()
        if not day:
            self._send_error(400, "Неверная дата")
            return
        now = time.time()
        plan = self.app.history.plan(now, live_parts=self._live_parts())
        catalog = self.app.history.catalog_map()
        durations = self.app.history.part_durations()
        from farm_history import _day_of as _schedule_day_of
        is_today = day == _schedule_day_of(now)
        included: set[str] = set()
        day_items = []
        week_items = []
        # NOTE: totals.positions counts only positions passed to the engine
        # (parts with a reference file). Parts without a reference are not
        # passed to the engine; they are appended to `unscheduled` afterwards
        # with reason "нет эталона" and counted in totals.unscheduled/copies.
        missing_ref: list[dict] = []
        day_scope = (plan.get("day", {}) or {}).get("items") or []
        week_scope = (plan.get("week", {}) or {}).get("items") or []
        scopes = [(day_items, day_scope), (week_items, week_scope)]
        for target, scope in scopes:
            for entry in scope:
                if not isinstance(entry, dict):
                    continue
                key = str(entry.get("key") or "")
                if not key or key in included:
                    continue
                try:
                    busy = int(entry.get("in_progress") or 0) if is_today else 0
                    remaining = max(
                        0,
                        int(entry.get("target") or 0)
                        - int(entry.get("actual") or 0)
                        - busy,
                    )
                except (TypeError, ValueError):
                    continue
                if remaining <= 0:
                    continue
                item = catalog.get(key)
                ref = item.get("file_path") if isinstance(item, dict) else None
                try:
                    has_ref = bool(ref) and os.path.isfile(ref)
                except (OSError, TypeError, ValueError):
                    has_ref = False
                if not has_ref:
                    name = str(entry.get("name") or entry.get("code") or key)
                    number = entry.get("number")
                    try:
                        number = int(number) if number is not None else None
                    except (TypeError, ValueError):
                        number = None
                    missing_ref.append({"part_key": key, "number": number, "name": name,
                                        "remaining": remaining})
                    included.add(key)
                    continue
                name = str(entry.get("name") or entry.get("code") or key)
                number = entry.get("number")
                try:
                    number = int(number) if number is not None else None
                except (TypeError, ValueError):
                    number = None
                target.append({"part_key": key, "number": number, "name": name, "remaining": remaining})
                included.add(key)
        def _sort_key(entry):
            value, _ = estimate_seconds(durations.get(entry["part_key"]) or [])
            number = entry.get("number")
            return (
                -int(entry.get("remaining") or 0),
                -float(value),
                int(number) if number is not None else 0,
                str(entry.get("name") or ""),
            )
        day_items.sort(key=_sort_key)
        week_items.sort(key=_sort_key)
        items = day_items + week_items
        views = self.app.monitor.snapshot().get("printers") or []
        printers = []
        current: dict[str, str] = {}
        for view in views:
            if not isinstance(view, dict) or not view.get("key"):
                continue
            pkey = str(view.get("key"))
            try:
                finish = view.get("finish_at")
                finish_value = None if finish is None else float(finish)
            except (TypeError, ValueError):
                finish_value = None
            printers.append(
                {
                    "key": pkey,
                    "name": str(view.get("name") or ""),
                    "state": str(view.get("state") or ""),
                    "finish_at": finish_value,
                }
            )
            current[pkey] = str(view.get("file") or "")
        stored = self.app.history.registry()
        ready: dict[str, set[str]] = {}
        for printer in printers:
            pkey = printer["key"]
            files = stored.get(pkey, {})
            bag: set[str] = set()
            for part_key, item in catalog.items():
                number = item.get("number") if isinstance(item, dict) else None
                if number is None:
                    continue
                try:
                    remote = f"N{int(number)}.gcode"
                except (TypeError, ValueError):
                    continue
                if self._is_printing_remote(current.get(pkey, ""), remote):
                    bag.add(part_key)
                    continue
                entry = files.get(remote)
                if entry is None:
                    continue
                ref_size = item.get("file_size") if isinstance(item, dict) else None
                try:
                    ref_size = int(ref_size) if ref_size is not None else None
                except (TypeError, ValueError):
                    ref_size = None
                try:
                    actual = int((entry or {}).get("size") or 0)
                except (TypeError, ValueError):
                    actual = 0
                if ref_size is not None and actual != ref_size:
                    continue
                bag.add(part_key)
            ready[pkey] = bag
        estimates = {}
        for item in items:
            value, _ = estimate_seconds(durations.get(item["part_key"]) or [])
            estimates[item["part_key"]] = value
        result = build_schedule(now, day, items, printers, ready, estimates)
        for miss in missing_ref:
            result["unscheduled"].append({
                "part_key": miss["part_key"], "number": miss["number"], "name": miss["name"],
                "remaining": miss["remaining"], "reason": "нет эталона",
            })
            result["totals"]["copies"] += miss["remaining"]
            result["totals"]["unscheduled"] += miss["remaining"]
        self._send_json(result)

    def _api_schedule_apply(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_date = payload.get("date")
        day = _iso_day(raw_date) if isinstance(raw_date, str) else ""
        if not day:
            self._send_error(400, "Неверная дата")
            return
        tasks = payload.get("tasks")
        if not isinstance(tasks, list):
            self._send_error(400, "Ожидался список tasks")
            return
        catalog = self.app.history.catalog_map()
        known = {printer.key for printer in self.app.config.printers}
        for task in tasks:
            if not isinstance(task, dict):
                self._send_error(400, "Некорректная задача")
                return
            part = str(task.get("part_key") or "")
            if part not in catalog:
                self._send_error(400, f"Неизвестная деталь: {part or 'пусто'}")
                return
            printer = str(task.get("printer_key") or "")
            if printer not in known:
                self._send_error(400, f"Принтер не найден: {printer or 'пусто'}")
                return
        try:
            result = self.app.history.save_schedule(day, tasks)
        except ValueError as exc:
            self._send_error(400, str(exc) or "Некорректные задачи")
            return
        self._send_json({"saved": result["saved"]})

    def _api_fs(self, query) -> None:
        raw = self._query_text(query, "path")
        if not raw:
            entries = [
                {"name": drive, "path": drive, "is_dir": True, "size": 0, "modified": 0.0}
                for drive in list_drives()
            ]
            self._send_json({"path": "", "parent": None, "entries": entries})
            return
        target = Path(raw)
        entries = []
        try:
            with os.scandir(target) as scanner:
                for item in scanner:
                    try:
                        if item.is_dir():
                            entries.append(
                                {
                                    "name": item.name,
                                    "path": item.path,
                                    "is_dir": True,
                                    "size": 0,
                                    "modified": 0.0,
                                }
                            )
                            continue
                        if not item.name.lower().endswith(GCODE_SUFFIX):
                            continue
                        stat = item.stat()
                    except OSError:
                        continue
                    entries.append(
                        {
                            "name": item.name,
                            "path": item.path,
                            "is_dir": False,
                            "size": stat.st_size,
                            "modified": stat.st_mtime,
                        }
                    )
        except PermissionError:
            self._send_error(403, "Нет доступа к папке")
            return
        except ValueError:
            self._send_error(400, "Некорректный путь")
            return
        except OSError:
            self._send_error(404, "Папка не найдена")
            return
        entries.sort(key=lambda entry: (not entry["is_dir"], entry["name"].lower()))
        parent = target.parent
        self._send_json(
            {
                "path": str(target),
                "parent": "" if parent == target else str(parent),
                "entries": entries,
            }
        )

    def _api_plan_import(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_path = payload.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            self._send_error(400, "Не указан путь к файлу плана")
            return
        target = Path(raw_path.strip())
        if not target.is_file():
            self._send_error(400, f"Файл не найден: {target}")
            return
        try:
            parsed = parse_plan_file(target)
        except (OSError, ValueError) as exc:
            self._send_error(400, str(exc) or "Не удалось прочитать файл плана")
            return
        result = self.app.history.import_plan(parsed["items"], *_plan_span(parsed))
        if not result["imported"]:
            self._send_error(400, "В файле плана нет данных")
            return
        days = list(parsed["days"])
        first = days[0] if days else parsed["week_start"]
        last = days[-1] if days else parsed["week_start"]
        self.app.journal.add(f"План импортирован: деталей {result['imported']}, дней {len(days)}")
        self._send_json(
            {
                "imported": result["imported"],
                "days": len(days),
                "days_with_items": result["days"],
                "week_start": parsed["week_start"],
                "start_date": first,
                "end_date": last,
                "items": parsed["items"],
            }
        )

    def _api_fs_browse(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        initial_dir = payload.get("initial_dir", "")
        if not isinstance(initial_dir, str):
            self._send_error(400, "Поле initial_dir должно быть строкой")
            return
        kind = payload.get("kind")
        if kind in (None, ""):
            kind = "gcode"
        if not isinstance(kind, str) or kind not in ("gcode", "plan"):
            self._send_error(400, "Поле kind должно быть gcode или plan")
            return
        if kind == "plan":
            browse = getattr(self.app, "browse_plan_files", None)
            fallback = _native_browse_plan_files
        else:
            browse = getattr(self.app, "browse_files", None)
            fallback = _native_browse_files
        if not callable(browse):
            browse = fallback
        if not BROWSE_LOCK.acquire(blocking=False):
            self._send_error(409, "Диалог уже открыт")
            return
        try:
            raw = browse(initial_dir.strip())
        except Exception as exc:
            LOGGER.warning("Диалог выбора файлов недоступен: %s", exc)
            self._send_error(501, "Не удалось открыть диалог выбора файлов")
            return
        finally:
            BROWSE_LOCK.release()
        if not isinstance(raw, (list, tuple)):
            raw = []
        paths = existing_plan_paths(raw) if kind == "plan" else existing_gcode_paths(raw)
        self._send_json(
            {
                "paths": paths,
                "rejected": len(raw) - len(paths),
                "cancelled": not raw,
            }
        )

    def _api_scan(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_subnet = payload.get("subnet")
        if raw_subnet is None:
            raw_subnet = ""
        if not isinstance(raw_subnet, str):
            self._send_error(400, "Поле subnet должно быть строкой")
            return
        moonraker_port = self._parse_port(payload.get("moonraker_port"), DEFAULT_PORT)
        if moonraker_port is None:
            return
        ui_port = self._parse_port(payload.get("ui_port"), MAINSAIL_PORT)
        if ui_port is None:
            return
        if not SCAN_LOCK.acquire(blocking=False):
            self._send_error(409, "Сканирование уже идёт")
            return
        try:
            subnet = raw_subnet.strip() or local_subnet()
            result = self.app.scan_func(subnet=subnet, moonraker_port=moonraker_port, ui_port=ui_port)
        except (ValueError, OSError) as exc:
            self._send_error(400, str(exc) or "Не удалось сканировать подсеть")
            return
        except Exception:
            LOGGER.exception("Сканирование подсети завершилось ошибкой")
            self._send_error(500, "Сканирование не удалось")
            return
        finally:
            SCAN_LOCK.release()
        self._send_json(result)

    def _api_printer_import(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_printers = payload.get("printers")
        if not isinstance(raw_printers, list) or not raw_printers:
            self._send_error(400, "Ожидался непустой список printers")
            return
        parsed: list[Printer] = []
        seen: set[str] = set()
        for item in raw_printers:
            if not isinstance(item, dict):
                self._send_error(400, "Некорректная запись принтера")
                return
            try:
                printer = Printer.from_dict(item)
            except (KeyError, TypeError, ValueError):
                self._send_error(400, "У принтера не указан адрес")
                return
            if not printer.host:
                self._send_error(400, "У принтера не указан адрес")
                return
            if len(printer.name) > NAME_MAX_LEN:
                self._send_error(400, f"Имя принтера не должно быть длиннее {NAME_MAX_LEN} символов")
                return
            if printer.key in seen:
                continue
            seen.add(printer.key)
            parsed.append(printer)
        with CONFIG_LOCK:
            previous = list(self.app.config.printers)
            known = {printer.key for printer in previous}
            added = [printer for printer in parsed if printer.key not in known]
            skipped = len(raw_printers) - len(added)
            if not added:
                self._send_json({"added": 0, "skipped": skipped})
                return
            self.app.config.printers = previous + added
            if not self._persist_printers(previous):
                return
        self.app.journal.add(f"Импортировано принтеров: {len(added)}")
        self._send_json({"added": len(added), "skipped": skipped})

    def _api_file_thumb(self, query) -> None:
        raw = self._query_text(query, "path")
        if not raw:
            self._send_error(400, "Не указан путь к файлу")
            return
        data = thumbnail_from_file(Path(raw))
        if not data:
            self._send_error(404, "Превью не найдено")
            return
        self._send_image(data)

    def _api_thumb(self, raw_key: str) -> None:
        key = raw_key.strip("/")
        views = self.app.monitor.snapshot().get("printers") or []
        view = next((item for item in views if item.get("key") == key), None)
        if view is None:
            self._send_error(404, "Принтер не найден")
            return
        cache_key = (key, str(view.get("file") or ""))
        data = self.app.thumb_cache.get(cache_key, lambda: None)
        if not data:
            self._send_error(404, "Превью не найдено")
            return
        version = str(view.get("thumb_version") or "")
        etag = f'"{version}"' if version else ""
        if etag and self._etag_matches(etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", IMAGE_CACHE)
            self.end_headers()
            return
        self._send_image(data, etag)

    def _api_print(self, rest: str) -> None:
        key, _, action = rest.rpartition("/")
        if not key or not action:
            self._send_error(404, "Неизвестный адрес")
            return
        if action not in CONTROL_PATHS:
            self._send_error(400, f"Неизвестное действие: {action}")
            return
        printer = next((item for item in self.app.config.printers if item.key == key), None)
        if printer is None:
            self._send_error(404, "Принтер не найден")
            return
        views = self.app.monitor.snapshot().get("printers") or []
        view = next((item for item in views if item.get("key") == key), None) or {}
        if not view.get("online"):
            self._send_error(409, "Принтер не в сети")
            return
        current = str(view.get("state") or "")
        if action == "pause" and current != "printing":
            self._send_error(409, "Пауза доступна только во время печати")
            return
        if action == "resume" and current != "paused":
            self._send_error(409, "Продолжение доступно только с паузы")
            return
        try:
            print_action(printer, action)
        except ControlError as exc:
            self._send_error(502, str(exc))
            return
        try:
            self.app.monitor.refresh()
        except Exception:
            LOGGER.exception("Не удалось обновить состояние после действия")
        self._send_json({"ok": True, "action": action})

    def _api_send(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_printers = payload.get("printers")
        raw_files = payload.get("files")
        if not isinstance(raw_printers, list) or not isinstance(raw_files, list):
            self._send_error(400, "Ожидались списки printers и files")
            return
        keys = list(dict.fromkeys(str(item) for item in raw_printers))
        known = {printer.key: printer for printer in self.app.config.printers}
        missing = [key for key in keys if key not in known]
        if missing:
            self._send_error(400, "Принтер не найден: " + ", ".join(missing))
            return
        printers = [known[key] for key in keys]
        if not printers:
            self._send_error(400, "Не выбраны принтеры.")
            return
        paths = [Path(str(item)) for item in raw_files]
        try:
            self.app.job.start(printers, paths)
        except JobError as exc:
            self._send_error(400, str(exc))
            return
        if paths:
            with CONFIG_LOCK:
                self.app.config.last_dir = str(paths[0].parent)
                try:
                    save_config(self.app.config, self.app.config_path)
                except OSError as exc:
                    self.app.journal.add(f"Не удалось сохранить каталог: {exc}", "warning")
        self.app.journal.add(f"Отправка запущена: файлов {len(paths)}, принтеров {len(printers)}")
        self._send_json({"ok": True, "files": len(paths), "printers": len(printers)}, status=202)

    def _api_printer_list(self) -> None:
        self._send_json({"printers": [self._printer_payload(item) for item in self.app.config.printers]})

    def _api_printer_create(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        printer = self._parse_printer(payload)
        if printer is None:
            return
        with CONFIG_LOCK:
            printers = list(self.app.config.printers)
            if any(item.key == printer.key for item in printers):
                self._send_error(409, "Принтер с таким адресом уже добавлен")
                return
            self.app.config.printers = printers + [printer]
            if not self._persist_printers(printers):
                return
        self.app.journal.add(f"Принтер добавлен: {printer.name}")
        self._send_json({"ok": True, "printer": self._printer_payload(printer)}, status=201)

    def _api_printer_update(self, raw_key: str) -> None:
        key = raw_key.strip("/")
        payload = self._read_json()
        if payload is None:
            return
        with CONFIG_LOCK:
            printers = list(self.app.config.printers)
            index = next((position for position, item in enumerate(printers) if item.key == key), None)
            if index is None:
                self._send_error(404, "Принтер не найден")
                return
            printer = self._parse_printer(payload, printers[index])
            if printer is None:
                return
            if any(item.key == printer.key for position, item in enumerate(printers) if position != index):
                self._send_error(409, "Принтер с таким адресом уже добавлен")
                return
            updated = list(printers)
            updated[index] = printer
            self.app.config.printers = updated
            if not self._persist_printers(printers):
                return
        self.app.journal.add(f"Принтер сохранён: {printer.name}")
        self._send_json({"ok": True, "printer": self._printer_payload(printer)})

    def _api_printer_rename(self) -> None:
        payload = self._read_json()
        if payload is None:
            return
        raw_updates = payload.get("updates")
        if not isinstance(raw_updates, list) or not raw_updates:
            self._send_error(400, "Ожидался непустой список updates")
            return
        errors: list[str] = []
        applied: dict[str, str] = {}
        with CONFIG_LOCK:
            printers = list(self.app.config.printers)
            known = {item.key for item in printers}
            for item in raw_updates:
                if not isinstance(item, dict):
                    errors.append("Некорректная запись")
                    continue
                key = str(item.get("key") or "").strip()
                name = str(item.get("name") or "").strip()
                if not key:
                    errors.append("Не указан ключ принтера")
                    continue
                if key not in known:
                    errors.append(f"Принтер не найден: {key}")
                    continue
                if key in applied:
                    errors.append(f"Повторное обновление: {key}")
                    continue
                if not name:
                    errors.append(f"Пустое имя: {key}")
                    continue
                if len(name) > NAME_MAX_LEN:
                    errors.append(f"Имя длиннее {NAME_MAX_LEN} символов: {key}")
                    continue
                applied[key] = name
            if applied:
                updated = [
                    Printer(
                        name=applied[item.key],
                        host=item.host,
                        port=item.port,
                        mainsail_port=item.mainsail_port,
                    )
                    if item.key in applied
                    else item
                    for item in printers
                ]
                self.app.config.printers = updated
                if not self._persist_printers(printers):
                    return
        if applied:
            self.app.journal.add(f"Переименовано принтеров: {len(applied)}")
        self._send_json({"ok": True, "renamed": len(applied), "errors": errors})

    def _api_printer_delete(self, raw_key: str) -> None:
        key = raw_key.strip("/")
        with CONFIG_LOCK:
            printers = list(self.app.config.printers)
            index = next((position for position, item in enumerate(printers) if item.key == key), None)
            if index is None:
                self._send_error(404, "Принтер не найден")
                return
            self.app.config.printers = [item for position, item in enumerate(printers) if position != index]
            if not self._persist_printers(printers):
                return
        self.app.journal.add(f"Принтер удалён: {key}")
        self._send_json({"ok": True})

    def _parse_printer(self, payload: dict, base: Printer | None = None) -> Printer | None:
        host = str(payload.get("host") or "").strip()
        if base is not None and not host:
            host = base.host
        if not host:
            self._send_error(400, "Укажите адрес принтера")
            return None
        port = self._parse_port(payload.get("port"), base.port if base is not None else DEFAULT_PORT)
        if port is None:
            return None
        mainsail_port = self._parse_port(
            payload.get("mainsail_port"),
            base.mainsail_port if base is not None else MAINSAIL_PORT,
        )
        if mainsail_port is None:
            return None
        raw_name = payload.get("name")
        if raw_name is None and base is not None:
            name = base.name
        else:
            name = str(raw_name or "").strip()
        if not name:
            if base is not None:
                self._send_error(400, "Имя принтера не может быть пустым")
                return None
            name = host
        if len(name) > NAME_MAX_LEN:
            self._send_error(400, f"Имя принтера не должно быть длиннее {NAME_MAX_LEN} символов")
            return None
        return Printer(name=name, host=host, port=port, mainsail_port=mainsail_port)

    def _parse_port(self, raw, fallback: int) -> int | None:
        if raw is None or raw == "":
            return fallback
        try:
            value = int(raw)
        except (TypeError, ValueError):
            self._send_error(400, "Порт должен быть числом")
            return None
        if not 1 <= value <= 65535:
            self._send_error(400, "Порт должен быть от 1 до 65535")
            return None
        return value

    def _persist_printers(self, previous) -> bool:
        try:
            save_config(self.app.config, self.app.config_path)
        except OSError as exc:
            self.app.config.printers = previous
            self._send_error(500, f"Не удалось сохранить конфигурацию: {exc}")
            return False
        self.app.monitor.set_printers(self.app.config.printers)
        return True

    @staticmethod
    def _printer_payload(printer: Printer) -> dict:
        payload = printer.to_dict()
        payload["key"] = printer.key
        return payload

    def _buffer_body(self) -> None:
        self._body = b""
        self._body_error = None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._body_error = (400, "Некорректная длина тела запроса")
            return
        if length < 0:
            self._body_error = (400, "Некорректная длина тела запроса")
            return
        if length > MAX_BODY_BYTES:
            self.rfile.read(MAX_BODY_BYTES)
            self._body_error = (413, "Тело запроса больше 1 МБ")
            self.close_connection = True
            return
        if length:
            self._body = self.rfile.read(length)

    def _read_json(self) -> dict | None:
        if self._body_error is not None:
            status, message = self._body_error
            self._send_error(status, message)
            return None
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send_error(415, "Ожидался Content-Type application/json")
            return None
        if not self._body:
            return {}
        try:
            payload = json.loads(self._body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_error(400, "Некорректный JSON в запросе")
            return None
        if not isinstance(payload, dict):
            self._send_error(400, "Ожидался JSON-объект")
            return None
        return payload

    @staticmethod
    def _query_text(query, name: str) -> str:
        return (query.get(name) or [""])[0].strip()

    def _query_int(self, query, name: str) -> int:
        raw = self._query_text(query, name)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _query_float(query, name: str, fallback: float) -> float:
        raw = (query.get(name) or [""])[0].strip()
        if not raw:
            return fallback
        try:
            return float(raw)
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _target_int(raw):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        if not math.isfinite(raw) or raw < 0 or int(raw) != raw:
            return None
        return int(raw)

    @staticmethod
    def _target_float(raw):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        if not math.isfinite(raw) or raw < 0:
            return None
        return float(raw)

    def _etag_matches(self, etag: str) -> bool:
        header = (self.headers.get("If-None-Match") or "").strip()
        if not header:
            return False
        if header == "*":
            return True
        return etag in [token.strip() for token in header.split(",")]


    def _resolve_static(self, path: str) -> Path | None:
        relative = "index.html" if path in ("", "/") else path.lstrip("/")
        try:
            target = (WEB_DIR / relative).resolve()
        except (OSError, ValueError):
            return None
        if not target.is_relative_to(WEB_DIR.resolve()):
            return None
        if not target.is_file():
            return None
        return target

    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", JSON_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        for name, value in CACHE_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status=status)

    def _send_file(self, path: Path) -> None:
        try:
            body = path.read_bytes()
        except OSError:
            self._send_error(404, "Файл не найден")
            return
        content_type = MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in CACHE_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_csv(self, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in CACHE_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_image(self, data: bytes, etag: str = "") -> None:
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", IMAGE_CACHE)
        self.send_header("X-Content-Type-Options", "nosniff")
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args) -> None:
        LOGGER.debug("%s - %s", self.address_string(), format % args)


def create_server(app, host: str = "127.0.0.1", port: int = 0):
    handler = type("BoundHandler", (FarmHandler,), {"app": app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    if hasattr(app, "attach_server"):
        app.attach_server(server)
    return server


def find_running_instance(host: str, ports, timeout: float = 0.5) -> str | None:
    for port in ports:
        url = f"http://{host}:{port}"
        try:
            response = requests.get(f"{url}/api/state", timeout=timeout)
        except Exception:
            continue
        if response.status_code == 200:
            return url
    return None


def read_instance_state(url: str, timeout: float = 1.0) -> dict | None:
    try:
        response = requests.get(f"{url}/api/state", timeout=timeout)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def stop_instance(url: str, timeout: float = 2.0) -> None:
    try:
        requests.post(f"{url}/api/shutdown", timeout=timeout)
    except Exception:
        pass


def configure_logging(path: Path) -> None:
    path = Path(path)
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    for handler in logger.handlers:
        if isinstance(handler, logging.handlers.RotatingFileHandler):
            if Path(handler.baseFilename) == path.resolve():
                return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)


def main() -> int:
    configure_logging(APP_DIR / "farm.log")
    existing = find_running_instance("127.0.0.1", PORT_RANGE)
    if existing:
        state = read_instance_state(existing)
        if state and state.get("version") == APP_VERSION:
            LOGGER.info("Панель уже запущена: %s", existing)
            webbrowser.open(existing)
            return 0
        LOGGER.warning("Найден устаревший экземпляр %s — перезапускаем", existing)
        stop_instance(existing)
        for _ in range(50):
            if find_running_instance("127.0.0.1", PORT_RANGE, timeout=0.1) is None:
                break
            time.sleep(0.1)
    app = FarmApp(start_monitor=True)
    server = None
    for port in PORT_RANGE:
        try:
            server = create_server(app, port=port)
        except OSError:
            continue
        break
    if server is None:
        LOGGER.error("Не удалось занять порт для панели")
        return 1
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    app.monitor.start()
    LOGGER.info("Панель запущена: %s", url)
    webbrowser.open(url)

    def watch_idle() -> None:
        while True:
            time.sleep(IDLE_CHECK_SECONDS)
            if app.should_shutdown(time.time()):
                LOGGER.info("Панель остановлена по бездействию")
                app.shutdown()
                return

    threading.Thread(target=watch_idle, name="farm-idle", daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())







