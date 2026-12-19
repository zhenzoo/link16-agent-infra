#!/usr/bin/env python3
"""Host Default-desktop open-local callback broker for Link16."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


BROKER_POINTER = Path.home() / ".link16" / "desktop-open-broker.json"
REQUEST_SCHEMA = "open-local-request-v1"
RESPONSE_SCHEMA = "open-local-response-v1"
MAX_REQUEST_AGE_SECONDS = 60.0
RESPONSE_TTL_SECONDS = 600.0
POLL_INTERVAL_SECONDS = 0.25
HEARTBEAT_INTERVAL_SECONDS = 5.0
_GLOB_CHARS = frozenset("*?[]")
ALLOWED_DESKTOP_LAUNCHABLES = frozenset({".exe", ".msi", ".lnk"})
BLOCKED_EXTENSIONS = frozenset({
    ".bat", ".cmd", ".com", ".msp",
    ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".scr", ".pif", ".hta", ".reg",
    ".msc", ".cpl", ".jar", ".dll", ".sys", ".drv", ".ocx",
})

_WORKER_LOCK = threading.Lock()
_WORKER_THREAD: threading.Thread | None = None


def current_desktop_name() -> str:
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetThreadDesktop.argtypes = [w.DWORD]
        user32.GetThreadDesktop.restype = w.HANDLE
        user32.GetUserObjectInformationW.argtypes = [
            w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)
        ]
        user32.GetUserObjectInformationW.restype = w.BOOL
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not hdesk:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        needed = w.DWORD()
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
    except (OSError, AttributeError):
        return ""
    return ""


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def find_open_local_script(explicit: Path | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_script = os.environ.get("LINK16_OPEN_LOCAL_SCRIPT")
    if env_script:
        candidates.append(Path(env_script))
    candidates.extend([
        Path.home() / ".claude-personal" / "skills" / "open-local" / "scripts" / "open_local.py",
        Path.home() / ".claude" / "skills" / "open-local" / "scripts" / "open_local.py",
    ])
    for item in candidates:
        if item.is_file():
            return item
    raise FileNotFoundError("open_local.py not found in managed skill directories")


def validate_request_path(raw: str) -> Path:
    value = str(raw or "").strip()
    if not value:
        raise ValueError("empty_path")
    if "://" in value:
        raise ValueError("url_not_allowed")
    if value.startswith("\\\\") or value.startswith("//"):
        raise ValueError("unc_path_not_allowed")
    if any(ch in value for ch in _GLOB_CHARS):
        raise ValueError("glob_not_allowed")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        raise ValueError("relative_path_not_allowed")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("target_is_not_file")
    if resolved.suffix.lower() in BLOCKED_EXTENSIONS:
        raise ValueError(f"blocked_extension:{resolved.suffix.lower()}")
    return resolved


class DesktopOpenWorker:
    def __init__(
        self,
        state_dir: Path,
        *,
        open_local_script: Path | None = None,
        desktop_provider=None,
        pointer_path: Path | None = None,
    ):
        self.queue_dir = Path(state_dir) / "desktop-open"
        self.req_dir = self.queue_dir / "requests"
        self.resp_dir = self.queue_dir / "responses"
        self.hb_path = self.queue_dir / "heartbeat.json"
        self.open_local_script = open_local_script
        self._desktop_provider = desktop_provider or current_desktop_name
        self.pointer_path = pointer_path or BROKER_POINTER
        self._last_hb = 0.0
        self._last_prune = 0.0

    def desktop_name(self) -> str:
        return str(self._desktop_provider() or "")

    def is_ready(self) -> bool:
        return self.desktop_name().casefold() == "default"

    def write_heartbeat(self, *, force: bool = False) -> dict:
        now = time.time()
        if not force and now - self._last_hb < HEARTBEAT_INTERVAL_SECONDS:
            return {}
        desk = self.desktop_name()
        ready = desk.casefold() == "default"
        hb = {
            "schema": "open-local-heartbeat-v1",
            "pid": os.getpid(),
            "desktop": desk,
            "ready": ready,
            "queue_dir": str(self.queue_dir),
            "ts": now,
        }
        self.req_dir.mkdir(parents=True, exist_ok=True)
        self.resp_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.hb_path, hb)
        if ready:
            try:
                _atomic_write_json(self.pointer_path, {
                    "queue_dir": str(self.queue_dir),
                    "pid": os.getpid(),
                    "desktop": desk,
                    "ts": now,
                })
            except OSError:
                pass
        self._last_hb = now
        return hb

    def prune_responses(self, *, force: bool = False) -> int:
        now = time.time()
        if not force and now - self._last_prune < 60.0:
            return 0
        removed = 0
        if self.resp_dir.is_dir():
            for item in self.resp_dir.glob("*.json"):
                try:
                    if now - item.stat().st_mtime > RESPONSE_TTL_SECONDS:
                        item.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass
        self._last_prune = now
        return removed

    def _run_direct_open(self, path: Path, timeout: float, settle: float) -> dict:
        script = find_open_local_script(self.open_local_script)
        cmd = [
            sys.executable, str(script),
            "--direct", "--json",
            "--timeout", str(timeout),
            "--settle", str(settle),
            "--", str(path),
        ]
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + settle + 15.0,
            creationflags=no_window,
        )
        stdout = (completed.stdout or "").strip()
        if stdout:
            parsed = json.loads(stdout)
            rows = parsed.get("results") if isinstance(parsed, dict) else None
            if isinstance(rows, list) and rows:
                return dict(rows[0])
        return {
            "path": str(path),
            "launch_accepted": False,
            "status": "failed",
            "verified": False,
            "error": (completed.stderr or stdout or f"exit={completed.returncode}")[:300],
        }

    def process_request_file(self, req_path: Path) -> dict | None:
        try:
            raw = json.loads(req_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            req_path.unlink(missing_ok=True)
            return None
        req_id = str(raw.get("request_id") or req_path.stem)
        desk = self.desktop_name()
        try:
            if raw.get("schema") != REQUEST_SCHEMA:
                raise ValueError("invalid_request_schema")
            age = time.time() - float(raw.get("created_at") or 0)
            if age > MAX_REQUEST_AGE_SECONDS or age < -10.0:
                raise ValueError("request_expired")
            if desk.casefold() != "default":
                raise RuntimeError(f"broker_not_on_default_desktop:{desk or 'unknown'}")
            target = validate_request_path(raw.get("path") or "")
            timeout = min(60.0, max(1.0, float(raw.get("timeout") or 25.0)))
            settle = min(5.0, max(0.5, float(raw.get("settle") or 1.0)))
            result = self._run_direct_open(target, timeout, settle)
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            result = {
                "path": str(raw.get("path") or ""),
                "launch_accepted": False,
                "status": "failed",
                "verified": False,
                "ok": False,
                "error": str(exc),
                "desktop": desk,
            }
        response = {
            "schema": RESPONSE_SCHEMA,
            "request_id": req_id,
            "execution_desktop": desk,
            "broker_pid": os.getpid(),
            "completed_at": time.time(),
            "result": result,
        }
        _atomic_write_json(self.resp_dir / f"{req_id}.json", response)
        req_path.unlink(missing_ok=True)
        return response

    def serve_once(self) -> int:
        self.write_heartbeat()
        self.prune_responses()
        if not self.req_dir.is_dir():
            return 0
        count = 0
        for req_path in sorted(self.req_dir.glob("*.json")):
            if self.process_request_file(req_path) is not None:
                count += 1
                self.write_heartbeat(force=True)
        return count


def start_background_worker(state_dir: Path, *, open_local_script: Path | None = None) -> threading.Thread:
    global _WORKER_THREAD
    with _WORKER_LOCK:
        if _WORKER_THREAD is not None and _WORKER_THREAD.is_alive():
            return _WORKER_THREAD
        worker = DesktopOpenWorker(state_dir, open_local_script=open_local_script)
        worker.write_heartbeat(force=True)

        def _loop():
            while True:
                try:
                    worker.serve_once()
                except Exception:
                    pass
                try:
                    time.sleep(POLL_INTERVAL_SECONDS)
                except BaseException:
                    return

        thread = threading.Thread(target=_loop, name="link16-desktop-open", daemon=True)
        thread.start()
        _WORKER_THREAD = thread
        return thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Link16 Default-desktop open-local callback broker.")
    parser.add_argument("cmd", choices=("status", "serve-once"), default="status", nargs="?")
    parser.add_argument("--state-dir", default=str(Path(__file__).resolve().parent / "_state"))
    args = parser.parse_args(argv)
    sd = Path(args.state_dir)
    if args.cmd == "serve-once":
        worker = DesktopOpenWorker(sd)
        worker.write_heartbeat(force=True)
        processed = worker.serve_once()
        print(json.dumps({"ok": True, "desktop": worker.desktop_name(), "ready": worker.is_ready(), "processed": processed}, ensure_ascii=False))
        return 0
    hb_path = sd / "desktop-open" / "heartbeat.json"
    hb = json.loads(hb_path.read_text(encoding="utf-8")) if hb_path.is_file() else None
    print(json.dumps({"current_desktop": current_desktop_name(), "heartbeat": hb}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
