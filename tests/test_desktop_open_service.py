"""Tests for Link16 Default-desktop open-local broker and upgraded open_local verification."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))
OPEN_LOCAL_SCRIPTS = Path.home() / ".claude-personal" / "skills" / "open-local" / "scripts"
if OPEN_LOCAL_SCRIPTS.is_dir():
    sys.path.insert(0, str(OPEN_LOCAL_SCRIPTS))

import desktop_open_service as dos


def test_validate_request_path_allows_desktop_executables_and_blocks_scripts(tmp_path):
    ok_html = tmp_path / "board.html"
    ok_html.write_text("<html><title>Board</title></html>", encoding="utf-8")
    assert dos.validate_request_path(str(ok_html)) == ok_html.resolve()

    ok_png = tmp_path / "cover.png"
    ok_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert dos.validate_request_path(str(ok_png)) == ok_png.resolve()

    for ext in (".mp4", ".exe", ".lnk", ".msi"):
        good = tmp_path / f"app{ext}"
        good.write_bytes(b"MZ" if ext == ".exe" else b"data")
        assert dos.validate_request_path(str(good)) == good.resolve()

    for ext in (".bat", ".cmd", ".ps1", ".vbs", ".reg", ".dll"):
        bad = tmp_path / f"danger{ext}"
        bad.write_text("x", encoding="utf-8")
        with pytest.raises(ValueError, match="blocked_extension"):
            dos.validate_request_path(str(bad))

    for bad_raw in ("", "https://example.com/a.html", r"\\server\share\a.png", str(tmp_path / "*.png"), str(tmp_path), "relative.html"):
        with pytest.raises(ValueError):
            dos.validate_request_path(bad_raw)


def test_worker_fails_closed_when_not_on_default_desktop(tmp_path):
    target = tmp_path / "demo.html"
    target.write_text("<html><title>Demo Page</title></html>", encoding="utf-8")
    worker = dos.DesktopOpenWorker(
        tmp_path,
        desktop_provider=lambda: "exebox-ISOLATED",
        pointer_path=tmp_path / "pointer.json",
    )
    hb = worker.write_heartbeat(force=True)
    assert hb["ready"] is False
    assert hb["desktop"] == "exebox-ISOLATED"
    assert not (tmp_path / "pointer.json").exists()

    req_file = worker.req_dir / "req-1.json"
    req_file.write_text(json.dumps({
        "schema": dos.REQUEST_SCHEMA,
        "request_id": "req-1",
        "path": str(target),
        "timeout": 5.0,
        "settle": 1.0,
        "created_at": time.time(),
    }), encoding="utf-8")
    resp = worker.process_request_file(req_file)
    assert resp is not None
    assert resp["result"]["verified"] is False
    assert "broker_not_on_default_desktop" in resp["result"]["error"]


def test_worker_round_trip_and_open_local_client_broker_delegation(tmp_path, monkeypatch):
    if not OPEN_LOCAL_SCRIPTS.is_dir():
        pytest.skip("open-local scripts not installed")
    import open_local

    target = tmp_path / "report.html"
    target.write_text("<html><title>Kinetic Daily Report</title></html>", encoding="utf-8")
    worker = dos.DesktopOpenWorker(
        tmp_path,
        desktop_provider=lambda: "Default",
        pointer_path=tmp_path / "pointer.json",
    )
    hb = worker.write_heartbeat(force=True)
    assert hb["ready"] is True
    assert (tmp_path / "pointer.json").is_file()

    def fake_direct(path: Path, timeout: float, settle: float) -> dict:
        return {
            "path": str(path),
            "launch_accepted": True,
            "status": "visible_confirmed",
            "verified": True,
            "identity_basis": "browser_address_full_path",
            "desktop": "Default",
            "window": {"hwnd": 4242, "title": "Kinetic Daily Report - Google Chrome", "process_name": "chrome.exe"},
            "events": [{"event": "launch_submitted", "t_ms": 0}, {"event": "visible_confirmed", "t_ms": 420}],
        }

    monkeypatch.setattr(worker, "_run_direct_open", fake_direct)

    stop_flag = threading.Event()

    def bg():
        while not stop_flag.is_set():
            worker.serve_once()
            time.sleep(0.05)

    t = threading.Thread(target=bg, daemon=True)
    t.start()
    try:
        cb_file = tmp_path / "callback.json"
        import windows_visibility
        monkeypatch.setattr(windows_visibility, "current_desktop_name", lambda: "exebox-TEST")
        rc = open_local.main([
            "--json",
            "--broker-dir", str(worker.queue_dir),
            "--callback-file", str(cb_file),
            "--timeout", "5",
            "--settle", "1",
            "--", str(target),
        ])
    finally:
        stop_flag.set()
        t.join(timeout=2)

    assert rc == 0
    cb = json.loads(cb_file.read_text(encoding="utf-8"))
    assert cb["ok"] is True
    row = cb["results"][0]
    assert row["verified"] is True
    assert row["via"] == "link16_desktop_broker"
    assert row["caller_desktop"] == "exebox-TEST"
    assert row["execution_desktop"] == "Default"
    assert row["callback_id"].startswith("req-")
    assert row["identity_basis"] == "browser_address_full_path"


def test_isolated_desktop_without_broker_fails_closed_without_blind_launch(tmp_path, monkeypatch):
    if not OPEN_LOCAL_SCRIPTS.is_dir():
        pytest.skip("open-local scripts not installed")
    import open_local
    import windows_visibility

    target = tmp_path / "photo.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n")
    launched = []
    monkeypatch.setattr(open_local, "launch", lambda p: launched.append(p))
    monkeypatch.setattr(windows_visibility, "current_desktop_name", lambda: "exebox-SANDBOX")
    monkeypatch.setattr(open_local, "_live_broker", lambda explicit=None: (None, None))
    cb_file = tmp_path / "cb_fail.json"
    rc = open_local.main(["--json", "--callback-file", str(cb_file), "--", str(target)])
    assert rc == 2
    assert launched == []
    row = json.loads(cb_file.read_text(encoding="utf-8"))["results"][0]
    assert row["verified"] is False
    assert row["launch_accepted"] is False
    assert row["reason"] == "isolated_desktop_no_broker"
    assert row["caller_desktop"] == "exebox-SANDBOX"


def test_windows_visibility_html_title_and_preexisting_activation(tmp_path):
    if not OPEN_LOCAL_SCRIPTS.is_dir():
        pytest.skip("open-local scripts not installed")
    import windows_visibility as wv

    html_file = tmp_path / "index.html"
    html_file.write_text("<html><head><title>Proactive Triage Board</title></head></html>", encoding="utf-8")
    assert wv.html_document_title(html_file) == "Proactive Triage Board"

    before_chrome = [wv.Window(101, 10, "Old Tab - Google Chrome", "Chrome_WidgetWin_1", True, False, False, (0, 0, 1200, 800))]
    after_chrome = [wv.Window(101, 10, "Proactive Triage Board - Google Chrome", "Chrome_WidgetWin_1", True, False, False, (0, 0, 1200, 800))]
    sel, err = wv.select_target(after_chrome, before_chrome, html_file, html_title="Proactive Triage Board")
    assert err is None and sel is not None
    assert sel[1] == "html_title_after_open" and sel[2] is True

    png_file = tmp_path / "P254-v4-cover.png"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    before_photo = [wv.Window(202, 20, "P254-v4-cover.png - 照片", "ApplicationFrameWindow", True, True, False, (0, 0, 800, 600))]
    after_photo = [wv.Window(202, 20, "P254-v4-cover.png - 照片", "ApplicationFrameWindow", True, False, False, (0, 0, 800, 600))]
    sel2, err2 = wv.select_target(after_photo, before_photo, png_file, before_foreground=999, current_foreground=202)
    assert err2 is None and sel2 is not None
    assert sel2[1] == "exact_filename_activated_after_open" and sel2[2] is True


def test_windows_visibility_exe_mp4_and_process_detachment(tmp_path):
    if not OPEN_LOCAL_SCRIPTS.is_dir():
        pytest.skip("open-local scripts not installed")
    import windows_visibility as wv

    exe_file = tmp_path / "TopSAP.exe"
    exe_file.write_bytes(b"MZ")
    mp4_file = tmp_path / "kunpeng_demo_clip.mp4"
    mp4_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    class FakeDesktop:
        def __init__(self, images, ptable, alive_pids, cmdlines=None):
            self._images = images
            self._ptable = ptable
            self._alive = alive_pids
            self._cmdlines = cmdlines or {}

        def process_image(self, pid):
            return self._images.get(pid, "")

        def process_table(self):
            return dict(self._ptable)

        def is_process_alive(self, pid):
            return pid in self._alive

        def query_command_lines(self, pids):
            return {p: self._cmdlines[p] for p in pids if p in self._cmdlines}

        def cmdline_or_media_identity(self, windows, before, eff_path, *, before_pids=None, before_foreground=0, current_foreground=0):
            return wv.Desktop.cmdline_or_media_identity(
                self, windows, before, eff_path,
                before_pids=before_pids, before_foreground=before_foreground, current_foreground=current_foreground,
            )

    fake = FakeDesktop(
        images={7352: str(exe_file), 8801: r"C:\Windows\System32\ApplicationFrameHost.exe"},
        ptable={7352: (2872, "TopSAP.exe"), 8801: (1000, "ApplicationFrameHost.exe"), 9102: (2872, "Microsoft.Media.Player.exe"), 9900: (5000, "child.exe")},
        alive_pids={7352, 8801, 9102, 9900},
        cmdlines={},
    )

    win_exe = [wv.Window(301, 7352, "天融信", "Chrome_WidgetWin_1", True, False, False, (100, 100, 900, 700))]
    sel_exe, err_exe = wv.select_target(win_exe, [], exe_file, desktop=fake, before_pids={1000})
    assert err_exe is None and sel_exe is not None
    assert sel_exe[1] == "exe_process_image_match" and sel_exe[2] is True

    win_mp4_stem = [wv.Window(302, 8802, "kunpeng_demo_clip - PotPlayer", "PotPlayer64", True, False, False, (100, 100, 900, 700))]
    sel_stem, err_stem = wv.select_target(win_mp4_stem, [], mp4_file, desktop=fake, before_pids={1000})
    assert err_stem is None and sel_stem is not None
    assert sel_stem[1] == "filename_stem_after_open" and sel_stem[2] is True

    win_uwp_mp4 = [wv.Window(303, 8801, "媒体播放器", "ApplicationFrameWindow", True, False, False, (100, 100, 900, 700))]
    sel_uwp, err_uwp = wv.select_target(win_uwp_mp4, [], mp4_file, desktop=fake, before_pids={1000, 8801})
    assert err_uwp is None and sel_uwp is not None
    assert sel_uwp[1] == "media_player_process_confirmed" and sel_uwp[2] is True

    desk_helper = wv.Desktop.__new__(wv.Desktop)
    assert desk_helper.is_detached_from_caller(7352, 5000, ptable=fake.process_table()) is True
    assert desk_helper.is_detached_from_caller(9900, 5000, ptable=fake.process_table()) is False
