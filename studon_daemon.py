"""Control channel of the studon-client daemon.

One long-running process per host owns all StudOn syncing (`studon_client.py
--lecture-sync`). Everything else asks it over a Unix socket: the command line,
the MCP server (`studon_mcp.py`) and, later, the tray.

This module has no dependency on `studon_client.py` (importing that script loads
requests, bs4, browser-cookie3 and sets up logging), so the MCP server can use it
cheaply. It holds:

- the job queue and its single worker thread (`JobQueue`),
- the request handler (`Daemon.handle`), the socket server (`ControlServer`)
  and the client (`call`),
- course resolution (`resolve_course`),
- read-only views of the files on disk (`list_courses`, `read_lock`,
  `offline_status`, `recent_updates`), which work when the daemon is down.

Protocol: one JSON object per line in each direction, one request per connection.
Requests carry `op`: `status`, `sync_course {course, interactive}`,
`wait {job_id, timeout}`, `jobs`. Answers carry `ok` and either the data or
`error` plus `code`. The socket is `daemon.sock` in the per-host state directory
(mode 600, directory 700, never in a synced folder). There is no TCP port.
"""

from __future__ import annotations

import fcntl
import itertools
import json
import logging
import os
import re
import socket
import socketserver
import struct
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("studon_daemon")

MAX_LINE = 1 << 20          # longest request or answer line in bytes
MAX_WAIT_SECONDS = 3600     # cap for a `wait` request
SOCKET_PATH_LIMIT = 100     # AF_UNIX paths are limited to about 107 bytes
REQUEST_READ_TIMEOUT = 10   # seconds a client has to send its request line


# --- Paths ------------------------------------------------------------------

def state_dir() -> str:
    """Per-host state directory (not synced). STUDON_STATE_DIR overrides it for tests."""
    return os.environ.get("STUDON_STATE_DIR") or os.path.expanduser("~/.local/state/studon-client")


def socket_path() -> str:
    return os.environ.get("STUDON_DAEMON_SOCKET") or os.path.join(state_dir(), "daemon.sock")


def tray_status_path() -> str:
    return os.path.join(state_dir(), "tray_status.json")


# --- Course resolution --------------------------------------------------------

class ResolveError(Exception):
    """A course reference matched no course, or more than one."""

    def __init__(self, message: str, code: str, candidates: Optional[List[str]] = None):
        super().__init__(message)
        self.code = code
        self.candidates = candidates or []


_REF_ID_IN_URL = re.compile(r"[?&]ref_id=([0-9]+)")
_TARGET_IN_URL = re.compile(r"target=(?:crs|grp)_([0-9]+)")


def _ref_in(text: str) -> Optional[str]:
    """The ref_id in a StudOn link, `ref_id=N` or `target=crs_N`, as studon_courses.ref_id_of."""
    m = _REF_ID_IN_URL.search(text or "") or _TARGET_IN_URL.search(text or "")
    return m.group(1) if m else None


def resolve_course(query: str, courses: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pick one course from `courses` (dicts with ref_id, folder, title, path).

    `query` is a ref_id, a StudOn link with a ref_id, the course folder's absolute
    path, a folder name or title (any case), or a substring of one of those that
    only one course contains. Raises ResolveError on no match or several.
    """
    q = (query or "").strip()
    if not q:
        raise ResolveError("empty course reference", "not_found")
    folded = q.casefold()
    ref = q if q.isdigit() else _ref_in(q)

    def names(c):
        return [c.get("folder", ""), c.get("title", "")]

    tiers = []
    if ref:
        tiers.append(lambda c: c.get("ref_id") == ref)
    if q.startswith("/"):
        norm = os.path.normpath(q)
        tiers.append(lambda c: os.path.normpath(c.get("path", "")) == norm)
    tiers.append(lambda c: any(n.casefold() == folded for n in names(c) if n))
    tiers.append(lambda c: any(folded in n.casefold() for n in names(c) if n))

    for test in tiers:
        hits = [c for c in courses if test(c)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            labels = [f"{c.get('ref_id', '?')} {c.get('folder', '')}" for c in hits]
            raise ResolveError(f"'{q}' matches {len(hits)} courses: " + "; ".join(labels),
                               "ambiguous", labels)
    raise ResolveError(f"no tracked course matches '{q}'", "not_found")


# --- Jobs ---------------------------------------------------------------------

QUEUED, RUNNING, DONE, SKIPPED, FAILED = "queued", "running", "done", "skipped", "failed"
FINISHED_STATES = (DONE, SKIPPED, FAILED)


def _iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds") if ts else None


class Job:
    """One unit of work for the worker thread.

    kind: "course" (agent or CLI request), "lecture" (timer fire), "daily"
    (the once-per-day all-courses pass). `payload` carries objects the executor
    needs and is never sent over the socket.
    """

    def __init__(self, job_id: str, kind: str, course: Optional[Dict[str, Any]] = None,
                 interactive: bool = False, payload: Optional[Dict[str, Any]] = None):
        self.id = job_id
        self.kind = kind
        self.course = course
        self.interactive = interactive
        self.payload = payload or {}
        self.state = QUEUED
        self.created = time.time()
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.result: Dict[str, Any] = {}
        self.done_event = threading.Event()

    def to_dict(self) -> Dict[str, Any]:
        course = None
        if self.course:
            course = {k: self.course.get(k) for k in ("ref_id", "folder", "title")}
        return {
            "id": self.id, "kind": self.kind, "course": course,
            "interactive": self.interactive, "state": self.state,
            "created": _iso(self.created), "started": _iso(self.started),
            "finished": _iso(self.finished), "result": self.result,
        }


class JobQueue:
    """FIFO job queue with one worker thread. `execute(job)` returns a result dict;
    an optional `state` key in it (done, skipped, failed) sets the job's end state."""

    def __init__(self, execute: Callable[[Job], Dict[str, Any]], history: int = 200):
        self._execute = execute
        self._history = history
        self._cv = threading.Condition()
        self._pending: deque = deque()
        self._jobs: "OrderedDict[str, Job]" = OrderedDict()
        self._current: Optional[Job] = None
        self._ids = itertools.count(1)
        self._stop = False
        self._thread: Optional[threading.Thread] = None

    # -- submitting and looking up
    def submit(self, kind: str, course: Optional[Dict[str, Any]] = None, interactive: bool = False,
               payload: Optional[Dict[str, Any]] = None) -> "tuple[Job, bool]":
        """Queue a job. Returns (job, created). A course or daily job that is already
        queued or running for the same target is returned instead of queued twice."""
        with self._cv:
            if kind in ("course", "daily"):
                key = (course or {}).get("path")
                for job in self._jobs.values():
                    if (job.kind == kind and job.state in (QUEUED, RUNNING)
                            and (job.course or {}).get("path") == key):
                        if interactive and job.state == QUEUED:
                            job.interactive = True
                        return job, False
            job = Job(f"j{next(self._ids)}", kind, course, interactive, payload)
            self._jobs[job.id] = job
            self._pending.append(job)
            while len(self._jobs) > self._history:
                oldest = next(iter(self._jobs))
                if self._jobs[oldest].state in (QUEUED, RUNNING):
                    break
                del self._jobs[oldest]
            self._cv.notify_all()
            return job, True

    def get(self, job_id: str) -> Optional[Job]:
        with self._cv:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 50) -> List[Job]:
        with self._cv:
            return list(self._jobs.values())[-limit:][::-1]

    def current(self) -> Optional[Job]:
        with self._cv:
            return self._current

    def pending_count(self) -> int:
        with self._cv:
            return len(self._pending)

    def idle(self) -> bool:
        with self._cv:
            return self._current is None and not self._pending

    def wait(self, job_id: str, timeout: float) -> Optional[Job]:
        job = self.get(job_id)
        if job is not None:
            job.done_event.wait(timeout)
        return job

    # -- worker
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="studon-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._pending and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                job = self._pending.popleft()
                job.state = RUNNING
                job.started = time.time()
                self._current = job
            try:
                result = dict(self._execute(job) or {})
                state = result.pop("state", DONE)
                job.state = state if state in FINISHED_STATES else DONE
                job.result = result
            except Exception as e:  # a job must never kill the worker
                logger.exception("job %s (%s) failed", job.id, job.kind)
                job.state = FAILED
                job.result = {"message": f"{type(e).__name__}: {e}", "code": "error"}
            finally:
                job.finished = time.time()
                with self._cv:
                    self._current = None
                job.done_event.set()


# --- Request handling -----------------------------------------------------------

class Daemon:
    """Answers control requests. The caller supplies how to list courses, how to run
    a job, and extra status fields; this class knows nothing about StudOn."""

    def __init__(self, execute: Callable[[Job], Dict[str, Any]],
                 courses: Callable[[], List[Dict[str, Any]]],
                 info: Optional[Callable[[], Dict[str, Any]]] = None):
        self.queue = JobQueue(execute)
        self._courses = courses
        self._info = info
        self.started = time.time()

    def handle(self, req: Any) -> Dict[str, Any]:
        if not isinstance(req, dict):
            return _error("request must be a JSON object", "bad_request")
        op = req.get("op")
        try:
            if op == "status":
                return self._status()
            if op == "jobs":
                return {"ok": True, "jobs": [j.to_dict() for j in self.queue.recent(50)]}
            if op == "sync_course":
                return self._sync_course(req)
            if op == "wait":
                return self._wait(req)
        except ResolveError as e:
            return {"ok": False, "error": str(e), "code": e.code, "candidates": e.candidates}
        except Exception as e:
            logger.exception("request %r failed", op)
            return _error(f"{type(e).__name__}: {e}", "error")
        return _error(f"unknown op {op!r}", "bad_request")

    def _status(self) -> Dict[str, Any]:
        current = self.queue.current()
        daemon = {
            "pid": os.getpid(), "started": _iso(self.started),
            "uptime_s": int(time.time() - self.started),
            "state": "syncing" if current else "idle",
            "current_job": current.to_dict() if current else None,
            "queued": self.queue.pending_count(),
        }
        if self._info:
            try:
                daemon.update(self._info())
            except Exception as e:
                daemon["info_error"] = str(e)
        return {"ok": True, "daemon": daemon, "jobs": [j.to_dict() for j in self.queue.recent(10)]}

    def _sync_course(self, req: Dict[str, Any]) -> Dict[str, Any]:
        course = resolve_course(str(req.get("course", "")), self._courses())
        job, created = self.queue.submit("course", course=course,
                                         interactive=bool(req.get("interactive", False)))
        return {"ok": True, "job_id": job.id, "created": created, "state": job.state,
                "course": job.to_dict()["course"]}

    def _wait(self, req: Dict[str, Any]) -> Dict[str, Any]:
        try:
            timeout = max(0.0, min(float(req.get("timeout", 60)), MAX_WAIT_SECONDS))
        except (TypeError, ValueError):
            return _error("timeout must be a number", "bad_request")
        job = self.queue.wait(str(req.get("job_id", "")), timeout)
        if job is None:
            return _error(f"no job {req.get('job_id')!r} (the daemon forgets old jobs on restart)",
                          "no_such_job")
        return {"ok": True, "finished": job.state in FINISHED_STATES, "job": job.to_dict()}


def _error(message: str, code: str) -> Dict[str, Any]:
    return {"ok": False, "error": message, "code": code}


# --- Socket server ----------------------------------------------------------------

class DaemonUnavailable(Exception):
    """No daemon answers on the socket."""


def _check_path(path: str) -> None:
    if len(path.encode()) > SOCKET_PATH_LIMIT:
        raise ValueError(f"socket path too long for AF_UNIX ({len(path.encode())} bytes): {path}")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            if struct.unpack("3i", creds)[1] != os.getuid():
                return  # another user: the directory is 700, this is a second lock
        except (OSError, AttributeError):
            pass
        self.request.settimeout(REQUEST_READ_TIMEOUT)
        try:
            line = self.rfile.readline(MAX_LINE + 1)
            if not line or len(line) > MAX_LINE:
                return
            req = json.loads(line)
        except (OSError, ValueError):
            resp = _error("request is not one line of JSON", "bad_request")
        else:
            self.request.settimeout(None)  # `wait` may take a while
            resp = self.server.dispatch(req)  # type: ignore[attr-defined]
        try:
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass


class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Threading Unix-socket server, so a long `wait` does not block `status`."""

    daemon_threads = True

    def __init__(self, path: str, dispatch: Callable[[Any], Dict[str, Any]]):
        _check_path(path)
        self.dispatch = dispatch
        self.path = path
        directory = os.path.dirname(path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        if os.path.exists(path):
            try:
                _connect(path, 1.0).close()
            except DaemonUnavailable:
                os.unlink(path)  # nobody answers: a stale file from a crashed daemon
            else:
                raise OSError(f"a daemon already answers on {path}")
        old_umask = os.umask(0o177)
        try:
            super().__init__(path, _Handler)
        finally:
            os.umask(old_umask)
        os.chmod(path, 0o600)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.serve_forever, name="studon-socket", daemon=True)
        thread.start()
        return thread

    def server_close(self) -> None:
        super().server_close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def acquire_instance_lock(directory: Optional[str] = None):
    """Take the one-daemon-per-host lock. Returns the open file (keep it open), or None."""
    directory = directory or state_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fh = open(os.path.join(directory, "daemon.lock"), "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


# --- Client ------------------------------------------------------------------------

def _connect(path: str, timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        _check_path(path)
        sock.connect(path)
    except (OSError, ValueError) as e:  # missing file, refused, permission, path too long
        sock.close()
        raise DaemonUnavailable(str(e)) from None
    return sock


def call(request: Dict[str, Any], timeout: float = 10.0, path: Optional[str] = None) -> Dict[str, Any]:
    """Send one request, return the answer. Raises DaemonUnavailable when nothing answers."""
    sock = _connect(path or socket_path(), min(timeout, 5.0))
    try:
        sock.settimeout(timeout)
        sock.sendall(json.dumps(request).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_LINE:
                raise DaemonUnavailable("answer too long")
    except (OSError, socket.timeout) as e:
        raise DaemonUnavailable(str(e)) from None
    finally:
        sock.close()
    try:
        return json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        raise DaemonUnavailable("answer is not JSON") from None


def daemon_up(path: Optional[str] = None) -> bool:
    try:
        return bool(call({"op": "status"}, timeout=3.0, path=path).get("ok"))
    except DaemonUnavailable:
        return False


def request_sync(course: str, interactive: bool, timeout: float, path: Optional[str] = None) -> Dict[str, Any]:
    """Queue a course sync and wait up to `timeout` seconds for it.

    Returns {ok, state, job_id, course, result, finished} or {ok: False, error, code}.
    Raises DaemonUnavailable when the daemon does not answer."""
    queued = call({"op": "sync_course", "course": course, "interactive": interactive},
                  timeout=10.0, path=path)
    if not queued.get("ok") or timeout <= 0:
        return queued
    done = call({"op": "wait", "job_id": queued["job_id"], "timeout": timeout},
                timeout=timeout + 10.0, path=path)
    if not done.get("ok"):
        return done
    job = done["job"]
    return {"ok": True, "finished": done["finished"], "state": job["state"], "job_id": job["id"],
            "course": job["course"], "result": job["result"]}


# --- Read-only views of the files on disk (work with the daemon down) ----------------

def _front_matter(path: str) -> Dict[str, Any]:
    """The YAML block at the top of a METADATA.md; {} if missing or broken."""
    try:
        import yaml
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        marks = list(re.finditer(r"^---[ \t]*$", text, re.MULTILINE))[:2]
        if len(marks) < 2 or marks[0].start() != 0:
            return {}
        block = text[marks[0].end():marks[1].start()]
        data = yaml.safe_load(block)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _ref_id(url: str) -> str:
    return _ref_in(url) or ""


def list_courses(download_folder: str) -> List[Dict[str, Any]]:
    """Every tracked course under the download folder, from its METADATA.md."""
    courses: List[Dict[str, Any]] = []
    base = os.path.abspath(download_folder)
    for root, _dirs, files in os.walk(base):
        if "METADATA.md" not in files or os.path.abspath(root) == base:
            continue
        # Only a direct child of the download folder is a course root: a METADATA.md
        # deeper down can come from a download or an archive (same rule as the client).
        if os.path.dirname(os.path.abspath(root)) != base:
            continue
        if os.sep + "Feedback" + os.sep in root + os.sep:
            continue
        meta_path = os.path.join(root, "METADATA.md")
        data = _front_matter(meta_path)
        url = str(data.get("source_url") or "")
        if not url:
            continue
        courses.append({
            "ref_id": _ref_id(url), "folder": os.path.basename(root),
            "title": str(data.get("course_title") or os.path.basename(root)),
            "path": root, "source_url": url,
            "last_fetched": _as_iso(data.get("last_fetched")),
            "metadata_path": meta_path,
        })
    courses.sort(key=lambda c: c["folder"].casefold())
    return courses


def _as_iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).isoformat(timespec="seconds")
        except ValueError:
            return value
    return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def read_lock(download_folder: str) -> Optional[Dict[str, Any]]:
    """Who holds the shared sync lock, or None when it is free or stale."""
    try:
        with open(os.path.join(download_folder, ".studon_sync.lock"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not _pid_alive(data.get("pid", 0)):
        return None
    return {"holder": data.get("holder"), "pid": data.get("pid"), "since": data.get("acquired_at")}


def read_tray_status() -> Dict[str, Any]:
    try:
        with open(tray_status_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def download_folder_from_config(script_dir: str, tray: Optional[Dict[str, Any]] = None) -> str:
    """The download folder: STUDON_DOWNLOADS, else config.json next to the script,
    else what the daemon wrote into tray_status.json. A relative path counts from
    the script folder, where the daemon runs, not from the caller's folder."""
    def absolute(path: str) -> str:
        return os.path.join(script_dir, os.path.expanduser(path))

    env = os.environ.get("STUDON_DOWNLOADS")
    if env:
        return absolute(env)
    try:
        with open(os.path.join(script_dir, "config.json"), encoding="utf-8") as fh:
            path = json.load(fh).get("downloads_path")
        if path:
            return absolute(path)
    except (OSError, ValueError, AttributeError):
        pass
    tray = tray if tray is not None else read_tray_status()
    return absolute(tray.get("downloads_path") or "studon_downloads")


def login_state(tray: Dict[str, Any]) -> str:
    """'required' while a live daemon waits for a login, else 'not flagged'."""
    if tray.get("state") == "waiting_login" and _pid_alive(tray.get("state_pid", 0)):
        return "required"
    return "not flagged"


def offline_status(download_folder: str, tray: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Per-course last sync, lock holder and login state from files only."""
    tray = tray if tray is not None else read_tray_status()
    return {
        "downloads_path": download_folder,
        "lock": read_lock(download_folder),
        "login": login_state(tray),
        "last_sync": tray.get("last_sync_human"),
        "next_fire": tray.get("next_fire_human"),
        "courses": [{k: c[k] for k in ("ref_id", "folder", "title", "last_fetched")}
                    for c in list_courses(download_folder)],
    }


def parse_since(value: Optional[str], now: Optional[datetime] = None) -> Optional[datetime]:
    """'2026-10-20', '2026-10-20T08:00', or a span like '3d' / '12h' / '90m'."""
    if not value:
        return None
    now = now or datetime.now()
    text = value.strip()
    m = re.fullmatch(r"(\d+)\s*([dhm])", text.lower())
    if m:
        unit = {"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]
        return now - timedelta(**{unit: int(m.group(1))})
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"cannot read since={value!r}; use 2026-10-20, 2026-10-20T08:00, 3d, 12h or 90m") from None


def recent_updates(download_folder: str, course: Optional[str] = None, since: Optional[str] = None,
                   limit: int = 100) -> Dict[str, Any]:
    """Files downloaded, newest first, from the courses' METADATA.md file_history.

    Falls back to RECENT_UPDATES.md when no course has a file history."""
    cutoff = parse_since(since)
    courses = list_courses(download_folder)
    if course:
        courses = [resolve_course(course, courses)]
    entries: List[Dict[str, Any]] = []
    for c in courses:
        for rec in _front_matter(c["metadata_path"]).get("file_history") or []:
            if not isinstance(rec, dict) or not rec.get("filepath"):
                continue
            ts = _as_iso(rec.get("timestamp"))
            if cutoff:
                try:
                    when = datetime.fromisoformat(ts) if ts else None
                    if when is not None and when.tzinfo is not None:
                        when = when.astimezone().replace(tzinfo=None)
                except ValueError:
                    when = None
                if when is None or when < cutoff:
                    continue
            entries.append({
                "course": c["title"], "downloaded_at": ts,
                "path": os.path.join(os.path.relpath(c["path"], download_folder), str(rec["filepath"])),
                "size_bytes": rec.get("size_bytes"),
            })
    source = "METADATA.md"
    if not entries and not course:
        entries = _recent_from_log(download_folder, cutoff)
        source = "RECENT_UPDATES.md"
    entries.sort(key=lambda e: e.get("downloaded_at") or "", reverse=True)
    return {"downloads_path": download_folder, "source": source, "total": len(entries),
            "entries": entries[:limit]}


def _recent_from_log(download_folder: str, cutoff: Optional[datetime]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        with open(os.path.join(download_folder, "RECENT_UPDATES.md"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return entries
    for line in lines:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$", cells[0]):
            continue
        ts = datetime.strptime(cells[0], "%Y-%m-%d %H:%M:%S")
        if cutoff and ts < cutoff:
            continue
        entries.append({"course": cells[1], "downloaded_at": ts.isoformat(timespec="seconds"),
                        "path": cells[3], "size_bytes": None})
    return entries
