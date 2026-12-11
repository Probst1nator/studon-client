"""Tests for the daemon's control channel (studon_daemon.py) and the MCP server.

Sockets live in a short directory under /tmp: AF_UNIX paths are limited to about
107 bytes and pytest's tmp_path can be longer. Nothing here touches the network,
Firefox or the real ~/.local/state/studon-client.
"""
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import studon_daemon as D  # noqa: E402


@pytest.fixture
def sock_dir(monkeypatch):
    path = tempfile.mkdtemp(prefix="studon-t-", dir="/tmp")
    monkeypatch.setenv("STUDON_STATE_DIR", path)
    monkeypatch.delenv("STUDON_DAEMON_SOCKET", raising=False)
    yield path
    shutil.rmtree(path, ignore_errors=True)


COURSES = [
    {"ref_id": "100", "folder": "Allgemeine Werkstoffeigenschaften I", "title": "Allgemeine Werkstoffeigenschaften I",
     "path": "/dl/Allgemeine Werkstoffeigenschaften I", "source_url": "u1"},
    {"ref_id": "200", "folder": "Mikro- und Nanostrukturforschung", "title": "Mikro- und Nanostrukturforschung",
     "path": "/dl/Mikro- und Nanostrukturforschung", "source_url": "u2"},
    {"ref_id": "300", "folder": "Materialsammlung MWTNTKIM", "title": "Materialsammlung MWTNTKIM",
     "path": "/dl/Materialsammlung MWTNTKIM", "source_url": "u3"},
    {"ref_id": "400", "folder": "Werkstoffsimulation", "title": "Werkstoffsimulation (WS)",
     "path": "/dl/Werkstoffsimulation", "source_url": "u4"},
]


# --- course resolution ----------------------------------------------------------

def test_resolve_by_ref_id_and_by_link():
    assert D.resolve_course("200", COURSES)["folder"].startswith("Mikro")
    link = "https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id=300"
    assert D.resolve_course(link, COURSES)["ref_id"] == "300"


def test_daemon_reads_course_links_like_the_client():
    from studon_courses import ref_id_of
    links = ["https://www.studon.fau.de/studon/goto.php?target=crs_5",
             "https://www.studon.fau.de/studon/goto.php?target=grp_6",
             "https://www.studon.fau.de/studon/ilias.php?ref_id=7&cmd=view",
             "https://www.studon.fau.de/studon/goto.php?target=crs_8&ref_id=9",
             "https://www.studon.fau.de/studon/goto.php?target=file_10", "", "u1"]
    for link in links:
        assert D._ref_id(link) == (ref_id_of(link) or "")
    courses = [{"ref_id": D._ref_id(links[0]), "folder": "Gamma", "title": "Gamma",
                "path": "/dl/Gamma", "source_url": links[0]}]
    assert D.resolve_course("5", courses)["folder"] == "Gamma"
    assert D.resolve_course(links[0], courses)["folder"] == "Gamma"


def test_resolve_by_name_substring_and_case():
    assert D.resolve_course("nano", COURSES)["ref_id"] == "200"
    assert D.resolve_course("MATERIALSAMMLUNG", COURSES)["ref_id"] == "300"
    assert D.resolve_course("/dl/Werkstoffsimulation", COURSES)["ref_id"] == "400"


def test_resolve_exact_name_beats_substring():
    courses = COURSES + [{"ref_id": "500", "folder": "Werkstoffsimulation II", "title": "x", "path": "/dl/ws2"}]
    assert D.resolve_course("Werkstoffsimulation", courses)["ref_id"] == "400"


def test_resolve_ambiguous_lists_candidates():
    with pytest.raises(D.ResolveError) as e:
        D.resolve_course("werkstoff", COURSES)
    assert e.value.code == "ambiguous"
    assert len(e.value.candidates) == 2


def test_resolve_unknown_and_empty():
    with pytest.raises(D.ResolveError) as e:
        D.resolve_course("quantum", COURSES)
    assert e.value.code == "not_found"
    with pytest.raises(D.ResolveError):
        D.resolve_course("  ", COURSES)


# --- job queue ---------------------------------------------------------------------

def test_queue_runs_jobs_in_order_one_at_a_time():
    running, order = [], []
    peak = []

    def execute(job):
        running.append(job.id)
        peak.append(len(running))
        time.sleep(0.02)
        order.append(job.id)
        running.remove(job.id)
        return {"downloaded": 1}

    q = D.JobQueue(execute)
    q.start()
    jobs = [q.submit("lecture", payload={})[0] for _ in range(4)]
    for j in jobs:
        q.wait(j.id, 5)
    q.stop()
    assert order == [j.id for j in jobs]
    assert max(peak) == 1
    assert all(j.state == D.DONE and j.result == {"downloaded": 1} for j in jobs)


def test_queue_job_state_comes_from_the_result_and_errors_do_not_kill_the_worker():
    def execute(job):
        if job.kind == "daily":
            raise RuntimeError("boom")
        return {"state": "skipped", "message": "busy"}

    q = D.JobQueue(execute)
    q.start()
    bad = q.submit("daily")[0]
    good = q.submit("lecture")[0]
    q.wait(bad.id, 5)
    q.wait(good.id, 5)
    q.stop()
    assert bad.state == D.FAILED and "boom" in bad.result["message"]
    assert good.state == D.SKIPPED and "state" not in good.result


def test_queue_does_not_queue_the_same_course_twice():
    gate = threading.Event()
    q = D.JobQueue(lambda job: gate.wait(5) and {})
    q.start()
    course = {"path": "/dl/a", "folder": "a", "title": "a", "ref_id": "1"}
    first, created1 = q.submit("course", course=course)
    time.sleep(0.05)  # first is running now
    again, created2 = q.submit("course", course=course)
    other, created3 = q.submit("course", course={**course, "path": "/dl/b"})
    assert (created1, created2, created3) == (True, False, True)
    assert again is first and other is not first
    gate.set()
    q.wait(other.id, 5)
    q.stop()


def test_queue_upgrades_a_queued_job_to_interactive():
    gate = threading.Event()
    q = D.JobQueue(lambda job: gate.wait(5) and {})
    q.start()
    q.submit("lecture")  # occupies the worker
    time.sleep(0.05)
    course = {"path": "/dl/a"}
    queued, _ = q.submit("course", course=course, interactive=False)
    same, created = q.submit("course", course=course, interactive=True)
    assert same is queued and not created and queued.interactive
    gate.set()
    q.wait(queued.id, 5)
    q.stop()


def test_queue_forgets_old_finished_jobs():
    q = D.JobQueue(lambda job: {}, history=3)
    q.start()
    jobs = [q.submit("lecture")[0] for _ in range(6)]
    q.wait(jobs[-1].id, 5)
    q.submit("lecture")
    q.stop()
    assert len(q.recent(100)) <= 4


# --- protocol over a real socket -----------------------------------------------------

@pytest.fixture
def served(sock_dir):
    """A Daemon with a fake executor behind a real ControlServer."""
    executed = []

    def execute(job):
        executed.append(job)
        if job.course and job.course["ref_id"] == "300":
            return {"state": "failed", "code": "login_required", "message": "not logged in"}
        time.sleep(job.payload.get("sleep", 0))
        return {"downloaded": 2, "extracted": 0, "files": ["a/x.pdf", "a/y.pdf"]}

    core = D.Daemon(execute, lambda: COURSES, info=lambda: {"next_fires": {"Werkstoffsimulation": "2026-10-23T10:10"},
                                                              "login": "not flagged"})
    server = D.ControlServer(D.socket_path(), core.handle)
    server.start()
    core.queue.start()
    yield core
    core.queue.stop()
    server.shutdown()
    server.server_close()


def test_socket_is_mode_600_in_a_private_directory(served, sock_dir):
    assert stat.S_IMODE(os.stat(D.socket_path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(sock_dir).st_mode) == 0o700


def test_status_reports_the_daemon(served):
    reply = D.call({"op": "status"})
    assert reply["ok"]
    daemon = reply["daemon"]
    assert daemon["pid"] == os.getpid() and daemon["state"] == "idle" and daemon["queued"] == 0
    assert daemon["next_fires"] == {"Werkstoffsimulation": "2026-10-23T10:10"}
    assert D.daemon_up()


def test_sync_course_then_wait_returns_the_files(served):
    queued = D.call({"op": "sync_course", "course": "nano", "interactive": True})
    assert queued["ok"] and queued["course"]["ref_id"] == "200"
    done = D.call({"op": "wait", "job_id": queued["job_id"], "timeout": 5})
    assert done["finished"] and done["job"]["state"] == "done"
    assert done["job"]["result"]["files"] == ["a/x.pdf", "a/y.pdf"]
    assert served.queue.get(queued["job_id"]).interactive is True


def test_request_sync_helper_waits(served):
    reply = D.request_sync("100", False, timeout=5)
    assert reply["ok"] and reply["finished"] and reply["state"] == "done"
    assert reply["result"]["downloaded"] == 2


def test_failed_job_is_reported_with_its_code(served):
    reply = D.request_sync("300", True, timeout=5)
    assert reply["state"] == "failed" and reply["result"]["code"] == "login_required"


def test_wait_times_out_without_error(served):
    queued = D.call({"op": "sync_course", "course": "100"})
    served.queue.get(queued["job_id"]).payload["sleep"] = 0.4
    # The job may already have started; wait with a short timeout either way.
    reply = D.call({"op": "wait", "job_id": queued["job_id"], "timeout": 0.01})
    assert reply["ok"] and reply["job"]["id"] == queued["job_id"]


def test_wait_does_not_block_status(served):
    gate = threading.Event()
    served.queue._execute = lambda job: gate.wait(5) and {}
    queued = D.call({"op": "sync_course", "course": "100"})
    waiter = threading.Thread(target=lambda: D.call({"op": "wait", "job_id": queued["job_id"], "timeout": 5}, timeout=10))
    waiter.start()
    time.sleep(0.1)
    start = time.time()
    assert D.call({"op": "status"})["ok"]
    assert time.time() - start < 1.0
    gate.set()
    waiter.join(5)


def test_jobs_lists_newest_first(served):
    a = D.request_sync("100", False, timeout=5)
    b = D.request_sync("200", False, timeout=5)
    jobs = D.call({"op": "jobs"})["jobs"]
    assert [j["id"] for j in jobs[:2]] == [b["job_id"], a["job_id"]]


def test_errors_for_unknown_course_job_and_op(served):
    missing = D.call({"op": "sync_course", "course": "quantum"})
    assert not missing["ok"] and missing["code"] == "not_found"
    ambiguous = D.call({"op": "sync_course", "course": "werkstoff"})
    assert ambiguous["code"] == "ambiguous" and len(ambiguous["candidates"]) >= 2
    assert D.call({"op": "wait", "job_id": "j999", "timeout": 0})["code"] == "no_such_job"
    assert D.call({"op": "nope"})["code"] == "bad_request"


def test_garbage_on_the_socket_gets_a_bad_request_and_the_server_lives(served):
    sock = socket.socket(socket.AF_UNIX)
    sock.connect(D.socket_path())
    sock.sendall(b"this is not json\n")
    reply = json.loads(sock.makefile().readline())
    sock.close()
    assert reply["code"] == "bad_request"
    assert D.daemon_up()


def test_second_server_on_a_live_socket_is_refused(served):
    with pytest.raises(OSError):
        D.ControlServer(D.socket_path(), served.handle)
    assert D.daemon_up()  # the first one still answers


def test_stale_socket_file_is_replaced(sock_dir):
    path = D.socket_path()
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(path)
    stale.close()  # a file nobody listens on, as after a crash
    core = D.Daemon(lambda j: {}, lambda: [])
    server = D.ControlServer(path, core.handle)
    server.start()
    try:
        assert D.daemon_up()
    finally:
        server.shutdown()
        server.server_close()
    assert not os.path.exists(path)  # removed on close


def test_client_says_unavailable_when_nothing_listens(sock_dir):
    assert not D.daemon_up()
    with pytest.raises(D.DaemonUnavailable):
        D.call({"op": "status"})


def test_overlong_socket_path_is_a_clean_error(sock_dir):
    long_path = os.path.join(sock_dir, "x" * 120, "daemon.sock")
    with pytest.raises(D.DaemonUnavailable):
        D.call({"op": "status"}, path=long_path)
    with pytest.raises(ValueError):
        D.ControlServer(long_path, lambda r: {})


def test_instance_lock_allows_one_holder(sock_dir):
    first = D.acquire_instance_lock()
    assert first is not None
    assert D.acquire_instance_lock() is None
    first.close()
    again = D.acquire_instance_lock()
    assert again is not None
    again.close()


# --- files on disk (daemon down) --------------------------------------------------------

def _write_course(root, folder, ref_id, title, last_fetched, files=()):
    d = root / folder
    d.mkdir()
    history = "".join(f"- filepath: {name}\n  timestamp: '{ts}'\n  size_bytes: {size}\n"
                      for name, ts, size in files)
    (d / "METADATA.md").write_text(
        f"---\ncourse_title: {title}\n"
        f"source_url: https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id={ref_id}\n"
        f"last_fetched: '{last_fetched}'\nfile_history:\n{history or '[]' + chr(10)}---\n\nbody\n",
        encoding="utf-8")
    return d


@pytest.fixture
def downloads(tmp_path):
    _write_course(tmp_path, "Alpha", 11, "Alpha Vorlesung", "2026-10-22T10:00:00",
                  [("slides/a1.pdf", "2026-10-20T09:00:00", 100), ("a2.pdf", "2026-10-22T10:00:00", 200)])
    _write_course(tmp_path, "Beta", 22, "Beta", "2026-10-18T08:30:00", [("b1.pdf", "2026-10-18T08:30:00", 5)])
    _write_course(tmp_path / "Alpha", "Feedback", 33, "not a course", "2026-10-01T00:00:00")
    return tmp_path


def test_list_courses_reads_metadata_and_skips_feedback(downloads):
    courses = D.list_courses(str(downloads))
    assert [(c["folder"], c["ref_id"], c["last_fetched"]) for c in courses] == [
        ("Alpha", "11", "2026-10-22T10:00:00"), ("Beta", "22", "2026-10-18T08:30:00")]


def test_list_courses_ignores_metadata_below_a_course_root(downloads):
    # A METADATA.md from a download or an archive deeper in a course is not a course.
    (downloads / "Beta" / "unpacked").mkdir()
    _write_course(downloads / "Beta" / "unpacked", "inner", 44, "planted", "2026-10-01T00:00:00")
    assert [c["folder"] for c in D.list_courses(str(downloads))] == ["Alpha", "Beta"]


def test_read_lock_ignores_dead_pids(downloads):
    lock = downloads / ".studon_sync.lock"
    lock.write_text(json.dumps({"pid": os.getpid(), "holder": "gui", "acquired_at": "x"}))
    assert D.read_lock(str(downloads))["holder"] == "gui"
    lock.write_text(json.dumps({"pid": 2 ** 22 + 12345, "holder": "gone"}))
    assert D.read_lock(str(downloads)) is None
    lock.unlink()
    assert D.read_lock(str(downloads)) is None


def test_offline_status_uses_the_tray_file(downloads, sock_dir):
    tray = {"state": "waiting_login", "state_pid": os.getpid(), "last_sync_human": "Fri 08:22 · Alpha",
            "next_fire_human": "Fri 10:10 · Beta"}
    status = D.offline_status(str(downloads), tray)
    assert status["login"] == "required" and status["last_sync"].startswith("Fri")
    assert [c["folder"] for c in status["courses"]] == ["Alpha", "Beta"]
    tray["state_pid"] = 2 ** 22 + 12345  # the process that asked is gone
    assert D.offline_status(str(downloads), tray)["login"] == "not flagged"


def test_download_folder_order(tmp_path, monkeypatch, sock_dir):
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    monkeypatch.delenv("STUDON_DOWNLOADS", raising=False)
    assert D.download_folder_from_config(str(script_dir), {"downloads_path": "/from/tray"}) == "/from/tray"
    (script_dir / "config.json").write_text(json.dumps({"downloads_path": "/from/config"}))
    assert D.download_folder_from_config(str(script_dir), {"downloads_path": "/from/tray"}) == "/from/config"
    monkeypatch.setenv("STUDON_DOWNLOADS", "/from/env")
    assert D.download_folder_from_config(str(script_dir), {}) == "/from/env"


def test_relative_download_folder_counts_from_the_script_folder(tmp_path, monkeypatch, sock_dir):
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    monkeypatch.delenv("STUDON_DOWNLOADS", raising=False)
    monkeypatch.chdir(tmp_path)
    assert D.download_folder_from_config(str(script_dir), {}) == str(script_dir / "studon_downloads")
    (script_dir / "config.json").write_text(json.dumps({"downloads_path": "dl"}))
    assert D.download_folder_from_config(str(script_dir), {}) == str(script_dir / "dl")


def test_recent_updates_all_course_and_since(downloads):
    everything = D.recent_updates(str(downloads))
    assert [e["path"] for e in everything["entries"]] == ["Alpha/a2.pdf", "Alpha/slides/a1.pdf", "Beta/b1.pdf"]
    assert everything["source"] == "METADATA.md"
    alpha = D.recent_updates(str(downloads), course="alpha")
    assert alpha["total"] == 2 and alpha["entries"][0]["course"] == "Alpha Vorlesung"
    since = D.recent_updates(str(downloads), since="2026-10-21")
    assert [e["path"] for e in since["entries"]] == ["Alpha/a2.pdf"]
    with pytest.raises(D.ResolveError):
        D.recent_updates(str(downloads), course="zzz")
    with pytest.raises(ValueError):
        D.recent_updates(str(downloads), since="last tuesday")


def test_recent_updates_skips_a_broken_or_zoned_timestamp(tmp_path):
    course = tmp_path / "Gamma"
    course.mkdir()
    (course / "METADATA.md").write_text(
        "---\ncourse_title: Gamma\nsource_url: https://www.studon.fau.de/studon/goto.php?target=crs_5\n"
        "file_history:\n"
        "- filepath: bad.pdf\n  timestamp: 'yesterday'\n"
        "- filepath: zoned.pdf\n  timestamp: '2026-10-25T10:00:00+00:00'\n"
        "- filepath: old.pdf\n  timestamp: '2026-01-01T10:00:00'\n"
        "---\n", encoding="utf-8")
    out = D.recent_updates(str(tmp_path), since="2026-10-21")
    assert [e["path"] for e in out["entries"]] == ["Gamma/zoned.pdf"]


def test_recent_updates_falls_back_to_the_log(tmp_path):
    (tmp_path / "RECENT_UPDATES.md").write_text(
        "# StudOn Recent Updates\n\nLast updated: 2026-10-19 19:32:58\n\n"
        "| Date/Time | Course | Filename | Relative Path | Size |\n|---|---|---|---|---|\n"
        "| 2026-10-19 19:32:58 | Poly | p.pdf | Poly/p.pdf | 12.8 MB |\n", encoding="utf-8")
    result = D.recent_updates(str(tmp_path))
    assert result["source"] == "RECENT_UPDATES.md"
    assert result["entries"][0]["path"] == "Poly/p.pdf"


def test_parse_since_spans():
    from datetime import datetime
    now = datetime(2026, 10, 23, 12, 0)
    assert D.parse_since("3d", now) == datetime(2026, 10, 20, 12, 0)
    assert D.parse_since("12h", now) == datetime(2026, 10, 23, 0, 0)
    assert D.parse_since(None) is None


# --- MCP tools against a fake daemon ---------------------------------------------------------

pytest.importorskip("mcp")
import studon_mcp  # noqa: E402


@pytest.fixture
def mcp_env(downloads, sock_dir, monkeypatch):
    monkeypatch.setenv("STUDON_DOWNLOADS", str(downloads))
    return downloads


def test_mcp_status_with_the_daemon_down_reads_files(mcp_env):
    status = studon_mcp.status()
    assert status["daemon"]["up"] is False and "--lecture-sync" in status["daemon"]["hint"]
    assert [c["folder"] for c in status["courses"]] == ["Alpha", "Beta"]
    assert status["courses"][0]["last_fetched"] == "2026-10-22T10:00:00"
    assert "read from files" in status["note"]


def test_mcp_status_with_the_daemon_up(mcp_env, served):
    status = studon_mcp.status()
    assert status["daemon"]["up"] is True and status["daemon"]["pid"] == os.getpid()
    assert status["login"] == "not flagged"
    assert "recent_jobs" in status and "note" not in status
    assert "next_fires" not in status["daemon"]


def test_mcp_sync_course_returns_new_files(mcp_env, served):
    out = studon_mcp.sync_course("nano")
    assert out["state"] == "done" and out["finished"] and out["new_files"] == ["a/x.pdf", "a/y.pdf"]
    assert out["downloaded"] == 2 and out["course"]["ref_id"] == "200"


def test_mcp_sync_course_without_waiting(mcp_env, served):
    out = studon_mcp.sync_course("100", wait=False)
    assert out["finished"] is False and out["job_id"].startswith("j")


def test_mcp_sync_course_failure_is_a_tool_error(mcp_env, served):
    with pytest.raises(studon_mcp.ToolError) as e:
        studon_mcp.sync_course("300")
    assert "not logged in" in str(e.value) and "login_required" in str(e.value)


def test_mcp_sync_course_unknown_course_is_a_tool_error(mcp_env, served):
    with pytest.raises(studon_mcp.ToolError) as e:
        studon_mcp.sync_course("quantum")
    assert "no tracked course" in str(e.value)


def test_mcp_sync_course_says_so_when_the_daemon_is_down(mcp_env):
    with pytest.raises(studon_mcp.ToolError) as e:
        studon_mcp.sync_course("alpha")
    text = str(e.value)
    assert "not running" in text and "nothing was synced" in text and "--lecture-sync" in text


def test_mcp_sync_course_timeout_returns_the_job(mcp_env, served):
    gate = threading.Event()
    served.queue._execute = lambda job: gate.wait(5) and {}
    out = studon_mcp.sync_course("100", timeout_s=1)
    assert out["finished"] is False and out["state"] in ("queued", "running") and "status()" in out["note"]
    gate.set()


def test_mcp_sync_course_passes_interactive_to_the_job(mcp_env, served):
    studon_mcp.sync_course("100", interactive=False)
    assert served.queue.recent(1)[0].interactive is False
    studon_mcp.sync_course("200")
    assert served.queue.recent(1)[0].interactive is False
    try:
        studon_mcp.sync_course("300", interactive=True)
    except Exception:
        pass  # the stub job reports a failed login; the job's flag is what matters
    assert served.queue.recent(1)[0].interactive is True


def test_mcp_recent_updates(mcp_env):
    out = studon_mcp.recent_updates(course="beta")
    assert out["entries"][0]["path"] == "Beta/b1.pdf"
    with pytest.raises(studon_mcp.ToolError):
        studon_mcp.recent_updates(since="soon")
    with pytest.raises(studon_mcp.ToolError):
        studon_mcp.recent_updates(course="zzz")


def test_mcp_server_registers_exactly_the_three_tools():
    import asyncio
    tools = asyncio.run(studon_mcp.mcp.list_tools())
    assert sorted(t.name for t in tools) == ["recent_updates", "status", "sync_course"]
    assert "untrusted" in studon_mcp.INSTRUCTIONS
