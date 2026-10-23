"""End-to-end smoke test: the real daemon (run_daemon) and the real MCP server (studon_mcp.py,
over stdio, through the mcp client), with only the network calls replaced.

The daemon runs in a subprocess with its own state directory, socket and download folder
under /tmp, no tray and no schedule, so it cannot touch the live daemon, the live tray or
the real course folder. `can_access_studon` and `_lecture_fetch_one` are stubbed: the job
queue, the worker, the sync lock, the socket protocol and the MCP tools are the real code.
"""
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

RUNNER = r"""
import os, sys
sys.path.insert(0, %(here)r)
import studon_client as sc
sc.DOWNLOAD_FOLDER = os.environ["STUDON_DOWNLOADS"]
sc.SYNC_LOCK_PATH = os.path.join(sc.DOWNLOAD_FOLDER, ".studon_sync.lock")
sc.check_platform_compatibility = lambda: None
sc.can_access_studon = lambda: os.path.exists(os.path.join(sc.DOWNLOAD_FOLDER, "LOGGED_IN"))

def fake_fetch(course):
    assert os.path.exists(sc.SYNC_LOCK_PATH), "the job must hold the sync lock"
    path = os.path.join(course.course_folder, "new_slides.pdf")
    open(path, "w").write("pdf")
    return 1, 0, [path]

sc._lecture_fetch_one = fake_fetch
sc.run_daemon()
"""


def make_course(root, name, ref_id):
    folder = os.path.join(root, name)
    os.makedirs(folder)
    with open(os.path.join(folder, "METADATA.md"), "w", encoding="utf-8") as fh:
        fh.write(f"---\ncourse_title: {name}\n"
                 f"source_url: https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id={ref_id}\n"
                 "last_fetched: '2026-10-22T10:00:00'\nfile_history:\n- filepath: old.pdf\n"
                 "  timestamp: '2026-10-20T09:00:00'\n  size_bytes: 10\ntimetable_titles: []\n---\n")


@pytest.fixture
def stack():
    base = tempfile.mkdtemp(prefix="studon-t-", dir="/tmp")
    downloads = os.path.join(base, "dl")
    state = os.path.join(base, "st")
    os.makedirs(downloads)
    make_course(downloads, "Mikro- und Nanostrukturforschung", 200)
    make_course(downloads, "Werkstoffsimulation", 400)
    env = {**os.environ, "STUDON_STATE_DIR": state, "STUDON_DOWNLOADS": downloads,
           "STUDON_DAEMON_NO_TRAY": "1", "STUDON_DAEMON_NO_SCHEDULE": "1"}
    env.pop("STUDON_DAEMON_SOCKET", None)
    daemon = subprocess.Popen([sys.executable, "-c", RUNNER % {"here": HERE}], env=env, cwd=base,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    sock = os.path.join(state, "daemon.sock")
    deadline = time.time() + 20
    while not os.path.exists(sock) and time.time() < deadline and daemon.poll() is None:
        time.sleep(0.1)
    assert os.path.exists(sock), f"daemon did not start: {daemon.stdout.read().decode() if daemon.poll() is not None else ''}"
    yield {"env": env, "downloads": downloads, "state": state, "sock": sock, "daemon": daemon}
    if daemon.poll() is None:
        daemon.send_signal(signal.SIGTERM)
        try:
            daemon.wait(10)
        except subprocess.TimeoutExpired:
            daemon.kill()
    shutil.rmtree(base, ignore_errors=True)


async def _call_tools(env, calls):
    params = StdioServerParameters(command=sys.executable, args=[os.path.join(HERE, "studon_mcp.py")], env=env)
    out = []
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            out.append(sorted(t.name for t in tools.tools))
            for name, args in calls:
                result = await session.call_tool(name, args)
                text = result.content[0].text if result.content else ""
                out.append((result.isError, text))
    return out


def _json(text):
    return json.loads(text)


def test_mcp_tools_against_the_real_daemon(stack):
    env, downloads = stack["env"], stack["downloads"]
    # Logged out, not interactive: the job fails fast and no login page opens.
    out = asyncio.run(_call_tools(env, [
        ("status", {}),
        ("sync_course", {"course": "nano", "interactive": False}),
    ]))
    assert out[0] == ["recent_updates", "status", "sync_course"]
    status = _json(out[1][1])
    assert status["daemon"]["up"] is True and status["daemon"]["state"] == "idle"
    assert [c["folder"] for c in status["courses"]] == ["Mikro- und Nanostrukturforschung", "Werkstoffsimulation"]
    assert out[2][0] is True and "login_required" in out[2][1]
    assert not os.path.exists(os.path.join(downloads, ".studon_sync.lock"))

    # Log in (the stub reads a marker file): the same request now downloads the stubbed file.
    open(os.path.join(downloads, "LOGGED_IN"), "w").close()
    out = asyncio.run(_call_tools(env, [
        ("sync_course", {"course": "Werkstoffsim"}),
        ("sync_course", {"course": "quantum"}),
        ("recent_updates", {}),
        ("recent_updates", {"course": "nano"}),
        ("recent_updates", {"since": "2999-01-01"}),
        ("status", {}),
    ]))
    synced = _json(out[1][1])
    assert out[1][0] is False and synced["state"] == "done" and synced["new_files"] == ["Werkstoffsimulation/new_slides.pdf"]
    assert os.path.exists(os.path.join(downloads, "Werkstoffsimulation", "new_slides.pdf"))
    assert out[2][0] is True and "no tracked course" in out[2][1]
    assert sorted(e["path"] for e in _json(out[3][1])["entries"]) == [
        "Mikro- und Nanostrukturforschung/old.pdf", "Werkstoffsimulation/old.pdf"]
    assert [e["path"] for e in _json(out[4][1])["entries"]] == ["Mikro- und Nanostrukturforschung/old.pdf"]
    assert _json(out[5][1])["entries"] == []
    after = _json(out[6][1])
    assert [j["state"] for j in after["recent_jobs"]] == ["done", "failed"]  # newest first
    assert not os.path.exists(os.path.join(downloads, ".studon_sync.lock"))


def test_second_daemon_exits_and_the_first_keeps_answering(stack):
    second = subprocess.run([sys.executable, "-c", RUNNER % {"here": HERE}], env=stack["env"],
                            cwd=os.path.dirname(stack["downloads"]), capture_output=True, text=True, timeout=30)
    assert second.returncode == 0 and "already running" in second.stdout
    sys.path.insert(0, HERE)
    import studon_daemon as D
    assert D.daemon_up(stack["sock"])


def test_daemon_removes_its_socket_on_sigterm(stack):
    stack["daemon"].send_signal(signal.SIGTERM)
    assert stack["daemon"].wait(15) == 0
    assert not os.path.exists(stack["sock"])


def test_tools_still_work_when_the_daemon_is_gone(stack):
    stack["daemon"].send_signal(signal.SIGTERM)
    stack["daemon"].wait(15)
    out = asyncio.run(_call_tools(stack["env"], [("status", {}), ("sync_course", {"course": "nano"})]))
    status = _json(out[1][1])
    assert status["daemon"]["up"] is False and len(status["courses"]) == 2
    assert out[2][0] is True and "not running" in out[2][1]
