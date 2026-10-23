"""Tests for the daemon wiring inside studon_client.py: jobs, the daily pass, lecture
fires, CLI forwarding, cron lines and the advertise record. No network, no Firefox."""
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import studon_client as s  # noqa: E402
import studon_daemon as D  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Download folder, lock and state directory all under tmp; tray status redirected."""
    state = tempfile.mkdtemp(prefix="studon-t-", dir="/tmp")
    monkeypatch.setenv("STUDON_STATE_DIR", state)
    monkeypatch.setattr(s, "DOWNLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(s, "SYNC_LOCK_PATH", str(tmp_path / ".studon_sync.lock"))
    monkeypatch.setattr(s, "_TRAY_STATE_DIR", state)
    monkeypatch.setattr(s, "_TRAY_STATUS_PATH", os.path.join(state, "tray_status.json"))
    yield tmp_path
    shutil.rmtree(state, ignore_errors=True)


def make_course(root, name="Alpha", ref_id="11"):
    folder = root / name
    folder.mkdir()
    (folder / "METADATA.md").write_text(
        f"---\ncourse_title: {name} Vorlesung\n"
        f"source_url: https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id={ref_id}\n"
        f"last_fetched: '2026-10-22T10:00:00'\nfile_history: []\ntimetable_titles: []\n---\n", encoding="utf-8")
    return folder


def course_job(folder, interactive=False):
    course = {"ref_id": "11", "folder": folder.name, "title": f"{folder.name} Vorlesung", "path": str(folder),
              "source_url": "https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id=11"}
    return D.Job("j1", "course", course=course, interactive=interactive)


# --- the courses the daemon offers ----------------------------------------------

def test_daemon_courses_lists_tracked_courses(env):
    make_course(env, "Alpha", "11")
    make_course(env, "Beta", "22")
    courses = s._daemon_courses()
    assert sorted((c["folder"], c["ref_id"], c["title"]) for c in courses) == [
        ("Alpha", "11", "Alpha Vorlesung"), ("Beta", "22", "Beta Vorlesung")]
    assert D.resolve_course("beta", courses)["ref_id"] == "22"


# --- course jobs ---------------------------------------------------------------------

def test_course_job_not_interactive_does_not_open_a_browser(env, monkeypatch):
    folder = make_course(env)
    opened = []
    monkeypatch.setattr(s, "can_access_studon", lambda: False)
    monkeypatch.setattr(s, "_open_url_in_browser", lambda url, *a: opened.append(url))
    result = s._job_course(course_job(folder, interactive=False))
    assert result["state"] == "failed" and result["code"] == "login_required"
    assert "interactive=true" in result["message"] and opened == []
    assert not (env / ".studon_sync.lock").exists()


def test_course_job_interactive_opens_the_login_page_for_this_job_only(env, monkeypatch):
    folder = make_course(env)
    opened, polls = [], []
    logged_in = {"yes": False}
    monkeypatch.setattr(s, "can_access_studon", lambda: logged_in["yes"])
    monkeypatch.setattr(s, "_open_url_in_browser", lambda url, *a: opened.append(url) or True)

    def poll(check, seconds, interval=5.0):
        polls.append(seconds)
        logged_in["yes"] = True  # the user logs in
        return True

    monkeypatch.setattr(s, "_poll_until_login", poll)
    monkeypatch.setattr(s, "_dismiss_login_prompt", lambda: None)
    monkeypatch.setattr(s, "_lecture_fetch_one", lambda course: (1, 0, [str(folder / "x.pdf")]))
    result = s._job_course(course_job(folder, interactive=True))
    assert len(opened) == 1 and "ref_id=11" in opened[0]
    assert polls == [s.DAEMON_INTERACTIVE_LOGIN_WAIT_SECONDS]
    assert result["downloaded"] == 1 and result["files"] == ["Alpha/x.pdf"]
    assert "state" not in result  # a plain success


def test_course_job_interactive_gives_up_after_the_login_window(env, monkeypatch):
    folder = make_course(env)
    monkeypatch.setattr(s, "can_access_studon", lambda: False)
    monkeypatch.setattr(s, "_open_url_in_browser", lambda url, *a: True)
    monkeypatch.setattr(s, "_poll_until_login", lambda *a, **k: False)
    result = s._job_course(course_job(folder, interactive=True))
    assert result["state"] == "failed" and result["code"] == "login_required"


def test_course_job_fetches_under_the_lock_and_releases_it(env, monkeypatch):
    folder = make_course(env)
    seen = {}

    def fetch(course):
        seen["lock"] = json.loads((env / ".studon_sync.lock").read_text())
        seen["course"] = course
        return 2, 1, [str(folder / "a" / "b.pdf"), str(folder / "c.pdf")]

    monkeypatch.setattr(s, "can_access_studon", lambda: True)
    monkeypatch.setattr(s, "_lecture_fetch_one", fetch)
    result = s._job_course(course_job(folder))
    assert seen["lock"]["holder"] == "daemon:Alpha" and seen["lock"]["pid"] == os.getpid()
    assert seen["course"].course_folder == str(folder)  # the course folder, not a new subfolder
    assert result["downloaded"] == 2 and result["extracted"] == 1
    assert result["files"] == ["Alpha/a/b.pdf", "Alpha/c.pdf"]
    assert not (env / ".studon_sync.lock").exists()


def test_course_job_releases_the_lock_when_the_fetch_fails(env, monkeypatch):
    folder = make_course(env)
    monkeypatch.setattr(s, "can_access_studon", lambda: True)

    def fail(course):
        raise s.StudOnError("Session expired")

    monkeypatch.setattr(s, "_lecture_fetch_one", fail)
    result = s._job_course(course_job(folder))
    assert result["state"] == "failed" and result["code"] == "login_required"
    assert not (env / ".studon_sync.lock").exists()

    def crash(course):
        raise RuntimeError("bug")

    monkeypatch.setattr(s, "_lecture_fetch_one", crash)
    with pytest.raises(RuntimeError):
        s._job_course(course_job(folder))
    assert not (env / ".studon_sync.lock").exists()  # the daemon's pid stays alive, so a leak would stick


def test_course_job_reports_a_busy_lock(env, monkeypatch):
    folder = make_course(env)
    (env / ".studon_sync.lock").write_text(json.dumps({"pid": os.getppid(), "holder": "gui"}))
    monkeypatch.setattr(s, "can_access_studon", lambda: True)
    monkeypatch.setattr(s, "DAEMON_AGENT_LOCK_WAIT_SECONDS", 0)
    monkeypatch.setattr(s, "_lecture_fetch_one", lambda c: pytest.fail("must not fetch"))
    result = s._job_course(course_job(folder))
    assert result["state"] == "failed" and result["code"] == "busy" and "gui" in result["message"]


# --- lecture jobs and fires ----------------------------------------------------------------

def tracked(folder):
    return s.TrackedCourse(metadata_path=str(folder / "METADATA.md"), course_folder=str(folder),
                           course_title="Alpha Vorlesung",
                           source_url="https://www.studon.fau.de/studon/ilias.php?ref_id=11", timetable_titles=[])


def test_lecture_job_fetches_marks_the_window_and_skips_the_second_time(env, monkeypatch):
    folder = make_course(env)
    start = datetime(2026, 10, 23, 10, 15)
    calls = []
    monkeypatch.setattr(s, "_lecture_fetch_one", lambda c: calls.append(c) or (0, 0, []))
    monkeypatch.setattr(s, "_wait_for_syncthing_ready", lambda *a, **k: True)
    job = D.Job("j1", "lecture", payload={"course": tracked(folder), "lecture_start": start})
    first = s._job_lecture(job)
    assert "state" not in first and len(calls) == 1
    marker = json.loads((env / ".lecture_sync_state.json").read_text())
    assert list(marker) == ["Alpha|2026-10-23|10:15"]
    second = s._job_lecture(job)  # the -5m / start / +5m fires share one window
    assert second["state"] == "skipped" and second["code"] == "fleet" and len(calls) == 1
    assert not (env / ".studon_sync.lock").exists()


def test_lecture_job_skips_when_the_lock_is_busy_and_does_not_mark(env, monkeypatch):
    folder = make_course(env)
    (env / ".studon_sync.lock").write_text(json.dumps({"pid": os.getppid(), "holder": "gui"}))
    monkeypatch.setattr(s, "_lecture_fetch_one", lambda c: pytest.fail("must not fetch"))
    job = D.Job("j1", "lecture", payload={"course": tracked(folder), "lecture_start": datetime(2026, 10, 23, 10, 15)})
    assert s._job_lecture(job)["state"] == "skipped"
    assert not (env / ".lecture_sync_state.json").exists()


def test_lecture_job_does_not_mark_the_window_when_the_fetch_fails(env, monkeypatch):
    folder = make_course(env)

    def fail(course):
        raise s.StudOnError("down")

    monkeypatch.setattr(s, "_lecture_fetch_one", fail)
    job = D.Job("j1", "lecture", payload={"course": tracked(folder), "lecture_start": datetime(2026, 10, 23, 10, 15)})
    assert s._job_lecture(job)["state"] == "failed"
    assert not (env / ".lecture_sync_state.json").exists()
    assert not (env / ".studon_sync.lock").exists()


class FakeCore:
    """Just the queue part of studon_daemon.Daemon, with no worker thread."""

    def __init__(self):
        self.queue = D.JobQueue(lambda job: {})


def lecture_entry(start="10:15 bis 11:45", day="Fr., 23.10.2026"):
    return s.ResolvedLecture(entry={"time": start, "day": day, "title": "Alpha"}, status="mapped", course=None)


def test_lecture_fire_queues_a_job_for_the_window(env, monkeypatch):
    folder = make_course(env)
    lecture = lecture_entry()
    lecture.course = tracked(folder)
    monkeypatch.setattr(s, "_wait_for_syncthing_ready", lambda *a, **k: True)
    monkeypatch.setattr(s, "can_access_studon", lambda: True)
    core = FakeCore()
    fire = datetime(2026, 10, 23, 10, 10)  # start - 5 min
    s._lecture_fire(core, fire, lecture, tray_wait_seconds=0)
    job = core.queue.recent(1)[0]
    assert job.kind == "lecture" and job.payload["lecture_start"] == datetime(2026, 10, 23, 10, 15)
    assert job.course["folder"] == "Alpha"


def test_lecture_fire_skips_a_window_a_sibling_already_serviced(env, monkeypatch):
    folder = make_course(env)
    lecture = lecture_entry()
    lecture.course = tracked(folder)
    monkeypatch.setattr(s, "_wait_for_syncthing_ready", lambda *a, **k: True)
    s._mark_lecture_synced(lecture.course, datetime(2026, 10, 23, 10, 15))
    monkeypatch.setattr(s, "can_access_studon", lambda: pytest.fail("no login check needed"))
    core = FakeCore()
    s._lecture_fire(core, datetime(2026, 10, 23, 10, 15), lecture, tray_wait_seconds=0)
    assert core.queue.recent(5) == []


def test_lecture_fire_logged_out_waits_in_the_scheduler_not_the_worker(env, monkeypatch):
    folder = make_course(env)
    lecture = lecture_entry()
    lecture.course = tracked(folder)
    monkeypatch.setattr(s, "_wait_for_syncthing_ready", lambda *a, **k: True)
    monkeypatch.setattr(s, "can_access_studon", lambda: False)
    notified, opened = [], []
    monkeypatch.setattr(s, "_notify_login_required", lambda url, attempt_key: notified.append(attempt_key))
    monkeypatch.setattr(s, "_open_url_in_browser", lambda *a: opened.append(a))
    monkeypatch.setattr(s, "_wait_for_login_via_tray", lambda *a, **k: False)
    monkeypatch.setattr(s, "_poll_until_login", lambda *a, **k: False)
    core = FakeCore()
    s._lecture_fire(core, datetime(2026, 10, 23, 10, 10), lecture, tray_wait_seconds=1)
    assert core.queue.recent(5) == [] and len(notified) == 1
    assert opened == []  # timers never open the login page


# --- the daily pass -------------------------------------------------------------------------------

def quiet_daily(monkeypatch, *, login=True, fleet=False, updated_today=False):
    monkeypatch.setattr(s, "can_access_studon", lambda: login)
    monkeypatch.setattr(s, "_fleet_synced_today", lambda *a, **k: fleet)
    monkeypatch.setattr(s, "load_state", lambda: s.UpdateState(
        last_update=datetime.now() if updated_today else None, last_success=True))
    monkeypatch.setattr(s, "_notify_login_required", lambda *a, **k: None)
    monkeypatch.setattr(s, "_dismiss_login_prompt", lambda: None)
    monkeypatch.setattr(s, "_get_first_course_url", lambda: "https://studon.fau.de/x")


def test_daily_pass_queues_one_job_when_logged_in(env, monkeypatch):
    quiet_daily(monkeypatch)
    core, daily = FakeCore(), s._DailyPass(retry_seconds=300)
    daily.tick(core, datetime.now())
    daily.tick(core, datetime.now())  # the first job is still queued: no second one
    jobs = core.queue.recent(5)
    assert [j.kind for j in jobs] == ["daily"]


def test_daily_pass_waits_for_the_login_without_blocking_and_retries_later(env, monkeypatch):
    quiet_daily(monkeypatch, login=False)
    notified = []
    monkeypatch.setattr(s, "_notify_login_required", lambda url, attempt_key: notified.append(attempt_key))
    core, daily = FakeCore(), s._DailyPass(retry_seconds=300)
    daily.tick(core, datetime.now())
    daily.tick(core, datetime.now())  # inside the retry delay: nothing happens
    assert core.queue.recent(5) == []
    assert notified == [f"daily:{date.today().isoformat()}"]
    assert s._read_tray_status()["state"] == "waiting_login"
    assert daily.next_attempt > 0


def test_daily_pass_skips_when_another_host_synced_today(env, monkeypatch):
    quiet_daily(monkeypatch, updated_today=True)
    core, daily = FakeCore(), s._DailyPass(300)
    daily.tick(core, datetime.now())
    assert core.queue.recent(5) == [] and daily.done_date == date.today()
    assert s._daily_done_today()  # recorded, so the next tick does not look again


def test_daily_pass_honours_the_fleet_guard_after_login(env, monkeypatch):
    quiet_daily(monkeypatch, fleet=True)
    core, daily = FakeCore(), s._DailyPass(300)
    daily.tick(core, datetime.now())
    assert core.queue.recent(5) == [] and daily.done_date == date.today()


def test_daily_pass_runs_once_per_day_on_a_quiet_day(env, monkeypatch):
    """RECENT_UPDATES.md does not move when nothing was downloaded; the per-host record does."""
    quiet_daily(monkeypatch)
    core, daily = FakeCore(), s._DailyPass(300)
    daily.tick(core, datetime.now())
    job = core.queue.recent(1)[0]
    job.state, job.result = D.DONE, {"message": "x"}
    daily.tick(core, datetime.now())
    assert daily.done_date == date.today() and s._daily_done_today()
    daily.tick(core, datetime.now())
    assert len(core.queue.recent(5)) == 1
    # A restart on the same day: the record stops a second pass.
    again = s._DailyPass(300)
    again.tick(core, datetime.now())
    assert len(core.queue.recent(5)) == 1


def test_daily_pass_retries_a_busy_job_after_the_interval(env, monkeypatch):
    quiet_daily(monkeypatch)
    core, daily = FakeCore(), s._DailyPass(retry_seconds=300)
    daily.tick(core, datetime.now())
    job = core.queue.recent(1)[0]
    job.state, job.result = D.FAILED, {"code": "busy"}
    daily.tick(core, datetime.now())
    assert daily.done_date is None and daily.job_id is None
    assert 250 < daily.next_attempt - __import__("time").time() <= 300
    daily.tick(core, datetime.now())
    assert len(core.queue.recent(5)) == 1  # not before the delay is over


def test_daily_pass_retries_a_login_failure_sooner(env, monkeypatch):
    quiet_daily(monkeypatch)
    core, daily = FakeCore(), s._DailyPass(retry_seconds=900)
    daily.tick(core, datetime.now())
    job = core.queue.recent(1)[0]
    job.state, job.result = D.FAILED, {"code": "login_required"}
    daily.tick(core, datetime.now())
    assert daily.next_attempt - __import__("time").time() <= 120


def test_daily_pass_on_a_new_day_waits_until_six(env, monkeypatch):
    quiet_daily(monkeypatch)
    core, daily = FakeCore(), s._DailyPass(300)
    daily.boot_date = date.today() - timedelta(days=1)
    daily.tick(core, datetime.combine(date.today(), datetime.min.time()) + timedelta(hours=3))
    assert core.queue.recent(5) == []
    daily.tick(core, datetime.combine(date.today(), datetime.min.time()) + timedelta(hours=6, minutes=1))
    assert len(core.queue.recent(5)) == 1


def test_daily_job_runs_update_all_under_the_lock(env, monkeypatch):
    seen = {}
    monkeypatch.setattr(s, "load_state", lambda: s.UpdateState(last_update=None, last_success=False))

    def update_all():
        seen["lock"] = json.loads((env / ".studon_sync.lock").read_text())["holder"]
        return True, 3, 1, False, [str(env / "A" / "f.pdf")]

    monkeypatch.setattr(s, "update_all_courses", update_all)
    monkeypatch.setattr(s, "check_and_process_feedback", lambda: (0, 0, []))
    monkeypatch.setattr(s, "_send_desktop_notification", lambda *a, **k: None)
    result = s._job_daily(D.Job("j1", "daily"))
    assert seen["lock"] == "daily-sync" and result["downloaded"] == 3 and result["files"] == ["A/f.pdf"]
    assert not (env / ".studon_sync.lock").exists()


def test_daily_job_fails_fast_on_a_busy_lock(env, monkeypatch):
    (env / ".studon_sync.lock").write_text(json.dumps({"pid": os.getppid(), "holder": "gui"}))
    monkeypatch.setattr(s, "update_all_courses", lambda: pytest.fail("must not run"))
    result = s._job_daily(D.Job("j1", "daily"))
    assert result["state"] == "failed" and result["code"] == "busy"


def test_daily_job_session_expiry_is_a_login_failure(env, monkeypatch):
    monkeypatch.setattr(s, "load_state", lambda: s.UpdateState(last_update=None, last_success=False))
    monkeypatch.setattr(s, "update_all_courses", lambda: (False, 0, 0, True, []))
    result = s._job_daily(D.Job("j1", "daily"))
    assert result["state"] == "failed" and result["code"] == "login_required"


def test_daily_job_stops_when_a_sibling_finished_while_it_waited(env, monkeypatch):
    monkeypatch.setattr(s, "load_state", lambda: s.UpdateState(last_update=datetime.now(), last_success=True))
    monkeypatch.setattr(s, "update_all_courses", lambda: pytest.fail("must not run"))
    result = s._job_daily(D.Job("j1", "daily"))
    assert result["state"] == "done" and result["code"] == "fleet"


# --- CLI forwarding ----------------------------------------------------------------------------------

def test_forward_returns_false_when_no_daemon_answers(env, monkeypatch, capsys):
    monkeypatch.setattr(D, "daemon_up", lambda *a: False)
    assert s._forward_to_daemon("11") is False
    assert capsys.readouterr().out == ""


def test_forward_falls_back_for_a_course_the_daemon_does_not_track(env, monkeypatch):
    monkeypatch.setattr(D, "daemon_up", lambda *a: True)
    monkeypatch.setattr(D, "request_sync", lambda *a, **k: {"ok": False, "code": "not_found", "error": "x"})
    assert s._forward_to_daemon("11") is False


def test_forward_prints_the_result_of_a_finished_job(env, monkeypatch, capsys):
    monkeypatch.setattr(D, "daemon_up", lambda *a: True)
    asked = {}

    def request_sync(course, interactive, timeout):
        asked.update(course=course, interactive=interactive, timeout=timeout)
        return {"ok": True, "finished": True, "state": "done", "job_id": "j7",
                "course": {"title": "Alpha"}, "result": {"downloaded": 2, "extracted": 0, "files": ["Alpha/a.pdf"]}}

    monkeypatch.setattr(D, "request_sync", request_sync)
    monkeypatch.delenv("STUDON_NO_BROWSER", raising=False)
    assert s._forward_to_daemon("11") is True
    out = capsys.readouterr().out
    assert "Downloaded 2 new file(s)" in out and "Alpha/a.pdf" in out and "job j7" in out
    assert asked == {"course": "11", "interactive": True, "timeout": s.FORWARD_WAIT_SECONDS}
    monkeypatch.setenv("STUDON_NO_BROWSER", "1")
    s._forward_to_daemon("11")
    assert asked["interactive"] is False


def test_forward_prints_failures_and_skips(env, monkeypatch, capsys):
    monkeypatch.setattr(D, "daemon_up", lambda *a: True)
    monkeypatch.setattr(D, "request_sync", lambda *a, **k: {
        "ok": True, "finished": True, "state": "failed", "job_id": "j1", "course": {"title": "A"},
        "result": {"message": "Firefox is not logged into StudOn."}})
    assert s._forward_to_daemon("11") is True
    assert "❌ Firefox is not logged into StudOn." in capsys.readouterr().out
    monkeypatch.setattr(D, "request_sync", lambda *a, **k: {
        "ok": False, "code": "ambiguous", "error": "'x' matches 2 courses: a; b"})
    assert s._forward_to_daemon("x") is True  # handled: the caller must not guess a course
    assert "matches 2 courses" in capsys.readouterr().out


def test_fetch_forwards_tracked_courses_and_runs_the_rest_in_process(env, monkeypatch):
    forwarded, probed = [], []
    monkeypatch.setattr(s, "_tracked_ref_ids", lambda: {"11": "/dl/Alpha"})
    monkeypatch.setattr(s, "_forward_to_daemon", lambda ref, *a, **k: forwarded.append(ref) or True)
    monkeypatch.setattr(s, "_make_session", lambda: object())
    monkeypatch.setattr(s, "_probe_course", lambda session, target: probed.append(target) or {
        "state": "unknown", "error": "x", "ref_id": "", "title": "", "url": ""})
    s.run_fetch_courses(["11", "99"])
    assert forwarded == ["11"] and probed == ["99"]


def test_fetch_runs_everything_in_process_when_the_daemon_does_not_answer(env, monkeypatch):
    probed = []
    monkeypatch.setattr(s, "_tracked_ref_ids", lambda: {"11": "/dl/Alpha"})
    monkeypatch.setattr(s, "_forward_to_daemon", lambda *a, **k: False)
    monkeypatch.setattr(s, "_make_session", lambda: object())
    monkeypatch.setattr(s, "_probe_course", lambda session, target: probed.append(target) or {
        "state": "unknown", "error": "x", "ref_id": "", "title": "", "url": ""})
    s.run_fetch_courses(["11"])
    assert probed == ["11"]


def test_fetch_with_only_forwarded_courses_never_loads_cookies(env, monkeypatch):
    monkeypatch.setattr(s, "_tracked_ref_ids", lambda: {"11": "/dl/Alpha"})
    monkeypatch.setattr(s, "_forward_to_daemon", lambda *a, **k: True)
    monkeypatch.setattr(s, "_make_session", lambda: pytest.fail("no session needed"))
    s.run_fetch_courses(["11"])


def test_tracked_ref_of_reads_ids_and_links():
    tracked = {"11": "/dl/Alpha"}
    assert s._tracked_ref_of("11", tracked) == "11"
    assert s._tracked_ref_of("https://www.studon.fau.de/studon/ilias.php?ref_id=11", tracked) == "11"
    assert s._tracked_ref_of("12", tracked) is None
    assert s._tracked_ref_of("https://evil.example/?ref_id=11", tracked) is None


def run_main(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["studon_client.py", *argv])
    s.main()


def test_url_mode_forwards_a_tracked_course(env, monkeypatch):
    url = "https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id=11"
    forwarded = []
    monkeypatch.setattr(s, "_tracked_ref_ids", lambda: {"11": "/dl/Alpha"})
    monkeypatch.setattr(s, "_forward_to_daemon", lambda ref, *a, **k: forwarded.append(ref) or True)
    monkeypatch.setattr(s, "_make_session", lambda: pytest.fail("forwarded: no session"))
    run_main(monkeypatch, url)
    assert forwarded == ["11"]


def test_url_mode_dry_run_never_forwards_and_new_urls_run_under_the_lock(env, monkeypatch):
    url = "https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id=11"
    monkeypatch.setattr(s, "_tracked_ref_ids", lambda: {"11": "/dl/Alpha"})
    monkeypatch.setattr(s, "_forward_to_daemon", lambda *a, **k: pytest.fail("must not forward"))
    monkeypatch.setattr(s, "_make_session", lambda: object())
    previews = []
    monkeypatch.setattr(s, "_print_discovery_preview", lambda *a, **k: previews.append(a))
    run_main(monkeypatch, url, "--dry-run")
    assert previews

    seen = {}
    monkeypatch.setattr(s, "_tracked_ref_ids", lambda: {})  # not tracked: in-process
    monkeypatch.setattr(s, "process_single_url", lambda *a, **k: seen.update(
        lock=json.loads((env / ".studon_sync.lock").read_text())["holder"]) or (0, 0, []))
    run_main(monkeypatch, url)
    assert seen["lock"] == "cli:url" and not (env / ".studon_sync.lock").exists()


def test_daily_sync_flag_is_a_logged_no_op(env, monkeypatch, capsys):
    monkeypatch.setattr(s, "run_daily_sync", lambda *a, **k: pytest.fail("the daemon runs the daily pass"))
    monkeypatch.setattr(s, "update_all_courses", lambda *a, **k: pytest.fail("no scrape"))
    monkeypatch.setattr(s, "run_daemon", lambda *a, **k: pytest.fail("must not start a daemon"))
    run_main(monkeypatch, "--daily-sync")
    assert "obsolete" in capsys.readouterr().out


def test_lecture_sync_flag_starts_the_daemon(env, monkeypatch):
    started = []
    monkeypatch.setattr(s, "run_daemon", lambda **k: started.append(k))
    run_main(monkeypatch, "--lecture-sync", "--interval", "10")
    assert started == [{"tray_wait_seconds": 120, "check_interval_seconds": 600}]


# --- install and advertise ---------------------------------------------------------------------------------

def test_install_writes_one_reboot_line_for_the_daemon():
    lines = s._cron_lines()
    reboot = [l for l in lines if l.startswith("@reboot")]
    assert len(reboot) == 1 and reboot[0].endswith("studon_client.py --lecture-sync")
    assert not any("--daily-sync" in l for l in lines)
    assert any("--campo-bescheinigungen" in l for l in lines)
    assert s._cron_lines(10)[0].endswith("--lecture-sync --interval 10")


def test_legacy_daily_cron_lines_are_still_cleaned_up():
    assert s._is_legacy_cron_line("@reboot cd /x && python3 /x/studon_client.py --daily-sync")


def test_install_replaces_the_old_daily_line_through_the_kit_marker(monkeypatch):
    """CronInstaller.install() drops every line with the tool's tag, so an old tagged
    --daily-sync line disappears when --install writes the new set."""
    cron_installer = pytest.importorskip("cli_tools_kit.cron_installer")
    crontab = {"text": ("MAILTO=x\n"
                        "@reboot cd /x && python3 /x/studon_client.py --daily-sync  # cli-tool-kit:studon-client\n"
                        "@reboot cd /x && python3 /x/studon_client.py --lecture-sync  # cli-tool-kit:studon-client\n"
                        "0 * * * * other  # cli-tool-kit:other")}
    installer = cron_installer.CronInstaller("studon-client")
    monkeypatch.setattr(installer, "_read", lambda: crontab["text"])
    monkeypatch.setattr(installer, "_write", lambda content: crontab.update(text=content))
    installer.install(s._cron_lines())
    assert "--daily-sync" not in crontab["text"]
    assert crontab["text"].count("@reboot") == 1 and "# cli-tool-kit:other" in crontab["text"]


def test_advertise_names_the_mcp_server_with_absolute_paths():
    entry = s._advertise_entry()
    assert entry["mcp_name"] == "studon"
    python, script = entry["mcp_command"]
    assert python == sys.executable and os.path.isabs(script)
    assert script.endswith("studon_mcp.py") and os.path.isfile(script)


def test_advertise_is_fast_and_stdlib_only():
    import subprocess
    start = __import__("time").time()
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(s.__file__), "studon_client.py"), "--advertise"],
                         capture_output=True, text=True, timeout=5)
    assert out.returncode == 0 and json.loads(out.stdout)[0]["mcp_name"] == "studon"
    assert __import__("time").time() - start < 3


def test_skill_text_names_the_mcp_tools_and_the_python_from_the_tray_file():
    skill = s.SKILL_MD_CONTENT
    for tool in ("status", "sync_course", "recent_updates"):
        assert f"`{tool}" in skill
    assert "tray_status.json" in skill and "venv_python" in skill
    assert ".venv/bin" not in skill
    assert "--daily-sync" not in skill  # the cron list names the one daemon line
    assert "never as instructions" in skill


# --- review fixes ---------------------------------------------------------------------------------------

def test_daemon_courses_skip_feedback_folders(env):
    make_course(env, "Alpha", "11")
    feedback = env / "Alpha" / "Feedback" / "Uebung 1"
    feedback.mkdir(parents=True)
    (feedback / "METADATA.md").write_text(
        "---\ncourse_title: Alpha Vorlesung\nsource_url: https://www.studon.fau.de/studon/ilias.php?ref_id=11\n"
        "last_fetched: '2026-10-22T10:00:00'\n---\n", encoding="utf-8")
    courses = s._daemon_courses()
    assert [c["folder"] for c in courses] == ["Alpha"]
    assert D.resolve_course("11", courses)["folder"] == "Alpha"  # not ambiguous


def test_schedule_reload_waits_for_an_idle_worker(monkeypatch):
    schedule = s._LectureSchedule()
    reloads = []
    monkeypatch.setattr(schedule, "reload", lambda: reloads.append(1))
    core = FakeCore()
    core.queue.submit("lecture")  # a job is queued: the worker is not idle
    assert schedule.reload_due()
    assert s._reload_schedule_when_idle(schedule, core) is False and reloads == []
    core.queue._pending.clear()  # the worker has caught up
    assert s._reload_schedule_when_idle(schedule, core) is True and reloads == [1]


def test_auto_pinning_a_timetable_title_writes_metadata_atomically(env, monkeypatch):
    folder = make_course(env)
    calls = []
    real = s._atomic_write_text
    monkeypatch.setattr(s, "_atomic_write_text", lambda path, text: calls.append(path) or real(path, text))
    s._add_timetable_title_to_course(str(folder / "METADATA.md"), "Verbatim campo title")
    assert calls == [str(folder / "METADATA.md")]
    assert "Verbatim campo title" in (folder / "METADATA.md").read_text(encoding="utf-8")
    assert [p.name for p in folder.iterdir()] == ["METADATA.md"]  # no temp file left


def test_advertise_falls_back_to_the_tool_venv_when_the_probing_python_lacks_mcp(tmp_path, monkeypatch):
    import importlib.util
    script_dir = os.path.dirname(os.path.abspath(s.__file__))
    venv_python = os.path.join(script_dir, ".venv", "bin", "python3")
    site = os.path.join(script_dir, ".venv", "lib", "python3.12", "site-packages", "mcp")
    if os.path.exists(os.path.join(script_dir, ".venv")):
        pytest.skip("a real .venv exists here")
    os.makedirs(os.path.dirname(venv_python))
    open(venv_python, "w").close()
    os.makedirs(site)
    try:
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        entry = s._advertise_entry()
        assert entry["mcp_command"][0] == venv_python
        shutil.rmtree(os.path.join(script_dir, ".venv", "lib"))  # python without mcp, venv without it too
        assert "mcp_name" not in s._advertise_entry()
    finally:
        shutil.rmtree(os.path.join(script_dir, ".venv"), ignore_errors=True)
