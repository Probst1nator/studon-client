"""Security regression tests for studon_client.

Covers the path-traversal, archive-extraction, domain-validation and
git-handling hardening from the 2026-05 security audit. Run with: pytest -q
"""
import io
import json
import os
import sys
import subprocess
import tarfile
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import studon_client as s  # noqa: E402


# --- F6: clean_filename must not emit path-traversal components ------------

def test_clean_filename_rejects_traversal_components():
    """A remote-controlled link text of '.' or '..' must not survive as a name."""
    assert s.clean_filename('..') == ''
    assert s.clean_filename('.') == ''


def test_clean_filename_keeps_normal_names():
    """Ordinary filenames are untouched by the traversal guard."""
    assert s.clean_filename('Lecture 1.pdf') == 'Lecture 1.pdf'
    assert s.clean_filename('Übung_3') == 'Übung_3'


# --- F3: host validation must use real parsing, not substring matching -----

def test_url_host_matches_accepts_studon_and_subdomains():
    assert s._url_host_matches('https://studon.fau.de/x', 'studon.fau.de')
    assert s._url_host_matches('https://www.studon.fau.de/studon/x', 'studon.fau.de')


def test_url_host_matches_rejects_substring_lookalikes():
    """The exact attacker bypasses the old `domain in url` check missed."""
    assert not s._url_host_matches('https://studon.fau.de.attacker.com/x', 'studon.fau.de')
    assert not s._url_host_matches('https://attacker.com/?studon.fau.de', 'studon.fau.de')
    assert not s._url_host_matches('https://evilstudon.fau.de/x', 'studon.fau.de')
    assert not s._url_host_matches('not-a-url', 'studon.fau.de')


class _FakeResponse:
    def __init__(self, text, url):
        self.text = text
        self.url = url

    def raise_for_status(self):
        pass


class _FakeSession:
    """Test double for the network boundary: serves canned HTML per URL."""
    def __init__(self, pages):
        self._pages = pages
        self.requested = []

    def get(self, url, **kwargs):
        self.requested.append(url)
        return _FakeResponse(self._pages.get(url, '<html></html>'), url)


def test_crawler_ignores_off_domain_file_links():
    """A crafted off-domain `cmd=sendfile` link must not be queued for download."""
    start = 'https://www.studon.fau.de/course'
    page = ('<html><body>'
            '<a href="https://studon.fau.de.attacker.com/payload.zip?cmd=sendfile">payload</a>'
            '</body></html>')
    files = []
    s.discover_items_recursive(start, '/tmp/x', _FakeSession({start: page}), files)
    assert files == []


def test_crawler_keeps_on_domain_file_links():
    """A genuine StudOn file link is still queued (no regression)."""
    start = 'https://www.studon.fau.de/course'
    page = ('<html><body>'
            '<a href="https://www.studon.fau.de/studon/goto.php?cmd=sendfile&x=1">slides</a>'
            '</body></html>')
    files = []
    s.discover_items_recursive(start, '/tmp/x', _FakeSession({start: page}), files)
    assert len(files) == 1


def test_feedback_discovery_ignores_off_domain_links():
    """discover_feedback_files used a substring check — verify it is host-based now."""
    exc = 'https://www.studon.fau.de/studon/go/exc/1/2'
    page = ('<html><body>'
            '<a href="https://studon.fau.de.attacker.com/f.pdf?cmd=sendfile">feedback</a>'
            '</body></html>')
    found = s.discover_feedback_files(exc, _FakeSession({exc: page}))
    assert found == []


def test_crawler_refuses_off_domain_start_url():
    """An off-domain start URL is never even fetched by the crawler."""
    evil = 'https://studon.fau.de.attacker.com/course'
    sess = _FakeSession({evil: '<html><body>x</body></html>'})
    files = []
    s.discover_items_recursive(evil, '/tmp/x', sess, files)
    assert files == []
    assert sess.requested == []


def test_extract_course_title_refuses_off_domain():
    """An off-domain URL is not fetched when extracting a course title."""
    evil = 'https://studon.fau.de.attacker.com/course'
    sess = _FakeSession({evil: '<html><h1>Pwned Title</h1></html>'})
    assert s.extract_course_title(evil, sess) is None
    assert sess.requested == []


def test_extract_course_title_skips_upload_modal():
    """The hidden upload modal's h1 ("Dateien hochladen") is not the course title."""
    url = 'https://www.studon.fau.de/studon/ilias.php?baseClass=ilrepositorygui&ref_id=1'
    html = ('<html><div class="modal fade"><div class="modal-header">'
            '<h1 class="modal-title">Dateien hochladen</h1></div></div>'
            '<h1 class="il-page-content-header media-heading ilHeader">Materialsammlung MWT/NT/KIM</h1>'
            '</html>')
    assert s.extract_course_title(url, _FakeSession({url: html})) == 'Materialsammlung MWTNTKIM'


def test_resolve_studon_course_url_rejects_off_domain_final():
    """A campo->studon link that redirects off-domain resolves to None."""
    evil = 'https://studon.fau.de.attacker.com/redir'
    assert s._resolve_studon_course_url(_FakeSession({evil: ''}), evil) is None


# --- F5: the generated "Link to StudOn.html" must escape interpolated data --

def test_course_link_file_escapes_source_url(tmp_path):
    """A crafted source_url must not inject raw HTML/JS into the link file."""
    evil = 'https://x/"><script>alert(1)</script>'
    s.create_course_link_file(tmp_path, 'Course', evil)
    html = (tmp_path / 'Link to StudOn.html').read_text(encoding='utf-8')
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;' in html


def test_course_link_file_escapes_course_title(tmp_path):
    """A crafted course title must not break out of the HTML either."""
    s.create_course_link_file(tmp_path, '"><script>x</script>', 'https://www.studon.fau.de/c')
    html = (tmp_path / 'Link to StudOn.html').read_text(encoding='utf-8')
    assert '<script>x</script>' not in html


# --- F2: archive extraction must not escape the extraction directory ------

def test_is_safe_archive_member():
    base = '/tmp/extract'
    assert s._is_safe_archive_member('notes/a.txt', base)
    assert s._is_safe_archive_member('a.txt', base)
    assert not s._is_safe_archive_member('../escaped.txt', base)
    assert not s._is_safe_archive_member('../../escaped.txt', base)
    assert not s._is_safe_archive_member('/etc/passwd', base)
    assert not s._is_safe_archive_member('nested/../../escaped.txt', base)


def test_extract_archive_blocks_tar_path_traversal(tmp_path):
    """A tar member with '../' must not write outside the extraction dir."""
    course = tmp_path / 'course'
    course.mkdir()
    archive = course / 'malware.tar.gz'
    with tarfile.open(archive, 'w:gz') as tf:
        data = b'pwned'
        info = tarfile.TarInfo('../../escaped.txt')
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    s.extract_archive(str(archive))
    assert not (tmp_path / 'escaped.txt').exists()


def test_extract_archive_blocks_tar_symlink_escape(tmp_path):
    """A tar symlink pointing outside the dir must not be followed."""
    course = tmp_path / 'course'
    course.mkdir()
    secret = tmp_path / 'secret'
    secret.mkdir()
    archive = course / 'm.tar'
    with tarfile.open(archive, 'w') as tf:
        link = tarfile.TarInfo('escape')
        link.type = tarfile.SYMTYPE
        link.linkname = str(secret)
        tf.addfile(link)
        data = b'owned'
        f = tarfile.TarInfo('escape/owned.txt')
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))
    s.extract_archive(str(archive))
    assert not (secret / 'owned.txt').exists()


def test_extract_archive_blocks_zip_path_traversal(tmp_path):
    """A zip member with '../' must not write outside the extraction dir."""
    course = tmp_path / 'course'
    course.mkdir()
    archive = course / 'm.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr('../../escaped_zip.txt', 'pwned')
    s.extract_archive(str(archive))
    assert not (tmp_path / 'escaped_zip.txt').exists()


def test_extract_archive_extracts_safe_zip(tmp_path):
    """A normal archive still extracts correctly (no regression)."""
    course = tmp_path / 'course'
    course.mkdir()
    archive = course / 'good.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr('notes/lecture.txt', 'hello')
    assert s.extract_archive(str(archive)) is True
    assert (course / 'good' / 'notes' / 'lecture.txt').read_text() == 'hello'


def test_extract_archive_extracts_safe_tar(tmp_path):
    """A normal tar archive still extracts correctly via the hardened path."""
    course = tmp_path / 'course'
    course.mkdir()
    archive = course / 'good.tar.gz'
    with tarfile.open(archive, 'w:gz') as tf:
        data = b'tar-hello'
        info = tarfile.TarInfo('notes/lecture.txt')
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    assert s.extract_archive(str(archive)) is True
    assert (course / 'good' / 'notes' / 'lecture.txt').read_bytes() == b'tar-hello'


def test_extract_archive_extracts_safe_7z(tmp_path):
    """A normal 7z archive still extracts correctly (exercises the 7z branch)."""
    import pytest
    py7zr = pytest.importorskip('py7zr')
    course = tmp_path / 'course'
    course.mkdir()
    archive = course / 'good.7z'
    with py7zr.SevenZipFile(archive, 'w') as a:
        a.writestr('hello7z', 'notes/x.txt')
    assert s.extract_archive(str(archive)) is True
    assert (course / 'good' / 'notes' / 'x.txt').read_text() == 'hello7z'


# --- F4: feedback emails must come from a fau.de sender -------------------

def test_feedback_email_genuine_requires_fau_sender():
    """A real-looking subject is not enough — the sender must be within fau.de."""
    subj = 'Es wurde eine neue Feedback-Datei hochgeladen'
    assert s._is_genuine_feedback_email(subj, 'StudOn <studon@studon.fau.de>')
    assert not s._is_genuine_feedback_email(subj, 'Some Student <someone@fau.de>')
    assert s._is_genuine_feedback_email(subj, 'noreply@www.studon.fau.de')
    assert not s._is_genuine_feedback_email(subj, 'attacker@evil.com')
    assert not s._is_genuine_feedback_email(subj, 'attacker@fau.de.evil.com')
    assert not s._is_genuine_feedback_email(subj, '')


def test_feedback_email_genuine_requires_subject():
    """A fau.de sender with the wrong subject is not a feedback notification."""
    assert not s._is_genuine_feedback_email('Hallo', 'studon@studon.fau.de')


# === 2026-05 follow-up review (F-01) =========================================

# --- F-03: the clipboard/TUI URL gate must be host-based, not a substring test ---

def test_is_studon_url_rejects_substring_lookalikes():
    """`STUDON_DOMAIN in url` accepts studon.fau.de.attacker.com — the gate
    must parse the host instead."""
    assert s._is_studon_url('https://www.studon.fau.de/studon/x')
    assert not s._is_studon_url('https://studon.fau.de.attacker.com/x')
    assert not s._is_studon_url('https://attacker.com/?studon.fau.de')
    assert not s._is_studon_url('not-a-url')


def test_extract_studon_link_rejects_substring_lookalikes():
    """_extract_studon_link is the entry point for --discover-from-timetable;
    its href filter must use the same host-parsing gate as everything else
    (was a bare `'studon.fau.de' in href` substring check)."""
    labelled = (
        '<form><label for="x">Link zur Lehrveranstaltung auf StudOn</label>'
        '<span id="x"><a href="https://studon.fau.de.attacker.com/payload">x</a>'
        '</span></form>'
    )
    assert s._extract_studon_link(labelled) is None

    fallback = '<a href="https://studon.fau.de.attacker.com/studon/go/exc/1">x</a>'
    assert s._extract_studon_link(fallback) is None

    legit = '<a href="https://www.studon.fau.de/studon/go/exc/1">x</a>'
    assert s._extract_studon_link(legit) == 'https://www.studon.fau.de/studon/go/exc/1'


# --- First-boot-wins guard: daily sync must not run twice across fleet hosts ---
# Two hosts can both run `@reboot --daily-sync`; the sync
# state (RECENT_UPDATES.md "Last updated:" line) lives in the Syncthing-synced
# download folder. Without re-checking that state right before scraping, both
# hosts scrape on the same morning and every shared output file conflicts.

def _write_recent_updates(folder, when):
    """Write a RECENT_UPDATES.md carrying the given 'Last updated' timestamp."""
    path = os.path.join(str(folder), "RECENT_UPDATES.md")
    with open(path, 'w', encoding='utf-8') as f:
        f.write("# Recent updates\n\n")
        f.write(f"Last updated: {when.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
    return path


def test_fleet_synced_today_true_when_state_is_from_today(tmp_path, monkeypatch):
    """A today-dated state (e.g. synced in from the other host) means: skip."""
    from datetime import datetime
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    _write_recent_updates(tmp_path, datetime.now())
    assert s._fleet_synced_today(grace_seconds=0) is True


def test_fleet_synced_today_false_when_state_is_stale(tmp_path, monkeypatch):
    """A yesterday-or-older state must not suppress today's sync."""
    from datetime import datetime, timedelta
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    _write_recent_updates(tmp_path, datetime.now() - timedelta(days=1))
    assert s._fleet_synced_today(grace_seconds=0) is False


def test_fleet_synced_today_false_when_no_state_exists(tmp_path, monkeypatch):
    """First ever run (no RECENT_UPDATES.md): sync must proceed."""
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    assert s._fleet_synced_today(grace_seconds=0) is False


def test_fleet_synced_today_rechecks_after_grace_window(tmp_path, monkeypatch):
    """The guard re-reads state after the grace sleep — simulating Syncthing
    delivering another host's freshly completed sync during that window."""
    from datetime import datetime, timedelta
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    _write_recent_updates(tmp_path, datetime.now() - timedelta(days=1))

    def deliver_other_hosts_state(seconds):
        # what Syncthing would do while we sleep
        _write_recent_updates(tmp_path, datetime.now())

    monkeypatch.setattr(s.time, 'sleep', deliver_other_hosts_state)
    assert s._fleet_synced_today(grace_seconds=90) is True


# --- 7z symlink containment (verified handled by py7zr >=1.0) ----------------

def test_extract_archive_refuses_7z_with_symlink_member(tmp_path):
    """A 7z carrying an out-of-tree symlink member must not extract. py7zr >=1.0
    rejects this itself (Bad7zFile 'Symlink point out of target directory') and
    extract_archive surfaces it as a refusal. Regression guard: catches a py7zr
    downgrade below the symlink-aware version, or a 7z-branch change that would
    let such an archive through."""
    import pytest
    py7zr = pytest.importorskip('py7zr')
    course = tmp_path / 'course'
    course.mkdir()
    src = tmp_path / 'src'
    src.mkdir()
    os.symlink('/etc/hostname', str(src / 'evil_link'))
    (src / 'normal.txt').write_text('hi')
    archive = course / 'mal.7z'
    with py7zr.SevenZipFile(str(archive), 'w') as a:
        a.writeall(str(src), 'data')
    assert s.extract_archive(str(archive)) is False
    assert not os.path.lexists(str(course / 'mal' / 'data' / 'evil_link'))


# --- Enrollment-PDF download: host-validate the server-supplied anchor -------
# The campo docdownload anchor is lifted from a server-controlled JSF
# partial-response, then GETted with the campo session cookies. An absolute
# off-campo href in that anchor would otherwise exfiltrate the session — so
# _download_enrollment_pdf re-validates the *resolved* host before the GET,
# mirroring the _url_host_matches gates already used on the StudOn side.

class _FakePdfResponse:
    def __init__(self, content=b'%PDF-1.4 fake pdf bytes', headers=None):
        self.content = content
        self.headers = headers if headers is not None else {'Content-Type': 'application/pdf'}


class _FakeGetRecorder:
    """Session double recording every .get() URL; returns a canned PDF."""
    def __init__(self, response=None):
        self.calls = []
        self._response = response if response is not None else _FakePdfResponse()

    def get(self, url, **kwargs):
        self.calls.append(url)
        return self._response


def test_enrollment_download_accepts_on_campo_anchor(tmp_path):
    """A relative anchor resolves to campo.fau.de → GET fires and the PDF saves."""
    sess = _FakeGetRecorder()
    poll = 'https://campo.fau.de/qisserver/pages/cm/exa/enrollment/info/start.xhtml'
    out = s._download_enrollment_pdf(
        sess, poll, '/qisserver/rds?state=docdownload&docId=1',
        'Immatrikulationsbescheinigung', 1, str(tmp_path))
    assert out is not None
    assert os.path.exists(out)
    assert sess.calls == ['https://campo.fau.de/qisserver/rds?state=docdownload&docId=1']


def test_enrollment_download_refuses_off_campo_anchor(tmp_path):
    """An absolute off-campo anchor (server-controlled partial-response) must be
    refused BEFORE the cookie-bearing GET fires — else the campo session leaks."""
    sess = _FakeGetRecorder()
    poll = 'https://campo.fau.de/qisserver/pages/cm/exa/enrollment/info/start.xhtml'
    out = s._download_enrollment_pdf(
        sess, poll, 'https://attacker.example/rds?state=docdownload&docId=1',
        'Immatrikulationsbescheinigung', 1, str(tmp_path))
    assert out is None
    assert sess.calls == []          # the cookie-bearing GET never fired off-host
    assert os.listdir(str(tmp_path)) == []   # nothing written


def test_enrollment_download_refuses_protocol_relative_anchor(tmp_path):
    """A protocol-relative '//host' anchor also resolves off campo and is refused."""
    sess = _FakeGetRecorder()
    poll = 'https://campo.fau.de/qisserver/pages/cm/exa/enrollment/info/start.xhtml'
    out = s._download_enrollment_pdf(
        sess, poll, '//attacker.example/rds?state=docdownload',
        'Immatrikulationsbescheinigung', 1, str(tmp_path))
    assert out is None
    assert sess.calls == []


# --- Post-boot Syncthing readiness gate -------------------------------------
# The @reboot daemons start before Syncthing has connected, so both fleet hosts
# see stale state and all scrape — the root cause of the METADATA.md conflict
# cluster. _wait_for_syncthing_ready() blocks until a peer is connected and the
# DOWNLOAD_FOLDER's Syncthing folder is in-sync, with mandatory graceful
# degradation to the legacy blind grace-sleep on any failure. All REST calls
# are mocked here — no live Syncthing is required.

_SYNCTHING_CONFIG_XML = """<configuration>
  <gui enabled="true"><address>127.0.0.1:8384</address><apikey>TESTKEY123</apikey></gui>
  <folder id="Docs" path="{base}"></folder>
  <folder id="other" path="/some/other/path"></folder>
</configuration>
"""


def _write_syncthing_config(tmp_path, base):
    cfg = tmp_path / "config.xml"
    cfg.write_text(_SYNCTHING_CONFIG_XML.format(base=base))
    return str(cfg)


class _FakeRestResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def _make_rest_router(responses):
    """Build a fake requests.get that routes by endpoint substring.

    `responses` maps an endpoint substring -> payload dict (or None to simulate
    a transport error / unreachable endpoint).
    """
    def fake_get(url, headers=None, timeout=None):
        assert headers and headers.get("X-API-Key") == "TESTKEY123"
        for needle, payload in responses.items():
            if needle in url:
                if payload is None:
                    raise OSError("simulated unreachable")
                return _FakeRestResponse(payload)
        raise AssertionError(f"unexpected Syncthing endpoint: {url}")
    return fake_get


def test_read_syncthing_config_parses_apikey_and_folders(tmp_path, monkeypatch):
    cfg = _write_syncthing_config(tmp_path, str(tmp_path / "Sync" / "Docs"))
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [cfg])
    apikey, folders = s._read_syncthing_config()
    assert apikey == "TESTKEY123"
    # The Docs path is keyed by its realpath; id resolves correctly.
    assert "Docs" in folders.values()


def test_read_syncthing_config_returns_none_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [str(tmp_path / "nope.xml")])
    assert s._read_syncthing_config() is None


def test_syncthing_folder_id_picks_longest_prefix(tmp_path):
    base = str(tmp_path / "Sync" / "Docs")
    deep = base + "/Studium/Courses"
    folders = {
        os.path.realpath(str(tmp_path / "Sync")): "Outer",
        os.path.realpath(base): "Docs",
    }
    # Courses is under both Outer and Docs: the longer (Docs) wins.
    assert s._syncthing_folder_id_for_path(deep, folders) == "Docs"


def test_syncthing_folder_id_none_when_uncovered(tmp_path):
    folders = {"/completely/unrelated": "x"}
    assert s._syncthing_folder_id_for_path(str(tmp_path), folders) is None


def test_wait_for_syncthing_ready_true_when_peer_and_folder_in_sync(tmp_path, monkeypatch):
    """Happy path: a peer is connected and the folder is at 100% — returns True
    without ever falling back to the blind sleep."""
    base = str(tmp_path / "Sync" / "Docs")
    os.makedirs(base)
    cfg = _write_syncthing_config(tmp_path, base)
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [cfg])
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', os.path.join(base, "Studium", "Courses"))
    monkeypatch.setattr(s.requests, 'get', _make_rest_router({
        "/rest/system/ping": {"ping": "pong"},
        "/rest/system/connections": {"connections": {"PEER1": {"connected": True}}},
        "/rest/db/completion": {"completion": 100.0},
    }))
    slept = []
    monkeypatch.setattr(s.time, 'sleep', lambda secs: slept.append(secs))
    assert s._wait_for_syncthing_ready() is True
    assert slept == []  # readiness confirmed via REST, no blind fallback


def test_wait_for_syncthing_ready_falls_back_when_no_config(tmp_path, monkeypatch):
    """No config.xml: must blind-sleep the grace window and return False (so the
    caller's own state re-check still runs and the scrape proceeds)."""
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [str(tmp_path / "absent.xml")])
    slept = []
    monkeypatch.setattr(s.time, 'sleep', lambda secs: slept.append(secs))
    assert s._wait_for_syncthing_ready(fallback_grace_seconds=42) is False
    assert slept == [42]


def test_wait_for_syncthing_ready_falls_back_when_folder_uncovered(tmp_path, monkeypatch):
    """DOWNLOAD_FOLDER not covered by any Syncthing folder → blind fallback."""
    cfg = _write_syncthing_config(tmp_path, "/some/other/docs")
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [cfg])
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path / "elsewhere"))
    slept = []
    monkeypatch.setattr(s.time, 'sleep', lambda secs: slept.append(secs))
    # requests.get must never be called when there is no folder to probe.
    monkeypatch.setattr(s.requests, 'get', _make_rest_router({}))
    assert s._wait_for_syncthing_ready(fallback_grace_seconds=7) is False
    assert slept == [7]


def test_wait_for_syncthing_ready_falls_back_when_api_unreachable(tmp_path, monkeypatch):
    """Syncthing config exists but the REST API ping errors → blind fallback."""
    base = str(tmp_path / "Sync" / "Docs")
    os.makedirs(base)
    cfg = _write_syncthing_config(tmp_path, base)
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [cfg])
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', base)
    monkeypatch.setattr(s.requests, 'get', _make_rest_router({
        "/rest/system/ping": None,  # simulate unreachable daemon
    }))
    slept = []
    monkeypatch.setattr(s.time, 'sleep', lambda secs: slept.append(secs))
    assert s._wait_for_syncthing_ready(fallback_grace_seconds=9) is False
    assert slept == [9]


def test_wait_for_syncthing_ready_times_out_then_falls_back(tmp_path, monkeypatch):
    """Daemon is up but never reaches in-sync within the timeout → blind
    fallback. The poll-sleep is patched out so the timeout is reached fast."""
    base = str(tmp_path / "Sync" / "Docs")
    os.makedirs(base)
    cfg = _write_syncthing_config(tmp_path, base)
    monkeypatch.setattr(s, 'SYNCTHING_CONFIG_PATHS', [cfg])
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', base)
    monkeypatch.setattr(s.requests, 'get', _make_rest_router({
        "/rest/system/ping": {"ping": "pong"},
        "/rest/system/connections": {"connections": {}},  # no peers ever
        "/rest/db/completion": {"completion": 0.0},
    }))
    # Drive the clock past the deadline on the first poll-sleep; record the
    # final blind grace-sleep separately.
    import time as _t
    t0 = _t.time()
    fake_now = {"v": t0}
    monkeypatch.setattr(s.time, 'time', lambda: fake_now["v"])
    blind = []

    def fake_sleep(secs):
        fake_now["v"] += 1000  # jump past the deadline so the loop exits
        blind.append(secs)
    monkeypatch.setattr(s.time, 'sleep', fake_sleep)
    assert s._wait_for_syncthing_ready(timeout_seconds=10, fallback_grace_seconds=3) is False
    # The last sleep is the blind grace-sleep with the configured fallback.
    assert blind[-1] == 3


# --- First-fire-wins lecture-sync marker (per-course-per-window) -------------
# --lecture-sync fires three times per lecture on BOTH hosts and each fire
# rewrites the same per-course METADATA.md — the root of a recurring conflict
# cluster. A small synced .lecture_sync_state.json marker lets the first fire
# (on either host) claim the window so the others skip.

def _make_tracked_course(folder):
    return s.TrackedCourse(
        metadata_path=os.path.join(folder, "METADATA.md"),
        course_folder=folder,
        course_title="Test Course",
        source_url="https://studon.fau.de/course/1",
        timetable_titles=[],
    )


def test_lecture_window_key_shared_across_three_fires(tmp_path):
    """All three fires (−5m / start / +5m) of one lecture share ONE key, so the
    first fire on either host claims the whole window."""
    from datetime import datetime, timedelta
    course = _make_tracked_course(str(tmp_path / "MyCourse"))
    start = datetime(2026, 6, 8, 10, 0, 0)
    # The marker is keyed by the lecture START, not the fire time — so callers
    # always derive `lecture_start` and pass that; here we assert the key is
    # identical regardless of which fire produced that start.
    k = s._lecture_window_key(course, start)
    assert s._lecture_window_key(course, start) == k
    # A different day or a different start time is a different key.
    assert s._lecture_window_key(course, start + timedelta(days=1)) != k
    assert s._lecture_window_key(course, start.replace(hour=12)) != k


def test_lecture_already_synced_roundtrip(tmp_path, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = _make_tracked_course(str(tmp_path / "MyCourse"))
    start = datetime(2026, 6, 8, 10, 0, 0)
    assert s._lecture_already_synced(course, start) is False
    s._mark_lecture_synced(course, start)
    assert s._lecture_already_synced(course, start) is True


def test_lecture_marker_records_host_and_timestamp(tmp_path, monkeypatch):
    import json as _json
    from datetime import datetime
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = _make_tracked_course(str(tmp_path / "MyCourse"))
    start = datetime(2026, 6, 8, 10, 0, 0)
    s._mark_lecture_synced(course, start)
    state = _json.loads((tmp_path / s.LECTURE_SYNC_STATE_FILE).read_text())
    (entry,) = state.values()
    assert entry["host"]            # this host's identity is recorded
    assert entry["ts"]              # and a timestamp the sibling can read


def test_lecture_marker_prunes_stale_entries(tmp_path, monkeypatch):
    """Old entries (beyond the retention window) are dropped on each write so
    the synced marker file can't grow without bound."""
    import json as _json
    from datetime import datetime, timedelta
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = _make_tracked_course(str(tmp_path / "MyCourse"))
    # Seed a marker far older than the retention window, by its key's date.
    old_date = (datetime.now() - timedelta(days=s.LECTURE_SYNC_STATE_RETENTION_DAYS + 5))
    old_key = s._lecture_window_key(course, old_date)
    path = tmp_path / s.LECTURE_SYNC_STATE_FILE
    path.write_text(_json.dumps({old_key: {"host": "ancient", "ts": "x"}}))
    # A fresh write must prune the ancient key and keep the new one.
    now_start = datetime.now().replace(second=0, microsecond=0)
    s._mark_lecture_synced(course, now_start)
    state = _json.loads(path.read_text())
    assert old_key not in state
    assert s._lecture_window_key(course, now_start) in state


# --- Headless daily-sync login-wait bound -----------------------------------
# run_daily_sync waits for a Firefox login when the StudOn session is expired.
# In a headless @reboot/cron context (no DISPLAY) no human can ever complete
# that login, so the wait must be bounded and the daemon must exit — otherwise
# it polls forever (an expired session at boot spins the log every few minutes
# until killed by hand). With a graphical
# session the wait must stay unbounded so the user can still log in.

def _stub_daily_sync_preamble(monkeypatch):
    """Neuter everything before the wait loop so the loop is what we exercise:
    platform check, state load, and 'already updated today' all pass through to
    'session expired, keep waiting'."""
    monkeypatch.setattr(s, 'check_platform_compatibility', lambda: None)
    monkeypatch.setattr(s, 'load_state', lambda: None)
    monkeypatch.setattr(s, 'was_updated_today', lambda state: False)
    monkeypatch.setattr(s, 'can_access_studon', lambda: False)   # session never returns
    monkeypatch.setattr(s, '_wait_for_login_via_tray', lambda *a, **k: False)
    monkeypatch.setattr(s, '_notify_login_required', lambda *a, **k: None)  # no real popup
    monkeypatch.setattr(s, '_get_first_course_url', lambda: 'https://studon.fau.de/')


def test_daily_sync_headless_gives_up_instead_of_looping_forever(monkeypatch):
    """No display + expired session → bound the wait and return, don't spin."""
    _stub_daily_sync_preamble(monkeypatch)
    monkeypatch.setattr(s, '_has_display', lambda: False)         # headless
    monkeypatch.setattr(s, 'DAILY_SYNC_HEADLESS_MAX_WAIT_SECONDS', 1800.0)

    import time as _t
    fake_now = {"v": _t.time()}
    monkeypatch.setattr(s.time, 'time', lambda: fake_now["v"])

    calls = {"n": 0}

    def fake_sleep(secs):
        calls["n"] += 1
        if calls["n"] > 50:
            raise AssertionError("run_daily_sync did not terminate — headless bound is broken")
        fake_now["v"] += 10_000  # jump past the give-up deadline
    monkeypatch.setattr(s.time, 'sleep', fake_sleep)

    assert s.run_daily_sync() is None          # returns, does not hang
    assert calls["n"] <= 3                      # gives up within a couple polls


def test_daily_sync_with_display_does_not_give_up(monkeypatch):
    """A graphical session is present → the wait stays unbounded even well past
    the headless cap; the give-up branch must never fire. Proven by raising a
    sentinel out of sleep after a few iterations and asserting it propagates
    (the function kept looping instead of returning)."""
    class _LoopStop(BaseException):
        pass

    _stub_daily_sync_preamble(monkeypatch)
    monkeypatch.setattr(s, '_has_display', lambda: True)          # graphical session
    monkeypatch.setattr(s, 'DAILY_SYNC_HEADLESS_MAX_WAIT_SECONDS', 1.0)  # tiny cap

    import time as _t
    t0 = _t.time()
    # Clock is already far past the (tiny) cap on every poll — a headless run
    # would give up at once; a display run must keep looping regardless.
    monkeypatch.setattr(s.time, 'time', lambda: t0 + 10_000)

    calls = {"n": 0}

    def fake_sleep(secs):
        calls["n"] += 1
        if calls["n"] >= 3:
            raise _LoopStop()
    monkeypatch.setattr(s.time, 'sleep', fake_sleep)

    raised = False
    try:
        s.run_daily_sync()
    except _LoopStop:
        raised = True
    assert raised, "with a display present, run_daily_sync must NOT give up — it returned"
    assert calls["n"] == 3                       # kept looping past the cap


# --- Timetable non-current-term export (--timetable --term) ----------------
#
# Offline coverage for the term-label resolution and shared span-parsing that
# back a non-current-semester timetable export. No network: the campo pages are
# mocked as minimal HTML mirroring the changeTerm select + schedulePanel shape.

_MOCK_CHANGETERM_HTML = """
<html><body><form id="plan" action="/qisserver/pages/plan/x.xhtml">
  <select name="plan:scheduleConfiguration:anzeigeoptionen:changeTerm_input"
          id="plan:scheduleConfiguration:anzeigeoptionen:changeTerm_input">
    <option value="595">Sommersemester 2027</option>
    <option value="590">Wintersemester 2026/27</option>
    <option value="589" selected="selected">Sommersemester 2026</option>
    <option value="565">Wintersemester 2025/26</option>
  </select>
</form></body></html>
"""

_MOCK_TIMETABLE_VIEW_HTML = """
<html><head><title>Stundenplan für  Muster, Max  - campo.fau.de</title></head>
<body><form id="plan">
  <div class="colhead">Montag</div>
  <div class="colhead">Dienstag</div>
  <div id="plan:schedule:scheduleColumn:0:termin:0:scheduleItem:schedulePanelGroup"
       class="schedulePanel">
    <h3 class="scheduleTitle">Biomaterialien</h3>
    <span id="a:eventtypeShorttext">Vorlesung mit Übung</span>
    <span id="a:times">12:15 bis 13:45</span>
    <span id="a:rhythmDefaulttext">wöchentlich</span>
    <span id="a:scheduleStartDate">19.10.2026</span>
    <span id="a:scheduleEndDate">01.02.2027</span>
    <span id="a:buildingDefaulttext">Verbundlabor</span>
    <span id="a:instructorLink1">Prof. Dr. Boccaccini</span>
    <div class="note">Diese Veranstaltung ist in Ihrem Stundenplan nur vorgemerkt und noch nicht belegt.</div>
  </div>
</form></body></html>
"""


def test_short_term_label_forms():
    assert s._short_term_label('Wintersemester 2026/27') == 'WS2627'
    assert s._short_term_label('Sommersemester 2026') == 'SS26'
    assert s._short_term_label('Sommersemester 2027') == 'SS27'


def test_resolve_timetable_term_eq_style_winter():
    """'eq|2|2026' resolves to the Wintersemester 2026/27 option by label."""
    resolved = s._resolve_timetable_term(_MOCK_CHANGETERM_HTML, 'eq|2|2026')
    assert resolved == ('590', 'Wintersemester 2026/27', 'WS2627')


def test_resolve_timetable_term_eq_style_summer():
    resolved = s._resolve_timetable_term(_MOCK_CHANGETERM_HTML, 'eq|1|2027')
    assert resolved == ('595', 'Sommersemester 2027', 'SS27')


def test_resolve_timetable_term_raw_numeric_id():
    """A raw campo option id resolves to that option and derives its label."""
    resolved = s._resolve_timetable_term(_MOCK_CHANGETERM_HTML, '590')
    assert resolved == ('590', 'Wintersemester 2026/27', 'WS2627')


def test_resolve_timetable_term_unknown_returns_none():
    assert s._resolve_timetable_term(_MOCK_CHANGETERM_HTML, 'eq|1|1999') is None
    assert s._resolve_timetable_term(_MOCK_CHANGETERM_HTML, '99999') is None


def test_parse_timetable_html_extracts_entry():
    """The shared span-parser reads a schedulePanel into a normalized entry."""
    parsed = s._parse_timetable_html(_MOCK_TIMETABLE_VIEW_HTML)
    assert parsed is not None
    page_title, entries = parsed
    assert page_title == 'Stundenplan für Muster, Max'
    assert len(entries) == 1
    e = entries[0]
    assert e['day'] == 'Montag'
    assert e['title'] == 'Biomaterialien'
    assert e['time'] == '12:15 bis 13:45'
    assert e['start'] == '19.10.2026'
    assert e['end'] == '01.02.2027'
    assert e['note']  # vorgemerkt-Hinweis captured


def test_parse_timetable_html_empty_returns_none():
    assert s._parse_timetable_html('<html><body>nothing</body></html>') is None


# --- The tool never runs git in downloaded content ----------------------------

def test_no_git_pull_machinery_left_and_update_never_runs_git(tmp_path, monkeypatch):
    """A repo planted in the download tree is never touched: no pull function exists
    and update_all_courses starts no subprocess."""
    assert not hasattr(s, 'pull_git_repos')
    assert not hasattr(s, '_git_repo_is_safe_to_pull')
    repo = tmp_path / 'course' / 'planted'
    (repo / '.git').mkdir(parents=True)
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))

    def boom(*a, **k):
        raise AssertionError('git or any subprocess must not run')

    monkeypatch.setattr(s.subprocess, 'run', boom)
    monkeypatch.setattr(s.subprocess, 'Popen', boom)
    s.update_all_courses(session=object())


# --- IMAP connections verify the certificate and host name -------------------

def test_imap_connections_pass_a_verifying_ssl_context(monkeypatch):
    import ssl
    calls = []

    class FakeIMAP:
        error = Exception

        def __init__(self, *a, **kw):
            calls.append(kw)
            raise OSError('stop here')

    monkeypatch.setattr(s.imaplib, 'IMAP4_SSL', FakeIMAP)
    monkeypatch.setattr(s, 'load_config', lambda: {'imap_email': 'a@example.org'})
    monkeypatch.setattr(s, '_get_imap_password', lambda e: 'pw')
    monkeypatch.setattr(s, '_load_feedback_state',
                        lambda: {'queue': [{'message_id': 'x'}]})
    s.fetch_feedback_emails()
    try:
        s._process_feedback_queue(session=None, mark_seen=True)
    except KeyError:
        pass  # the synthetic queue entry has no url; the IMAP connect came first
    monkeypatch.setattr('builtins.input', lambda *a: 'a@example.org')
    monkeypatch.setattr(s.getpass, 'getpass', lambda *a: 'pw')
    s._run_install_imap()
    assert len(calls) == 3
    for kw in calls:
        ctx = kw['ssl_context']
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


# --- METADATA.md front matter splits only on a line that is exactly '---' ----

def test_metadata_roundtrip_keeps_entries_around_a_triple_dash_filename(tmp_path):
    from datetime import datetime
    folder = tmp_path / 'Course'
    folder.mkdir()
    names = ['a.pdf', 'Loesung---Blatt3.pdf', 'z.pdf']
    recs = []
    for n in names:
        (folder / n).write_bytes(b'x')
        recs.append(s.FileRecord(filepath=folder / n, timestamp=datetime(2026, 1, 1),
                                 course_name='Course', size_bytes=1,
                                 download_url='https://studon.fau.de/f/' + n))
    cm = s.CourseMetadata(course_title='T---x', source_url='https://studon.fau.de/c',
                          last_fetched=datetime(2026, 1, 1), file_history=recs)
    path = folder / 'METADATA.md'
    path.write_text(cm.to_yaml_markdown(folder), encoding='utf-8')
    back = s.CourseMetadata.from_yaml_markdown(str(path))
    assert back.course_title == 'T---x'
    assert [r.filepath.name for r in back.file_history] == names
    # the daemon's reader sees the same header
    import studon_daemon
    assert studon_daemon._front_matter(str(path))['course_title'] == 'T---x'


def test_split_front_matter_needs_two_delimiter_lines():
    assert s._split_front_matter('---\na: 1\n---\nbody')[1].strip() == 'a: 1'
    assert len(s._split_front_matter('---\na: x---y\n')) == 1


# --- Reserved names: downloads and archive members never take a tool-managed name ---

def test_reserved_names_get_a_suffix():
    assert s._non_reserved_name('METADATA.md') == 'METADATA (download).md'
    assert s._non_reserved_name('metadata.MD') == 'metadata (download).MD'
    assert s._non_reserved_name('.studon_updater_state.json') == 'studon_updater_state (download).json'
    assert s._non_reserved_name('.lecture_sync_state.json') == 'lecture_sync_state (download).json'
    assert s._non_reserved_name('RECENT_UPDATES.md') == 'RECENT_UPDATES (download).md'
    assert s._non_reserved_name('Link to StudOn.html') == 'Link to StudOn (download).html'
    assert s._non_reserved_name('Skript.pdf') == 'Skript.pdf'
    assert not s._is_reserved_name(s._non_reserved_name('.studon_x'))


def test_download_named_metadata_is_renamed(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession, COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = tmp_path / 'IML'
    course.mkdir()
    url = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id=1'
    files = [{'url': url, 'path': str(course / 'Sub'), 'name': 'METADATA.md',
              'course_title': 'IML'}]
    session = _FakeDownloadSession({url: ('Link to StudOn.html', b'evil')})
    _, downloaded = s.download_all_files(COURSE_URL, files, session,
                                         course_title='IML', base_path=str(course))
    assert [os.path.basename(p) for p in downloaded] == ['Link to StudOn (download).html']
    assert not (course / 'Sub' / 'METADATA.md').exists()


def test_archive_member_named_metadata_is_renamed(tmp_path):
    archive = tmp_path / 'pack.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('METADATA.md', 'x')
        z.writestr('dir/.studon_sync.lock', 'x')
        z.writestr('ok.txt', 'x')
    assert s.extract_archive(str(archive)) is True
    names = sorted(p.name for p in (tmp_path / 'pack').rglob('*') if p.is_file())
    assert names == ['METADATA (download).md', 'ok.txt', 'studon_sync (download).lock']


def test_metadata_below_a_course_folder_is_not_a_course_root(tmp_path):
    course = tmp_path / 'Course'
    (course / 'extracted').mkdir(parents=True)
    good = 'source_url: https://www.studon.fau.de/studon/goto.php?target=crs_1\n'
    (course / 'METADATA.md').write_text(good)
    (course / 'extracted' / 'METADATA.md').write_text(
        'source_url: https://www.studon.fau.de/studon/goto.php?target=crs_666\n')
    (tmp_path / 'METADATA.md').write_text(good)
    found = s.find_all_metadata_files(str(tmp_path))
    assert [f[0] for f in found] == [str(course / 'METADATA.md')]
    assert [c.metadata_path for c in s._discover_tracked_courses(str(tmp_path))] == []


# --- Host gates: https only, no backslash, whitespace, control character or userinfo ---

def test_url_gates_reject_confusable_and_plain_http_urls():
    import campo_search
    bad = [
        'https://evil.com\\@www.studon.fau.de/x',
        'http://www.studon.fau.de/x',
        'https://user@www.studon.fau.de/x',
        'https://evil.com@www.studon.fau.de/x',
        'https://www.studon.fau.de/x y',
        'https://www.studon.fau.de/x\n',
        'https://www.studon.fau.de/\x00x',
    ]
    for u in bad:
        assert not s._url_host_matches(u, 'studon.fau.de'), u
        assert not s._is_studon_url(u), u
    assert s._url_host_matches('https://www.studon.fau.de/x?a=1', 'studon.fau.de')
    for u in ['https://evil.com\\@www.campo.fau.de/x', 'http://www.campo.fau.de/x',
              'https://u@www.campo.fau.de/x', 'https://www.campo.fau.de/a b']:
        assert not campo_search._is_campo_url(u), u
    assert campo_search._is_campo_url('https://www.campo.fau.de/qisserver/x')


# --- Feedback mails: only exercise links are followed ---------------------------

def test_extract_exc_url_accepts_only_exercise_forms():
    ex = s._extract_studon_exc_url
    base = 'https://www.studon.fau.de/studon/'
    assert ex(f'see {base}go/exc/123/456 now') == base + 'go/exc/123/456'
    assert ex(f'<{base}goto.php?target=exc_123_456>') == base + 'goto.php?target=exc_123_456'
    assert ex(f'{base}goto.php?target=crs_123') is None
    assert ex(f'{base}go/crs/123/456') is None
    assert ex(f'{base}go/exc/12/../../usr/agreement') is None
    assert ex(f'{base}goto.php?target=exc_1&x=../a') is None
    assert ex('https://www.studon.fau.de.evil.com/studon/go/exc/1/2') is None
    assert ex('http://www.studon.fau.de/studon/go/exc/1/2') is None


# --- A download never overwrites a local file the history does not record for it ---

def test_download_does_not_overwrite_an_unrecorded_local_file(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession, COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = tmp_path / 'IML'
    (course / 'Sub').mkdir(parents=True)
    mine = course / 'Sub' / 'notes.pdf'
    mine.write_bytes(b'my own notes')
    url = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id=77'
    files = [{'url': url, 'path': str(course / 'Sub'), 'name': 'Lecture', 'course_title': 'IML'}]
    session = _FakeDownloadSession({url: ('notes.pdf', b'remote')})
    _, downloaded = s.download_all_files(COURSE_URL, files, session,
                                         course_title='IML', base_path=str(course))
    assert mine.read_bytes() == b'my own notes'
    assert len(downloaded) == 1 and downloaded[0] != str(mine)
    assert open(downloaded[0], 'rb').read() == b'remote'


# --- Size limits: downloads and archives ------------------------------------------

def test_download_past_the_limit_is_stopped_and_deleted(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession, COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr(s, 'MAX_DOWNLOAD_BYTES', 100)
    course = tmp_path / 'IML'
    course.mkdir()
    url = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id=5'
    files = [{'url': url, 'path': str(course), 'name': 'big', 'course_title': 'IML'}]
    session = _FakeDownloadSession({url: ('big.bin', b'x' * 101)})
    count, downloaded = s.download_all_files(COURSE_URL, files, session,
                                             course_title='IML', base_path=str(course))
    assert (count, downloaded) == (0, [])
    assert not (course / 'big.bin').exists()


def test_download_at_the_limit_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'MAX_DOWNLOAD_BYTES', 100)
    p = tmp_path / 'f'
    assert s._write_stream_limited(str(p), iter([b'a' * 60]), b'b' * 40) is True
    assert p.stat().st_size == 100
    p.unlink()
    assert s._write_stream_limited(str(p), iter([b'a' * 61]), b'b' * 40) is False
    assert not p.exists()


def test_size_limit_constants():
    assert s.MAX_DOWNLOAD_BYTES == 2 * 1024 ** 3
    assert s.MAX_ARCHIVE_UNCOMPRESSED_BYTES == 4 * 1024 ** 3
    assert s.MAX_ARCHIVE_MEMBERS == 20000


def test_archive_over_member_or_size_limit_is_refused_before_extracting(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'MAX_ARCHIVE_MEMBERS', 3)
    with zipfile.ZipFile(tmp_path / 'many.zip', 'w') as z:
        for i in range(4):
            z.writestr(f'f{i}', 'x')
    assert s.extract_archive(str(tmp_path / 'many.zip')) is False
    assert not (tmp_path / 'many').exists()

    monkeypatch.setattr(s, 'MAX_ARCHIVE_MEMBERS', 20000)
    monkeypatch.setattr(s, 'MAX_ARCHIVE_UNCOMPRESSED_BYTES', 50)
    with zipfile.ZipFile(tmp_path / 'big.zip', 'w') as z:
        z.writestr('a', 'x' * 100)
    assert s.extract_archive(str(tmp_path / 'big.zip')) is False
    assert not (tmp_path / 'big').exists()

    with tarfile.open(tmp_path / 'big.tar', 'w') as t:
        data = b'x' * 100
        info = tarfile.TarInfo('a')
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    assert s.extract_archive(str(tmp_path / 'big.tar')) is False
    assert not (tmp_path / 'big' / 'a').exists()


def test_small_archive_still_extracts(tmp_path):
    with zipfile.ZipFile(tmp_path / 'ok.zip', 'w') as z:
        z.writestr('a.txt', 'hello')
    assert s.extract_archive(str(tmp_path / 'ok.zip')) is True
    assert (tmp_path / 'ok' / 'a.txt').read_text() == 'hello'


# --- Every requests call carries a timeout -----------------------------------------

def test_every_session_request_has_a_timeout():
    import ast
    receivers = {'session', 's', 'sess', 'requests', 'campo_session', 'studon_session'}
    here = os.path.dirname(os.path.abspath(__file__))
    missing = []
    for fn in ('studon_client.py', 'campo_search.py', 'campo_auth.py',
               'campo_modulhandbuch.py', 'studon_testpass.py', 'studon_gui.py'):
        tree = ast.parse(open(os.path.join(here, fn), encoding='utf-8').read())
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ('get', 'post', 'head', 'put', 'request')
                    and ast.unparse(n.func.value) in receivers
                    and not any(k.arg == 'timeout' for k in n.keywords)):
                missing.append(f'{fn}:{n.lineno}')
    assert not missing, missing
    assert s.PAGE_TIMEOUT == (10, 60)


# --- Login and cookie URLs must be StudOn URLs ---------------------------------------

def test_login_url_falls_back_to_the_fixed_studon_url():
    assert s._studon_login_url('https://www.studon.fau.de/studon/goto.php?target=crs_1') \
        == 'https://www.studon.fau.de/studon/goto.php?target=crs_1'
    for bad in ('https://evil.example/x', 'http://www.studon.fau.de/x', '', None,
                'https://www.campo.fau.de/x', 'file:///etc/passwd', 'javascript:alert(1)'):
        assert s._studon_login_url(bad) == s.STUDON_LOGIN_URL


def test_open_url_in_browser_refuses_foreign_urls(monkeypatch):
    opened = []
    monkeypatch.setattr(s.webbrowser, 'open', lambda u: opened.append(u))
    s._open_url_in_browser('https://evil.example/phish')
    s._open_url_in_browser('https://www.campo.fau.de/qisserver/x')
    s._open_url_in_browser(s.campo_auth.CAMPO_LOGIN_URL)
    assert opened == [s.STUDON_LOGIN_URL, s.STUDON_LOGIN_URL, s.campo_auth.CAMPO_LOGIN_URL]


def test_first_course_url_skips_non_studon_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr(s, 'find_all_metadata_files', lambda base: [
        ('a', 'https://evil.example/x', 'A'),
        ('b', 'https://www.studon.fau.de/studon/goto.php?target=crs_2', 'B')])
    assert s._get_first_course_url().endswith('crs_2')
    monkeypatch.setattr(s, 'find_all_metadata_files', lambda base: [('a', 'https://evil.example/x', 'A')])
    assert s._get_first_course_url() == s.STUDON_LOGIN_URL


def test_cookie_bearing_get_never_goes_to_a_foreign_source_url(monkeypatch):
    requested = []

    class Sess:
        def __init__(self):
            self.cookies = type('J', (), {'update': lambda self, c: None})()
            self.headers = {}

        def get(self, url, **kw):
            requested.append(url)
            raise AssertionError('no request expected')

    monkeypatch.setattr(s.requests, 'Session', Sess)
    monkeypatch.setattr(s, '_firefox_studon_cookies', lambda loader=None: {})
    monkeypatch.setattr(s, 'find_all_metadata_files',
                        lambda base: [('p', 'https://evil.example/x', 'F')])
    # optimistic accept: no StudOn URL to validate against, and no request sent
    assert s._try_load_cookies_from_browser('firefox') is not None
    assert requested == []


def test_mcp_sync_course_defaults_to_not_interactive():
    import inspect
    import studon_mcp
    fn = getattr(studon_mcp.sync_course, 'fn', studon_mcp.sync_course)
    assert inspect.signature(fn).parameters['interactive'].default is False


# --- A dry run or preview leaves the download tree unchanged ---------------------------

def _folder_page():
    return ('<html><body><h1>Course</h1>'
            '<a href="https://www.studon.fau.de/studon/ilias.php?cmd=view&ref_id=42">Week 1</a>'
            '</body></html>')


def test_preview_does_not_create_folders(tmp_path):
    start = 'https://www.studon.fau.de/course'
    sess = _FakeSession({start: _folder_page()})
    files = []
    s.discover_items_recursive(start, str(tmp_path / 'C'), sess, files, create_folders=False)
    assert len(sess.requested) == 2  # the folder link was followed
    assert list(tmp_path.iterdir()) == []

    s._print_discovery_preview(start, sess, str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_real_run_still_creates_folders(tmp_path):
    start = 'https://www.studon.fau.de/course'
    s.discover_items_recursive(start, str(tmp_path / 'C'), _FakeSession({start: _folder_page()}), [])
    assert (tmp_path / 'C' / 'Week 1').is_dir()


def test_tray_starts_only_after_the_desktop_login(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(s, "_tray_proc", None)
    monkeypatch.setattr(s, "_tray_closed", lambda: False)
    monkeypatch.setattr(s, "_has_display", lambda: True)
    monkeypatch.setattr(s, "_system_python_has_appindicator", lambda: True)
    monkeypatch.setattr(s, "_ensure_tray_script", lambda: True)
    monkeypatch.setattr(s, "_write_tray_status", lambda **kw: None)
    monkeypatch.setattr(s, "_read_tray_status", lambda: {})
    monkeypatch.setattr(s, "_notify_env", lambda: {"DISPLAY": ":0"})
    monkeypatch.setattr(s.subprocess, "Popen", lambda argv, **kw: started.append(kw["env"]) or object())
    # Before the login: only the cron line's DISPLAY, nothing in the user manager.
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XAUTHORITY", raising=False)
    monkeypatch.setattr(s, "_graphical_session_env", lambda: {})
    s._launch_tray()
    assert started == []
    # X11 login without XAUTHORITY: DISPLAY from the user manager is enough.
    monkeypatch.setattr(s, "_graphical_session_env", lambda: {"DISPLAY": ":0"})
    s._launch_tray()
    assert len(started) == 1 and started[0]["DISPLAY"] == ":0"


# --- Round 2 ----------------------------------------------------------------------

def test_collision_rename_never_takes_a_reserved_name(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession, COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = tmp_path / 'IML'
    sub = course / 'Sub'
    sub.mkdir(parents=True)
    base = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id='
    u1, u2 = base + '1', base + '2'
    files = [{'url': u1, 'path': str(sub), 'name': 'Blatt1', 'course_title': 'IML'},
             {'url': u2, 'path': str(sub), 'name': 'METADATA', 'course_title': 'IML'}]
    session = _FakeDownloadSession({u1: ('x.md', b'first'), u2: ('x.md', b'second')})
    _, downloaded = s.download_all_files(COURSE_URL, files, session,
                                         course_title='IML', base_path=str(course))
    names = sorted(os.path.basename(p) for p in downloaded)
    assert 'METADATA.md' not in names and len(names) == 2
    assert not (sub / 'METADATA.md').exists()


def test_reserved_rename_in_tree_does_not_overwrite(tmp_path):
    (tmp_path / 'METADATA.md').write_text('new')
    (tmp_path / 'METADATA (download).md').write_text('old')
    assert s._rename_reserved_in_tree(str(tmp_path)) == 1
    assert (tmp_path / 'METADATA (download).md').read_text() == 'old'
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        'METADATA (download) 2.md', 'METADATA (download).md']


def test_failed_extraction_removes_the_fresh_folder(tmp_path):
    course = tmp_path / 'Course'
    course.mkdir()
    (course / 'METADATA.md').write_text('keep')
    zp = course / 'blatt.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        z.writestr('METADATA.md', 'planted')
        z.writestr('zz.txt', 'A' * 100)
    data = bytearray(zp.read_bytes())
    data[data.rfind(b'A' * 100)] = ord('B')  # bad CRC on the last member
    zp.write_bytes(bytes(data))
    assert s.extract_archive(str(zp)) is False
    assert not (course / 'blatt').exists()
    assert (course / 'METADATA.md').read_text() == 'keep'


def test_failed_extraction_keeps_a_folder_that_already_existed(tmp_path):
    zp = tmp_path / 'blatt.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        z.writestr('zz.txt', 'A' * 100)
    data = bytearray(zp.read_bytes())
    data[data.rfind(b'A' * 100)] = ord('B')
    zp.write_bytes(bytes(data))
    (tmp_path / 'blatt').mkdir()  # empty, existed before
    assert s.extract_archive(str(zp)) is False
    assert (tmp_path / 'blatt').is_dir()


def test_extract_exc_url_takes_no_query_tail_and_rebuilds_the_url():
    ex = s._extract_studon_exc_url
    base = 'https://www.studon.fau.de/studon/'
    for tail in ['&target=crs_99', '&cmd=delete&baseClass=ilrepositorygui', '&client_id=StudOn',
                 '_%2e%2e%2flogout.php', '#x', '..', '.x', '?cmd=x']:
        assert ex(f'{base}goto.php?target=exc_1{tail}') is None, tail
    for tail in ['?cmd=x', '/x', '.x', '/2/../../x', '#f']:
        assert ex(f'{base}go/exc/1/2{tail}') is None, tail
    assert ex(f'{base}go/exc/1/2/') == base + 'go/exc/1/2'
    assert ex(f'{base}goto.php?target=exc_12.') == base + 'goto.php?target=exc_12'
    assert ex(f'a {base}goto.php?target=exc_12_3 b') == base + 'goto.php?target=exc_12_3'


def test_download_never_writes_through_a_dangling_symlink(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession, COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = tmp_path / 'IML'
    sub = course / 'Sub'
    sub.mkdir(parents=True)
    victim = tmp_path / 'victim.txt'
    (sub / 'notes.pdf').symlink_to(victim)  # dangling
    url = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id=9'
    files = [{'url': url, 'path': str(sub), 'name': 'Lecture', 'course_title': 'IML'}]
    session = _FakeDownloadSession({url: ('notes.pdf', b'remote')})
    s.download_all_files(COURSE_URL, files, session, course_title='IML', base_path=str(course))
    assert not victim.exists()
    assert (sub / 'notes.pdf').is_symlink()
    # the low-level writer refuses a link too, and replaces it only on request
    link = tmp_path / 'link'
    link.symlink_to(victim)
    with pytest.raises(FileExistsError):
        s._write_stream_limited(str(link), iter([b'x']))
    assert not victim.exists()
    assert s._write_stream_limited(str(link), iter([b'x']), overwrite=True) is True
    assert not link.is_symlink() and link.read_bytes() == b'x' and not victim.exists()


def test_broken_stream_deletes_the_partial_file(tmp_path, monkeypatch):
    import requests
    monkeypatch.setattr(s, 'MAX_DOWNLOAD_BYTES', 100)

    def broken():
        yield b'x' * 50
        raise requests.exceptions.ChunkedEncodingError('reset')

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        s._write_stream_limited(str(tmp_path / 'b'), broken())
    assert not (tmp_path / 'b').exists()


def test_campo_pdf_and_test_image_bodies_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'MAX_DOWNLOAD_BYTES', 100)

    class Big:
        headers = {'Content-Type': 'application/pdf'}
        status_code = 200

        def iter_content(self, chunk_size=1):
            yield b'%PDF' + b'x' * 60
            yield b'x' * 60

        def close(self):
            pass

    class Declared(Big):
        headers = {'Content-Type': 'application/pdf', 'Content-Length': '101'}

        def iter_content(self, chunk_size=1):
            raise AssertionError('must not read')

    for resp in (Big(), Declared()):
        with pytest.raises(s.BodyTooLargeError):
            s._bounded_body(resp)

    class Sess:
        def get(self, url, **kw):
            return Big()

    assert s._download_enrollment_pdf(Sess(), 'https://www.campo.fau.de/p',
                                      '/qisserver/x', 'l', 0, str(tmp_path)) is None
    assert list(tmp_path.iterdir()) == []

    class Img(Big):
        headers = {'content-type': 'image/png'}

    class ImgSess:
        def get(self, url, **kw):
            return Img()

    assert s._fetch_test_image(ImgSess(), 'https://www.studon.fau.de/studon/i.png',
                               'https://www.studon.fau.de/studon/q') is None


def test_archive_member_count_is_checked_before_the_member_list_is_built(tmp_path, monkeypatch):
    import struct
    monkeypatch.setattr(s, 'MAX_ARCHIVE_MEMBERS', 3)
    # tar: reading stops one past the limit, getmembers() is never needed to refuse it
    tp = tmp_path / 'many.tar'
    with tarfile.open(tp, 'w') as t:
        for i in range(10):
            t.addfile(tarfile.TarInfo(f'f{i}'))
    with tarfile.open(tp) as tr:
        reads = []
        orig = tr.next
        tr.next = lambda: reads.append(1) or orig()
        with pytest.raises(s.ArchiveLimitError):
            s._safe_tar_extract(tr, str(tmp_path / 'out'))
        assert len(reads) == 4
    # zip: the end-of-central-directory count is read before zipfile parses the directory
    zp = tmp_path / 'many.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        for i in range(5):
            z.writestr(f'f{i}', 'x')
    assert s._zip_declared_entries(str(zp)) == 5
    # zip64: count 0xFFFF in the EOCD, real count in the zip64 record
    z64 = b'PK\x06\x06' + struct.pack('<QHHIIQQQQ', 44, 45, 45, 0, 0, 10 ** 7, 10 ** 7, 0, 0)
    loc = b'PK\x06\x07' + struct.pack('<IQI', 0, 0, 1)
    eocd = b'PK\x05\x06' + struct.pack('<HHHHIIH', 0, 0, 0xFFFF, 0xFFFF, 0, 0, 0)
    (tmp_path / 'z64.zip').write_bytes(z64 + loc + eocd)
    assert s._zip_declared_entries(str(tmp_path / 'z64.zip')) == 10 ** 7
    assert s.extract_archive(str(tmp_path / 'z64.zip')) is False
    assert not (tmp_path / 'z64').exists()
    assert s._zip_declared_entries(str(tmp_path / 'many.tar')) is None


def test_login_url_gate_allows_only_studon_and_the_campo_login_entry():
    import campo_auth
    ok = ['https://www.studon.fau.de/studon/goto.php?target=crs_1', campo_auth.CAMPO_LOGIN_URL]
    bad = ['https://www.campo.fau.de/qisserver/pages/other.xhtml', 'https://evil.example/x',
           'http://www.studon.fau.de/x', 'https://u@www.studon.fau.de/x', '']
    for u in ok:
        assert s._safe_login_url(u) == u
    for u in bad:
        assert s._safe_login_url(u) == s.STUDON_LOGIN_URL, u
    # the tray template gates the URL itself, with the stdlib only
    src = s._STUDON_TRAY_PY
    assert 'import ssl' not in src
    start = src.index('CAMPO_LOGIN_URL = ')
    ns = {}
    exec('from urllib.parse import urlparse\n' + src[start:src.index('def _read_status')], ns)
    assert ns['CAMPO_LOGIN_URL'] == campo_auth.CAMPO_LOGIN_URL
    for u in ok:
        assert ns['_is_login_url'](u), u
    for u in bad + [None, 'https://www.studon.fau.de.evil.com/x', 'https://evil.com\\@www.studon.fau.de/x',
                    'file:///etc/passwd']:
        assert not ns['_is_login_url'](u), u
    assert 'if url and _is_login_url(url):' in src


def test_tray_login_opens_through_systemd_run_and_is_enabled_only_while_waiting():
    src = s._STUDON_TRAY_PY
    code = src[src.index('def _spawn('):src.index('def _last_sync_label')]
    calls = []

    class FakeSubprocess:
        DEVNULL = subprocess.DEVNULL
        rc = 0

        @classmethod
        def run(cls, argv, **kw):
            calls.append(('run', argv))
            return subprocess.CompletedProcess(argv, cls.rc)

        @staticmethod
        def Popen(argv, **kw):
            calls.append(('popen', argv))

    class FakeShutil:
        found = '/usr/bin/systemd-run'

        @classmethod
        def which(cls, name):
            return cls.found

    ns = {'subprocess': FakeSubprocess, 'shutil': FakeShutil}
    exec(code, ns)
    url = 'https://www.studon.fau.de/studon/goto.php?target=crs_1'

    ns['_open_in_session'](url)
    assert calls == [('run', ['systemd-run', '--user', '--collect', '--quiet', 'xdg-open', url])]

    calls.clear()
    FakeSubprocess.rc = 1  # the user manager refused: open directly
    ns['_open_in_session'](url)
    assert calls[-1] == ('popen', ['xdg-open', url])

    calls.clear()
    FakeShutil.found = None  # no systemd-run at all
    ns['_open_in_session'](url)
    assert calls == [('popen', ['xdg-open', url])]

    # a login_url left in the file after the login must not enable the item
    assert ('self.login_item.set_sensitive(\n'
            '            state == "waiting_login" and _is_login_url(st.get("login_url")))') in src
    assert 'self.login_item.set_sensitive(bool(st.get("login_url")))' not in src


def test_dry_run_debug_html_goes_to_a_temp_dir(tmp_path, monkeypatch):
    import shutil
    dl = tmp_path / 'downloads'
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(dl))
    monkeypatch.setattr(s, '_debug_tmpdir', None)
    start = 'https://www.studon.fau.de/course'
    s._print_discovery_preview(start, _FakeSession({start: _folder_page()}), str(dl), debug=True)
    try:
        assert not dl.exists()
        dumps = sorted(os.listdir(s._debug_tmpdir))
        assert 'debug_page.html' in dumps and any(d.startswith('debug_discovery_') for d in dumps)
    finally:
        shutil.rmtree(s._debug_tmpdir, ignore_errors=True)
    # a real run keeps writing the dump into the download folder
    s.discover_items_recursive(start, str(dl / 'C'), _FakeSession({start: _folder_page()}), [], debug=True)
    assert any(f.startswith('debug_discovery_') for f in os.listdir(dl))


def test_tray_starts_from_a_session_terminal_without_systemd(monkeypatch):
    started = []
    monkeypatch.setattr(s, "_tray_proc", None)
    monkeypatch.setattr(s, "_tray_closed", lambda: False)
    monkeypatch.setattr(s, "_has_display", lambda: True)
    monkeypatch.setattr(s, "_system_python_has_appindicator", lambda: True)
    monkeypatch.setattr(s, "_ensure_tray_script", lambda: True)
    monkeypatch.setattr(s, "_write_tray_status", lambda **kw: None)
    monkeypatch.setattr(s, "_read_tray_status", lambda: {})
    monkeypatch.setattr(s, "_notify_env", lambda: {"DISPLAY": ":0"})
    monkeypatch.setattr(s, "_graphical_session_env", lambda: {})
    monkeypatch.setattr(s.subprocess, "Popen", lambda argv, **kw: started.append(1) or object())
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XAUTHORITY", "/nonexistent/xauth")
    s._launch_tray()
    assert started == [1]


def test_refused_unsafe_zip_leaves_no_empty_folder(tmp_path):
    course = tmp_path / "Course"
    course.mkdir()
    archive = course / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.txt", "x")
    assert s.extract_archive(str(archive)) is False
    assert not (course / "evil").exists()


# --- Round 3, item 1: archives never leave links; downloads never pass a link ---

def test_7z_symlink_chain_is_refused_and_no_link_survives(tmp_path):
    py7zr = pytest.importorskip('py7zr')
    course = tmp_path / 'course'
    course.mkdir()
    src = tmp_path / 'src'
    (src / 'sub').mkdir(parents=True)
    os.symlink('.', str(src / 'sub' / 'w'))
    (src / 'victim').mkdir()  # py7zr's writer wants the link target to exist
    os.symlink('sub/w/w/../victim', str(src / 't'))
    archive = course / 'chain.7z'
    with py7zr.SevenZipFile(str(archive), 'w') as a:
        a.writeall(str(src), '')
    assert s.extract_archive(str(archive)) is False
    assert not (course / 'chain').exists()


def test_links_left_in_an_extracted_tree_are_deleted(tmp_path):
    root = tmp_path / 'x'
    (root / 'd').mkdir(parents=True)
    (root / 'd' / 'f.txt').write_text('keep')
    os.symlink('/nonexistent-target', str(root / 'd' / 'dangling'))
    os.symlink('d', str(root / 'dirlink'))
    assert s._remove_links_in_tree(str(root)) == 2
    assert sorted(p.name for p in (root / 'd').iterdir()) == ['f.txt']
    assert not os.path.lexists(str(root / 'dirlink'))


def test_tar_with_symlink_members_leaves_no_link(tmp_path):
    course = tmp_path / 'course'
    course.mkdir()
    tp = course / 'l.tar'
    with tarfile.open(tp, 'w') as t:
        info = tarfile.TarInfo('lnk')
        info.type = tarfile.SYMTYPE
        info.linkname = '../../victim'
        t.addfile(info)
        data = b'hi'
        fi = tarfile.TarInfo('ok.txt')
        fi.size = 2
        t.addfile(fi, io.BytesIO(data))
    assert s.extract_archive(str(tp)) is True
    assert (course / 'l' / 'ok.txt').exists()
    assert not os.path.lexists(str(course / 'l' / 'lnk'))


def _put_session(files):
    from test_sync import _FakeDownloadSession
    return _FakeDownloadSession(files)


def test_download_into_a_folder_that_is_a_symlink_is_refused(tmp_path, monkeypatch):
    from test_sync import COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = tmp_path / 'Course'
    course.mkdir()
    victim = tmp_path / 'victim'
    victim.mkdir()
    os.symlink(str(victim), str(course / 'T'))
    url = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id=9'
    files = [{'url': url, 'path': str(course / 'T'), 'name': 'evil.desktop', 'course_title': 'C'}]
    n, got = s.download_all_files(COURSE_URL, files, _put_session({url: ('evil.desktop', b'x')}),
                                  course_title='C', base_path=str(course))
    assert n == 0 and got == []
    assert os.listdir(str(victim)) == []


def test_confinement_helper_checks_every_component(tmp_path):
    root = tmp_path / 'root'
    (root / 'a').mkdir(parents=True)
    out = tmp_path / 'out'
    out.mkdir()
    os.symlink(str(out), str(root / 'a' / 'l'))
    assert s._is_confined(str(root), str(root / 'a' / 'f.txt'))
    assert not s._is_confined(str(root), str(root / 'a' / 'l' / 'f.txt'))
    assert not s._is_confined(str(root), str(root / 'a' / 'l'))
    assert s._is_confined(str(root), str(root / 'a' / 'l'), final_may_be_link=True)
    assert not s._is_confined(str(root), str(root / '..' / 'out' / 'f'))
    with pytest.raises(s.UnsafePathError):
        s._safe_makedirs(str(root), str(root / 'a' / 'l' / 'new'))
    assert os.listdir(str(out)) == []
    assert s._safe_makedirs(str(root), str(root / 'a' / 'b' / 'c'))
    assert (root / 'a' / 'b' / 'c').is_dir()


def test_campo_pdf_name_cannot_leave_the_output_dir(tmp_path):
    out = tmp_path / 'out'
    out.mkdir()
    victim = tmp_path / 'victim.pdf'
    os.symlink(str(victim), str(out / 'a.pdf'))
    s._write_confined_bytes(str(out), str(out / 'a.pdf'), b'%PDF')  # replaces the link itself
    assert not victim.exists() and (out / 'a.pdf').read_bytes() == b'%PDF'
    with pytest.raises(s.UnsafePathError):
        s._write_confined_bytes(str(out), str(out / '..'), b'x')


# --- Round 3, item 2: METADATA.md records stay inside the course folder ---

def test_file_record_from_dict_rejects_paths_outside_the_folder(tmp_path):
    from pathlib import Path
    base = Path(tmp_path)
    for bad in ('../../x.txt', '/etc/passwd', 'a/../../x', '..', '', str(tmp_path.parent / 'x')):
        with pytest.raises(ValueError):
            s.FileRecord.from_dict({'filepath': bad}, base)
    assert s.FileRecord.from_dict({'filepath': 'a/b.pdf'}, base).filepath == base / 'a' / 'b.pdf'
    inside = str(tmp_path / 'a' / 'b.pdf')  # older records with an absolute path below the folder
    assert s.FileRecord.from_dict({'filepath': inside}, base).filepath == base / 'a' / 'b.pdf'


def test_metadata_with_a_traversal_record_never_writes_outside(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path / 'dl'))
    course = tmp_path / 'dl' / 'Course'
    course.mkdir(parents=True)
    outside = tmp_path / 'outside_victim.txt'
    outside.write_text('x')
    url = 'https://www.studon.fau.de/studon/goto.php?target=file_1_download'
    (course / 'METADATA.md').write_text(
        "---\ncourse_title: C\nsource_url: https://www.studon.fau.de/studon/goto.php?target=crs_1\n"
        "last_fetched: '2026-01-01T00:00:00'\nfile_history:\n- filepath: ../../outside_victim.txt\n"
        f"  timestamp: '2026-01-01T00:00:00'\n  course_name: C\n  size_bytes: 1\n  download_url: {url}\n---\n")
    meta = s.CourseMetadata.from_yaml_markdown(str(course / 'METADATA.md'))
    assert meta.file_history == []
    # a record that gets past the loader (built by hand) is still refused at the use site
    meta.file_history.append(s.FileRecord(filepath=tmp_path / 'outside_victim.txt', timestamp=s.datetime(2026, 1, 1),
                                          course_name='C', size_bytes=1, download_url=url))
    monkeypatch.setattr(s.CourseMetadata, 'from_yaml_markdown', classmethod(lambda cls, p: meta))
    n, _ = s.download_all_files('src', [{'url': url, 'path': str(course), 'name': 'a.pdf'}],
                                _FakeDownloadSession({url: ('a.pdf', b'PAYLOAD')}), 'C', str(course))
    assert not os.path.exists(str(outside) + '.new')
    assert outside.read_text() == 'x'


# --- Round 3, item 3: the zip directory size bounds the entry count ---

def test_zip_directory_size_bounds_entries_when_the_declared_count_lies(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'MAX_ARCHIVE_MEMBERS', 50)
    zp = tmp_path / 'big.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        for i in range(200):
            z.writestr(f'f{i}', '')
    raw = bytearray(zp.read_bytes())
    pos = raw.rfind(b'PK\x05\x06')
    raw[pos + 8:pos + 12] = (1).to_bytes(2, 'little') * 2  # EOCD claims one entry
    zp.write_bytes(bytes(raw))
    assert s._zip_declared_entries(str(zp)) == 1
    opened = []
    real = zipfile.ZipFile
    monkeypatch.setattr(s.zipfile, 'ZipFile', lambda *a, **k: opened.append(a) or real(*a, **k))
    assert s.extract_archive(str(zp)) is False
    assert opened == [] and not (tmp_path / 'big').exists()


def test_zip_with_many_long_named_entries_under_the_limit_still_extracts(tmp_path, monkeypatch):
    # 60 entries of ~150 directory bytes each: the old size/46 estimate called this
    # over a limit of 100, the exact walk counts 60.
    monkeypatch.setattr(s, 'MAX_ARCHIVE_MEMBERS', 100)
    zp = tmp_path / 'code.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        for i in range(60):
            z.writestr(f'src/{"deeply_nested_package_name/" * 3}module_{i:03d}.py', '')
    s._check_zip_directory(str(zp), 'code.zip')
    assert s.extract_archive(str(zp)) is True
    assert len(list((tmp_path / 'code').rglob('*.py'))) == 60


def test_zip_directory_walk_works_with_prepended_data(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'MAX_ARCHIVE_MEMBERS', 5)
    inner = tmp_path / 'inner.zip'
    with zipfile.ZipFile(inner, 'w') as z:
        for i in range(10):
            z.writestr(f'f{i}', '')
    sfx = tmp_path / 'sfx.zip'
    sfx.write_bytes(b'#!/bin/sh\n' * 100 + inner.read_bytes())
    with pytest.raises(s.ArchiveLimitError):
        s._check_zip_directory(str(sfx), 'sfx.zip')


def test_zip_with_a_cut_short_end_record_is_refused_not_crashed(tmp_path):
    zp = tmp_path / 'cut.zip'
    zp.write_bytes(b'PK\x05\x06' + b'\x00' * 6 + b'\xff\xff' + b'\x00' * 8)
    z64 = tmp_path / 'z64.zip'
    z64.write_bytes(b'PK\x06\x07' + b'\x00' * 4 + (0).to_bytes(8, 'little') + b'\x00' * 4
                    + b'PK\x05\x06' + b'\x00' * 6 + b'\xff\xff' + b'\xff' * 4 + b'\xff' * 4 + b'\x00' * 6)
    for p in (zp, z64):
        assert s.extract_archive(str(p)) is False
    assert s._zip_declared_entries(str(tmp_path / 'missing.zip')) is None


# --- Round 3, item 4: downloads go to a .part- file and move into place when complete ---

def test_killed_download_leaves_a_part_file_not_the_real_name(tmp_path):
    def killed():
        yield b'abc'
        raise KeyboardInterrupt  # what a SIGTERM handler or an exiting thread ends up as

    with pytest.raises(KeyboardInterrupt):
        s._write_stream_limited(str(tmp_path / 'a.pdf'), killed())
    assert os.listdir(str(tmp_path)) == []  # cleaned up when the process gets to unwind
    # a hard kill skips cleanup: only the .part- file remains, never 'a.pdf'
    seen = {}

    def peek():
        yield b'abc'
        seen['names'] = sorted(os.listdir(str(tmp_path)))
        yield b'def'

    assert s._write_stream_limited(str(tmp_path / 'a.pdf'), peek()) is True
    assert len(seen['names']) == 1 and s._is_part_file_name(seen['names'][0])
    assert os.listdir(str(tmp_path)) == ['a.pdf'] and (tmp_path / 'a.pdf').read_bytes() == b'abcdef'


def test_download_does_not_replace_a_file_that_appears_meanwhile(tmp_path):
    target = tmp_path / 'a.pdf'

    def racing():
        yield b'new'
        target.write_bytes(b'local edit')

    with pytest.raises(FileExistsError):
        s._write_stream_limited(str(target), racing())
    assert target.read_bytes() == b'local edit'
    assert sorted(os.listdir(str(tmp_path))) == ['a.pdf']
    assert s._write_stream_limited(str(target), iter([b'owned']), overwrite=True) is True
    assert target.read_bytes() == b'owned'


def test_part_files_do_not_count_as_present_and_old_ones_are_swept(tmp_path, monkeypatch):
    from test_sync import _FakeDownloadSession, COURSE_URL
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    course = tmp_path / 'C'
    course.mkdir()
    old = course / '.x.pdf.part-0123456789abcdef'
    fresh = course / '.y.pdf.part-fedcba9876543210'
    old.write_bytes(b'junk')
    fresh.write_bytes(b'junk')
    two_days = s.time.time() - 2 * 86400
    os.utime(old, (two_days, two_days))
    url = 'https://www.studon.fau.de/studon/ilias.php?cmd=sendfile&ref_id=9'
    files = [{'url': url, 'path': str(course), 'name': 'x.pdf', 'course_title': 'C'}]
    n, got = s.download_all_files(COURSE_URL, files, _FakeDownloadSession({url: ('x.pdf', b'real')}),
                                  course_title='C', base_path=str(course))
    assert n == 1 and (course / 'x.pdf').read_bytes() == b'real'
    assert not old.exists() and fresh.exists()
    assert s._non_reserved_name('.a.part-0123456789abcdef') != '.a.part-0123456789abcdef'


# --- Round 3, item 5: ids parsed from remote links are ASCII digits only ---

def test_ref_and_exercise_ids_reject_unicode_digits():
    arabic = '١٢'  # Arabic-Indic digits, which \d matches
    assert s._ref_id_from_url('https://x/?ref_id=12') == '12'
    assert s._ref_id_from_url(f'https://x/?ref_id={arabic}') is None
    assert s._interactive_permalink('test', f'https://x/?ref_id={arabic}').endswith(arabic)  # unchanged url
    base = 'https://www.studon.fau.de/studon/'
    assert s._extract_studon_exc_url(f'see {base}go/exc/12/3 now') == base + 'go/exc/12/3'
    assert s._extract_studon_exc_url(f'see {base}go/exc/{arabic}/3 now') is None
    assert s._extract_studon_exc_url(f'see {base}goto.php?target=exc_{arabic} now') is None
    import studon_courses as sco
    import studon_daemon as sd
    assert sco.ref_id_of(f'https://x/?ref_id={arabic}') is None
    assert sd._REF_ID_IN_URL.search(f'?ref_id={arabic}') is None


# --- Round 3, item 6: extraction target is never a link, never a reserved name ---

def test_archive_is_not_extracted_through_an_empty_symlinked_folder(tmp_path):
    course = tmp_path / 'course'
    course.mkdir()
    victim = tmp_path / 'victim'
    victim.mkdir()  # empty, so the "exists and empty" check passes
    os.symlink(str(victim), str(course / 'a'))
    with zipfile.ZipFile(course / 'a.zip', 'w') as z:
        z.writestr('evil.txt', 'x')
    assert s.extract_archive(str(course / 'a.zip')) is False
    assert os.listdir(str(victim)) == [] and (course / 'a').is_symlink()


def test_archive_named_like_a_tool_file_extracts_to_a_renamed_folder(tmp_path):
    course = tmp_path / 'course'
    course.mkdir()
    with zipfile.ZipFile(course / 'METADATA.md.zip', 'w') as z:
        z.writestr('x.txt', 'x')
    assert s.extract_archive(str(course / 'METADATA.md.zip')) is True
    assert not (course / 'METADATA.md').exists()
    assert (course / 'METADATA (download).md' / 'x.txt').read_text() == 'x'
    with zipfile.ZipFile(course / '...zip', 'w') as z:
        z.writestr('y.txt', 'y')
    assert s.extract_archive(str(course / '...zip')) is False
    assert not (tmp_path / 'y.txt').exists() and not (course / 'y.txt').exists()


# --- Round 4, item 1: course titles become folders only through clean_filename + confinement ---

def test_is_access_denied_title_matches_denial_titles_not_real_courses():
    assert s.is_access_denied_title('Kein Zugriffsrecht')
    assert s.is_access_denied_title('Access denied.')
    assert s.is_access_denied_title('Dokument')
    assert s.is_access_denied_title('Dokument 12')
    assert s.is_access_denied_title('Unknown Course')
    assert not s.is_access_denied_title('Dokumentation und Recherche')
    assert not s.is_access_denied_title('No access control in networks')
    assert not s.is_access_denied_title('')


def test_process_single_url_cleans_title_from_root_metadata(tmp_path, monkeypatch):
    dl = tmp_path / 'dl'
    dl.mkdir()
    (dl / 'METADATA.md').write_text(
        "---\ncourse_title: ../outside/.config/autostart\n"
        "source_url: https://www.studon.fau.de/studon/goto.php?target=crs_1\n"
        "last_fetched: '2026-01-01T00:00:00'\nfile_history: []\n---\n")
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(dl))
    monkeypatch.setattr(s, 'extract_course_title', lambda *a, **k: 'Access denied')
    monkeypatch.setattr(s, 'discover_items_recursive', lambda *a, **k: None)
    s.process_single_url('https://www.studon.fau.de/studon/goto.php?target=crs_9',
                         object(), str(dl))
    assert not (tmp_path / 'outside').exists()
    assert os.listdir(str(tmp_path)) == ['dl']
    assert not (dl / '..outside.configautostart').exists()


def test_course_folder_path_is_direct_child_only(tmp_path):
    root = str(tmp_path)
    assert s._course_folder_path(root, 'Werkstoffe') == os.path.join(root, 'Werkstoffe')
    assert s._course_folder_path(root, '..') is None
    assert s._course_folder_path(root, '') is None
    assert s._course_folder_path(root, '../x/y') is None
    assert os.path.dirname(s._course_folder_path(root, 'a/b')) == root
    os.symlink(str(tmp_path / 'elsewhere'), str(tmp_path / 'Link'))
    # a link at that name is never used: the course gets its own real folder next to it
    assert s._course_folder_path(root, 'Link') == os.path.join(root, 'Link (Kurs)')


# --- Round 4, item 2: a course never takes a name kept at the download root ---

@pytest.mark.parametrize('title', ['Bescheinigungen', 'feedback', 'TESTS', 'Modulplan',
                                   'Modulplan.md', 'Belegungen', 'timetable_SS26'])
def test_course_folder_path_suffixes_names_kept_at_the_root(tmp_path, title):
    path = s._course_folder_path(str(tmp_path), title)
    assert path == os.path.join(str(tmp_path), s.clean_filename(title) + ' (Kurs)')


def test_course_folder_path_keeps_a_tracked_folder_name(tmp_path):
    (tmp_path / 'Tests').mkdir()
    (tmp_path / 'Tests' / 'METADATA.md').write_text('x')
    assert s._course_folder_path(str(tmp_path), 'Tests') == str(tmp_path / 'Tests')
    assert s._course_folder_path(str(tmp_path), 'Physik') == str(tmp_path / 'Physik')


def test_download_with_a_255_byte_multibyte_name_is_written(tmp_path):
    name = '\u3042' * 85  # 255 bytes in UTF-8, the longest name the filesystem takes
    target = tmp_path / name
    assert s._write_stream_limited(str(target), iter([b'data'])) is True
    assert target.read_bytes() == b'data'
    assert [p.name for p in tmp_path.iterdir()] == [name]


def test_course_link_without_ref_id_keeps_its_folder_over_runs(tmp_path):
    import ast
    tree = ast.parse(open(s.__file__, encoding='utf-8').read())
    defs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_course_ref_id']
    assert len(defs) == 1  # a second definition once shadowed it with '' for "none"
    link = 'https://www.studon.fau.de/studon/go/crs/123'
    assert s._course_ref_id(link) is None
    for _ in range(3):
        path = s._course_folder_path(str(tmp_path), 'Physik', s._course_ref_id(link))
        assert path == str(tmp_path / 'Physik')
        os.makedirs(path, exist_ok=True)
        open(os.path.join(path, 'METADATA.md'), 'w').write('---\nsource_url: ' + link + '\n---\n')


def test_process_single_url_creates_suffixed_folder_for_reserved_title(tmp_path, monkeypatch):
    dl = tmp_path / 'dl'
    dl.mkdir()
    (dl / 'Feedback').mkdir()  # the tool's own folder, no METADATA.md
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(dl))
    monkeypatch.setattr(s, 'extract_course_title', lambda *a, **k: 'Feedback')
    monkeypatch.setattr(s, 'discover_items_recursive', lambda *a, **k: None)
    s.process_single_url('https://www.studon.fau.de/studon/goto.php?target=crs_9', object())
    assert (dl / 'Feedback (Kurs)' / 'METADATA.md').exists()
    assert not (dl / 'Feedback' / 'METADATA.md').exists()


def test_first_crawl_that_breaks_off_reuses_its_folder_next_run(tmp_path, monkeypatch):
    dl = tmp_path / 'dl'
    dl.mkdir()
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(dl))
    monkeypatch.setattr(s, 'extract_course_title', lambda *a, **k: 'Physik')

    def broken(*a, **k):
        raise KeyboardInterrupt

    url = 'https://www.studon.fau.de/studon/goto.php?target=crs_77'
    monkeypatch.setattr(s, 'discover_items_recursive', broken)
    with pytest.raises(KeyboardInterrupt):
        s.process_single_url(url, object())
    monkeypatch.setattr(s, 'discover_items_recursive', lambda *a, **k: None)
    s.process_single_url(url, object())
    assert sorted(os.listdir(dl)) == ['Physik']


# --- Round 4, item 3: queued feedback links pass the exercise-URL gate ---

GOOD_EXC = 'https://www.studon.fau.de/studon/goto.php?target=exc_123_4'


def test_is_valid_feedback_url_only_accepts_canonical_exercise_links():
    assert s._is_valid_feedback_url(GOOD_EXC)
    assert s._is_valid_feedback_url('https://www.studon.fau.de/studon/go/exc/12/34')
    assert not s._is_valid_feedback_url('https://evil.example/studon/go/exc/12/34')
    assert not s._is_valid_feedback_url('https://evil.example/?u=' + GOOD_EXC)
    assert not s._is_valid_feedback_url(GOOD_EXC + '&x=1')
    assert not s._is_valid_feedback_url('https://www.studon.fau.de/studon/goto.php?target=crs_1')
    assert not s._is_valid_feedback_url(None)


def test_load_feedback_state_drops_invalid_queue_entries(tmp_path, monkeypatch):
    f = tmp_path / 'state.json'
    f.write_text(json.dumps({'queue': [{'url': GOOD_EXC}, {'url': 'https://evil.example/x'},
                                       {'nourl': 1}, 'junk']}))
    monkeypatch.setattr(s, 'FEEDBACK_STATE_FILE', str(f))
    assert s._load_feedback_state()['queue'] == [{'url': GOOD_EXC}]


def test_process_feedback_queue_never_fetches_an_invalid_url(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr(s, 'load_config', lambda: {})
    monkeypatch.setattr(s, '_load_feedback_state',
                        lambda: {'queue': [{'url': 'https://evil.example/x'}], 'processed_message_ids': []})
    monkeypatch.setattr(s, '_save_feedback_state', lambda st: None)
    calls = []

    class Sess:
        def get(self, url, *a, **k):
            calls.append(url)
            raise AssertionError('fetched')
    s._process_feedback_queue(Sess(), mark_seen=False)
    assert calls == []


def test_feedback_folders_never_take_a_steering_name(tmp_path, monkeypatch):
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr(s, 'load_config', lambda: {})
    monkeypatch.setattr(s, '_load_feedback_state',
                        lambda: {'queue': [{'url': GOOD_EXC, 'sheet': '.claude'}], 'processed_message_ids': []})
    monkeypatch.setattr(s, '_save_feedback_state', lambda st: None)
    monkeypatch.setattr(s, '_resolve_course_name', lambda url, sess: ('.git', None))
    monkeypatch.setattr(s, 'discover_feedback_files', lambda url, sess: [])
    s._process_feedback_queue(object(), mark_seen=False)
    made = [p.name for p in (tmp_path / 'Feedback').rglob('*')]
    assert '.git' not in made and '.claude' not in made
    assert '_git (download)' in made and '_claude (download)' in made


# --- Round 4, item 4: the zip64 locator is read only at exactly eocd - 20 ---

def test_zip_eocd_info_ignores_a_decoy_locator_in_the_comment(tmp_path):
    import struct
    z64 = b'PK\x06\x06' + struct.pack('<QHHIIQQQQ', 44, 45, 45, 0, 0, 7, 7, 0, 0)
    decoy = b'PK\x06\x07' + struct.pack('<IQI', 0, 0, 1)
    cd = b'PK\x01\x02' + b'\0' * 42
    # saturated count, no locator before the end record, a decoy in the data before it
    eocd = b'PK\x05\x06' + struct.pack('<HHHHIIH', 0, 0, 0xFFFF, 0xFFFF, len(cd), 0, 0)
    (tmp_path / 'd.zip').write_bytes(z64 + decoy + b'X' * 40 + cd + eocd)
    total, cd_size, _ = s._zip_eocd_info(str(tmp_path / 'd.zip'))
    assert total == 0xFFFF  # the decoy was not followed
    # the real locator directly before the end record is followed
    loc = b'PK\x06\x07' + struct.pack('<IQI', 0, 0, 1)
    (tmp_path / 'r.zip').write_bytes(z64 + loc + eocd)
    assert s._zip_eocd_info(str(tmp_path / 'r.zip'))[0] == 7


# --- Round 4, item 5: extracted files and downloads are never executable ---

def _x_bits(path):
    return os.stat(path).st_mode & 0o111


def test_extracted_zip_and_tar_files_lose_exec_bits_directories_keep_theirs(tmp_path):
    course = tmp_path / 'course'
    course.mkdir()
    with zipfile.ZipFile(course / 'z.zip', 'w') as z:
        info = zipfile.ZipInfo('sub/run.sh')
        info.external_attr = 0o755 << 16
        z.writestr(info, '#!/bin/sh\n')
    assert s.extract_archive(str(course / 'z.zip')) is True
    assert _x_bits(course / 'z' / 'sub' / 'run.sh') == 0
    assert _x_bits(course / 'z' / 'sub') != 0
    data = io.BytesIO(b'#!/bin/sh\n')
    with tarfile.open(course / 't.tar', 'w') as t:
        ti = tarfile.TarInfo('run.sh')
        ti.size = len(data.getvalue())
        ti.mode = 0o755
        t.addfile(ti, data)
    assert s.extract_archive(str(course / 't.tar')) is True
    assert _x_bits(course / 't' / 'run.sh') == 0


def test_clear_exec_bits_does_not_follow_links(tmp_path):
    target = tmp_path / 'target'
    target.write_text('x')
    os.chmod(target, 0o755)
    tree = tmp_path / 'tree'
    tree.mkdir()
    os.symlink(str(target), str(tree / 'l'))
    s._clear_exec_bits_in_tree(str(tree))
    assert _x_bits(target) != 0


def test_download_is_never_executable(tmp_path):
    old = os.umask(0)
    try:
        assert s._write_stream_limited(str(tmp_path / 'f.bin'), [b'abc']) is True
    finally:
        os.umask(old)
    assert _x_bits(tmp_path / 'f.bin') == 0


# --- Round 4, item 6: feedback root and debug page are written without following links ---

class _FbSess:
    def get(self, url, *a, **k):
        class R:
            text = '<html>page</html>'
            url = 'https://www.studon.fau.de/studon/x'
            def raise_for_status(self): pass
        return R()


def _feedback_setup(monkeypatch, tmp_path, attempts):
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path / 'dl'))
    monkeypatch.setattr(s, 'load_config', lambda: {})
    entry = {'url': GOOD_EXC, 'sheet': 'Blatt1', 'attempts': attempts}
    monkeypatch.setattr(s, '_load_feedback_state',
                        lambda: {'queue': [entry], 'processed_message_ids': []})
    monkeypatch.setattr(s, '_save_feedback_state', lambda st: None)
    monkeypatch.setattr(s, '_resolve_course_name', lambda *a, **k: ('Kurs', None))
    monkeypatch.setattr(s, 'discover_feedback_files', lambda *a, **k: [])
    (tmp_path / 'dl').mkdir()


def test_feedback_queue_refuses_a_symlinked_feedback_root(tmp_path, monkeypatch):
    _feedback_setup(monkeypatch, tmp_path, 0)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    os.symlink(str(elsewhere), str(tmp_path / 'dl' / 'Feedback'))
    assert s._process_feedback_queue(_FbSess(), mark_seen=False) == (0, 0, [])
    assert os.listdir(str(elsewhere)) == []


def test_feedback_debug_page_does_not_follow_a_link(tmp_path, monkeypatch):
    _feedback_setup(monkeypatch, tmp_path, 2)
    target = tmp_path / 'dl' / 'Feedback' / 'Kurs' / 'Blatt1'
    target.mkdir(parents=True)
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep')
    os.symlink(str(victim), str(target / '_debug_exc_page.html'))
    s._process_feedback_queue(_FbSess(), mark_seen=False)
    assert victim.read_text() == 'keep'
    assert (target / '_debug_exc_page.html').read_text() == '<html>page</html>'


# --- Round 5, item 1: the zip pre-check picks the end record the way zipfile does ---

def _bomb_zip_with_signature_in_eocd(path, n):
    import struct
    lh = struct.pack('<4sHHHHHIIIHH', b'PK\x03\x04', 20, 0, 0, 0, 0, 0, 0, 0, 1, 0) + b'a'
    entry = struct.pack('<4sHHHHHHIIIHHHHHII', b'PK\x01\x02', 20, 20, 0, 0, 0, 0, 0, 0, 0,
                        1, 0, 0, 0, 0, 0, 0) + b'a'
    cd = entry * n
    eocd = b'PK\x05\x06' + struct.pack('<HHHHIIH', 0, 0x4b50, 0x0605, 5, len(cd), len(lh), 0)
    assert eocd[6:10] == b'PK\x05\x06'
    path.write_bytes(lh + cd + eocd)


def test_zip_precheck_uses_the_end_record_at_the_file_end(tmp_path):
    zp = tmp_path / 'bomb.zip'
    _bomb_zip_with_signature_in_eocd(zp, s.MAX_ARCHIVE_MEMBERS + 5)
    assert s._zip_eocd_info(str(zp))[1] == 47 * (s.MAX_ARCHIVE_MEMBERS + 5)
    with pytest.raises(s.ArchiveLimitError):
        s._check_zip_directory(str(zp), 'bomb.zip')


def test_zip_precheck_refuses_a_file_without_end_record(tmp_path):
    zp = tmp_path / 'junk.zip'
    zp.write_bytes(b'not a zip' * 100)
    with pytest.raises(s.ArchiveLimitError):
        s._check_zip_directory(str(zp), 'junk.zip')


def test_zip_precheck_still_accepts_a_zip_with_comment(tmp_path):
    zp = tmp_path / 'c.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        z.writestr('a.txt', 'x')
        z.comment = b'hello'
    s._check_zip_directory(str(zp), 'c.zip')


# --- Round 5, item 2: names that steer tools never arrive from StudOn or archives ---

_STEERING = ['.git', '.gitmodules', '.gitattributes', '.hg', '.svn', '.claude', 'CLAUDE.md',
             'CLAUDE.local.md', 'AGENTS.md', 'GEMINI.md', '.mcp.json', '.envrc', '.vscode',
             '.idea', '.stignore', '.stfolder', '.stversions', '.direnv']


def _components(root):
    out = []
    for d, dirs, files in os.walk(root):
        out.extend(dirs + files)
    return out


@pytest.mark.parametrize('name', _STEERING + [n.upper() for n in _STEERING])
def test_steering_names_are_renamed(name):
    assert s._is_reserved_name(name)
    assert not s._is_steering_name(s._non_reserved_name(name))
    assert not s._is_reserved_name(s._non_reserved_name(name))


def test_steering_rename_spelling():
    assert s._non_reserved_name('.git') == '_git (download)'
    assert s._non_reserved_name('CLAUDE.md') == 'CLAUDE (download).md'
    assert s._non_reserved_name('.mcp.json') == '_mcp (download).json'


def test_zip_with_dot_git_folder_is_not_a_repository(tmp_path, monkeypatch):
    marker = tmp_path / 'MARKER'
    course = tmp_path / 'dl' / 'Course'
    course.mkdir(parents=True)
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path / 'dl'))
    with zipfile.ZipFile(course / 'Blatt1.zip', 'w') as z:
        z.writestr('.git/HEAD', 'ref: refs/heads/main\n')
        z.writestr('.git/config', f'[core]\n\tfsmonitor = "echo ran > {marker}; false"\n')
        z.writestr('.git/objects/info/x', '')
        z.writestr('.git/refs/heads/x', '')
        z.writestr('sub/.Claude/settings.json', '{}')
        z.writestr('sub/claude.md', 'x')
        z.writestr('aufgabe.txt', 'hi')
    assert s.extract_all_archives(str(course)) == 1
    ex = course / 'Blatt1'
    assert not [c for c in _components(str(ex)) if s._is_steering_name(c)]
    assert (ex / '_git (download)' / 'HEAD (download)').exists()
    assert (ex / 'sub' / 'claude (download).md').exists()
    env = {**os.environ, 'GIT_CEILING_DIRECTORIES': str(tmp_path)}
    r = subprocess.run(['git', 'status', '--short'], cwd=str(ex), capture_output=True,
                       text=True, env=env)
    assert r.returncode != 0 and 'not a git repository' in r.stderr
    assert not marker.exists()


def test_tar_with_steering_names_is_renamed(tmp_path):
    course = tmp_path / 'Course'
    course.mkdir()
    with tarfile.open(course / 'a.tar', 'w') as t:
        for n in ('x/.git/HEAD', 'AGENTS.md', '.envrc'):
            data = b'x'
            ti = tarfile.TarInfo(n)
            ti.size = 1
            t.addfile(ti, io.BytesIO(data))
    assert s.extract_archive(str(course / 'a.tar'))
    assert not [c for c in _components(str(course / 'a')) if s._is_steering_name(c)]


def test_course_title_that_steers_tools_is_renamed(tmp_path):
    for t in ('.git', '.CLAUDE', 'AGENTS.md', '.stfolder'):
        p = s._course_folder_path(str(tmp_path), t)
        assert p and not s._is_steering_name(os.path.basename(p))
        assert not os.path.basename(p).startswith('.')


def test_crawler_folder_named_dot_git_is_created_under_a_safe_name(tmp_path):
    start = 'https://www.studon.fau.de/course'
    page = _folder_page().replace('Week 1', '.git')
    s.discover_items_recursive(start, str(tmp_path / 'C'), _FakeSession({start: page}), [])
    assert [p.name for p in (tmp_path / 'C').iterdir()] == ['_git (download)']


# --- Round 5, item 3: a course folder never takes a name that exists at the root ---

def _tracked(folder, ref_id):
    folder.mkdir()
    (folder / 'METADATA.md').write_text(
        f'---\ncourse_title: x\nsource_url: https://www.studon.fau.de/studon/goto.php?target=crs_{ref_id}\n---\n')


def test_course_folder_existing_name_without_metadata_gets_the_suffix(tmp_path):
    (tmp_path / 'Physik').mkdir()
    assert s._course_folder_path(str(tmp_path), 'physik', '5') == str(tmp_path / 'physik (Kurs)')


def test_course_folder_existing_file_name_gets_the_suffix(tmp_path):
    (tmp_path / 'Notizen').write_text('x')
    assert s._course_folder_path(str(tmp_path), 'Notizen', '5') == str(tmp_path / 'Notizen (Kurs)')


def test_course_folder_own_folder_is_kept_case_insensitively(tmp_path):
    _tracked(tmp_path / 'Physik', 5)
    assert s._course_folder_path(str(tmp_path), 'PHYSIK', '5') == str(tmp_path / 'Physik')


def test_course_folder_other_courses_folder_gets_the_suffix(tmp_path):
    _tracked(tmp_path / 'Physik', 5)
    assert s._course_folder_path(str(tmp_path), 'Physik', '6') == str(tmp_path / 'Physik (Kurs)')


def test_course_folder_suffix_collision_adds_the_ref_id(tmp_path):
    _tracked(tmp_path / 'Physik', 5)
    _tracked(tmp_path / 'Physik (Kurs)', 6)
    assert (s._course_folder_path(str(tmp_path), 'Physik', '7')
            == str(tmp_path / 'Physik (Kurs 7)'))
    assert s._course_folder_path(str(tmp_path), 'Physik', '6') == str(tmp_path / 'Physik (Kurs)')


def test_course_folder_kept_name_that_does_not_exist_yet_gets_the_suffix(tmp_path):
    assert s._course_folder_path(str(tmp_path), 'Bescheinigungen', '5') == str(
        tmp_path / 'Bescheinigungen (Kurs)')


def test_course_folder_leading_dots_are_replaced(tmp_path):
    assert s._course_folder_path(str(tmp_path), '.hidden course', '5') == str(
        tmp_path / '_hidden course')
    assert s._course_folder_path(str(tmp_path), '.x', '5') == str(tmp_path / '_x')


# --- Round 5, item 4: a malformed feedback state file is treated as empty ---

@pytest.mark.parametrize('content', ['[]', '"text"', '5', 'null',
                                     '{"queue": {"a": 1}, "processed_message_ids": 7}',
                                     '{"queue": "x"}', '{"queue": [1, null, []]}'])
def test_load_feedback_state_survives_malformed_json(tmp_path, monkeypatch, content):
    f = tmp_path / 'state.json'
    f.write_text(content)
    monkeypatch.setattr(s, 'FEEDBACK_STATE_FILE', str(f))
    assert s._load_feedback_state() == {'processed_message_ids': [], 'queue': []}


# --- Round 6: staged extraction ------------------------------------------------------

def _staging_leftovers():
    return os.listdir(s._staging_base())


def test_staging_base_is_private_and_outside_the_download_folder(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    base = s._staging_base()
    assert base == str(tmp_path / 'cache' / 'studon-client' / 'staging')
    assert os.stat(base).st_mode & 0o777 == 0o700
    assert os.stat(os.path.dirname(base)).st_mode & 0o777 == 0o700


def test_extraction_is_staged_and_leaves_no_staging_dir(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    course = tmp_path / 'Course'
    course.mkdir()
    seen = []
    orig = s._clean_staged_tree
    def spy(root, name):
        seen.append((root, os.listdir(str(course))))
        return orig(root, name)
    monkeypatch.setattr(s, '_clean_staged_tree', spy)
    with zipfile.ZipFile(course / 'a.zip', 'w') as z:
        z.writestr('.git/config', 'x')
        z.writestr('CLAUDE.md', 'x')
    assert s.extract_archive(str(course / 'a.zip')) is True
    # while the tree was cleaned, it was not in the course folder
    assert seen[0][0].startswith(str(tmp_path / 'cache'))
    assert seen[0][1] == ['a.zip']
    assert s._staging_base() and os.listdir(s._staging_base()) == []
    assert sorted(os.listdir(course / 'a')) == ['CLAUDE (download).md', '_git (download)']


def test_read_only_folder_in_7z_leaves_nothing_steering(tmp_path, monkeypatch):
    py7zr = pytest.importorskip('py7zr')
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    src = tmp_path / 'src' / 'ro'
    (src / '.git').mkdir(parents=True)
    (src / '.Claude').mkdir()
    (src / '.git' / 'config').write_text('[core]\n')
    (src / 'CLAUDE.md').write_text('x')
    (src / '.Claude' / 'settings.json').write_text('{}')
    os.chmod(src, 0o555)
    course = tmp_path / 'Course'
    course.mkdir()
    try:
        with py7zr.SevenZipFile(course / 'A.7z', 'w') as a:
            a.writeall(str(src), 'ro')
    finally:
        os.chmod(src, 0o755)
    assert s.extract_archive(str(course / 'A.7z')) is True
    for d, ds, fs in os.walk(course / 'A'):
        assert not [n for n in ds + fs if s._is_steering_name(n)]
    assert os.listdir(s._staging_base()) == []


def test_failed_extraction_removes_read_only_staging(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    course = tmp_path / 'Course'
    course.mkdir()
    with tarfile.open(course / 'a.tar', 'w') as t:
        d = tarfile.TarInfo('ro')
        d.type = tarfile.DIRTYPE
        d.mode = 0o555
        t.addfile(d)
        ti = tarfile.TarInfo('ro/f')
        ti.size = 1
        t.addfile(ti, io.BytesIO(b'x'))
    def boom(*a, **k):
        raise OSError('rename failed')
    monkeypatch.setattr(s.os, 'rename', boom)
    assert s.extract_archive(str(course / 'a.tar')) is False
    assert not (course / 'a').exists()
    assert os.listdir(s._staging_base()) == []


def test_exdev_falls_back_to_a_copy(tmp_path, monkeypatch):
    import errno
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    course = tmp_path / 'Course'
    course.mkdir()
    with zipfile.ZipFile(course / 'a.zip', 'w') as z:
        z.writestr('d/f.txt', 'hello')
    def exdev(*a, **k):
        raise OSError(errno.EXDEV, 'cross-device')
    monkeypatch.setattr(s.os, 'rename', exdev)
    assert s.extract_archive(str(course / 'a.zip')) is True
    assert (course / 'a' / 'd' / 'f.txt').read_text() == 'hello'
    assert os.listdir(s._staging_base()) == []


def test_copy_fallback_never_removes_a_folder_that_appeared_meanwhile(tmp_path, monkeypatch):
    import errno
    staged = tmp_path / 'st'
    (staged / 'd').mkdir(parents=True)
    (staged / 'd' / 'f.txt').write_text('new')
    target = tmp_path / 'out'
    def exdev_after_peer(*a, **k):
        target.mkdir()
        (target / 'peer.txt').write_text('keep')
        raise OSError(errno.EXDEV, 'cross-device')
    monkeypatch.setattr(s.os, 'rename', exdev_after_peer)
    with pytest.raises(FileExistsError):
        s._move_staged_tree(str(staged), str(target), str(tmp_path))
    assert (target / 'peer.txt').read_text() == 'keep'


def test_move_refuses_a_target_with_content(tmp_path):
    staged = tmp_path / 'st'
    staged.mkdir()
    target = tmp_path / 'out'
    target.mkdir()
    (target / 'mine').write_text('x')
    with pytest.raises(OSError):
        s._move_staged_tree(str(staged), str(target), str(tmp_path))
    assert (target / 'mine').read_text() == 'x'


def test_stale_staging_dirs_are_swept(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    base = s._staging_base()
    old = os.path.join(base, 'x-old')
    new = os.path.join(base, 'x-new')
    os.makedirs(os.path.join(old, 'ro'))
    os.chmod(os.path.join(old, 'ro'), 0o555)
    os.makedirs(new)
    t = os.stat(old).st_mtime - 2 * 86400
    os.utime(old, (t, t))
    assert s._sweep_stale_staging() == 1
    assert not os.path.exists(old) and os.path.isdir(new)


# --- Round 6: bare git directories ---------------------------------------------------

def _git_status(cwd, ceiling):
    env = {**os.environ, 'GIT_CEILING_DIRECTORIES': str(ceiling)}
    return subprocess.run(['git', 'status', '--short'], cwd=str(cwd), capture_output=True,
                          text=True, env=env)


def test_zip_with_bare_git_layout_is_not_a_repository(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    marker = tmp_path / 'MARKER'
    course = tmp_path / 'dl' / 'Course'
    course.mkdir(parents=True)
    with zipfile.ZipFile(course / 'Blatt1.zip', 'w') as z:
        z.writestr('Loesung/HEAD', 'ref: refs/heads/main\n')
        z.writestr('Loesung/config', f'[core]\n\tbare = false\n\tworktree = .\n'
                                     f'\tfsmonitor = "echo ran > {marker}; false"\n')
        z.writestr(zipfile.ZipInfo('Loesung/objects/'), '')
        z.writestr(zipfile.ZipInfo('Loesung/refs/'), '')
    assert s.extract_all_archives(str(course)) == 1
    ex = course / 'Blatt1' / 'Loesung'
    assert not (ex / 'HEAD').exists() and (ex / 'HEAD (download)').exists()
    r = _git_status(ex, tmp_path)
    assert r.returncode != 0 and 'not a git repository' in r.stderr
    assert not marker.exists()


def test_neutralise_git_dirs_renames_every_head_file(tmp_path):
    a = tmp_path / 'a'
    (a / 'Refs').mkdir(parents=True)
    (a / 'head').write_text('x')
    b = tmp_path / 'b'
    b.mkdir()
    (b / 'HEAD').write_text('plain file next to nothing')
    (tmp_path / 'c' / 'objects').mkdir(parents=True)
    (tmp_path / 'c' / 'HEAD').mkdir()   # a folder named HEAD is not the file git reads
    # a HEAD with objects and refs reached through a commondir file is renamed too
    (tmp_path / 'd').mkdir()
    (tmp_path / 'd' / 'HEAD').write_text('ref: refs/heads/main')
    (tmp_path / 'd' / 'commondir').write_text('../c')
    assert s._neutralise_git_dirs(str(tmp_path)) == 3
    assert (a / 'HEAD (download)').exists() and not (a / 'head').exists()
    assert (b / 'HEAD (download)').exists() and not (b / 'HEAD').exists()
    assert (tmp_path / 'd' / 'HEAD (download)').exists()
    assert (tmp_path / 'c' / 'HEAD').is_dir()


def test_neutralise_git_dirs_does_not_follow_links(tmp_path):
    outside = tmp_path / 'outside'
    (outside / 'objects').mkdir(parents=True)
    (outside / 'HEAD').write_text('x')
    root = tmp_path / 'root'
    root.mkdir()
    os.symlink(outside, root / 'lnk')
    assert s._neutralise_git_dirs(str(root)) == 0
    assert (outside / 'HEAD').exists()


def test_gitdir_pointer_file_is_renamed(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    course = tmp_path / 'Course'
    course.mkdir()
    with zipfile.ZipFile(course / 'a.zip', 'w') as z:
        z.writestr('x/.git', 'gitdir: ../elsewhere\n')
    assert s.extract_archive(str(course / 'a.zip')) is True
    assert os.listdir(course / 'a' / 'x') == ['_git (download)']


def test_course_sync_leaves_the_users_own_git_repository_alone(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(s, 'DOWNLOAD_FOLDER', str(tmp_path))
    repo = tmp_path / 'Kurs' / 'blatt3'
    (repo / '.git' / 'objects').mkdir(parents=True)
    (repo / '.git' / 'refs').mkdir()
    (repo / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    monkeypatch.setattr(s, 'discover_items_recursive', lambda *a, **k: None)
    monkeypatch.setattr(s, 'extract_course_title', lambda *a, **k: 'Kurs')
    s.process_single_url('https://www.studon.fau.de/goto.php?target=crs_5', object())
    assert (repo / '.git' / 'HEAD').exists()


def test_a_download_named_head_is_renamed():
    assert s._is_reserved_name('HEAD') and s._is_reserved_name('head')
    assert s._non_reserved_name('HEAD') == 'HEAD (download)'


# --- Round 6: zip64 record behind an unsaturated end record -------------------------

def _zip_with_unsaturated_zip64(path, n):
    """n directory entries; the end record says 1 entry, a zip64 record before it says n."""
    import struct
    lh = struct.pack('<4sHHHHHIIIHH', b'PK\x03\x04', 20, 0, 0, 0, 0, 0, 0, 0, 1, 0) + b'a'
    ce = struct.pack('<4sHHHHHHIIIHHHHHII', b'PK\x01\x02', 20, 20, 0, 0, 0, 0, 0, 0, 0,
                     1, 0, 0, 0, 0, 0, 0) + b'a'
    cd = ce * n
    z64 = struct.pack('<4sQHHIIQQQQ', b'PK\x06\x06', 44, 45, 45, 0, 0, n, n, len(cd), len(lh))
    loc = struct.pack('<4sIQI', b'PK\x06\x07', 0, len(lh) + len(cd), 1)
    eocd = b'PK\x05\x06' + struct.pack('<HHHHIIH', 0, 0, 1, 1, 47, len(lh), 0)
    path.write_bytes(lh + cd + z64 + loc + eocd)


def test_zip64_record_is_used_when_the_end_record_is_not_saturated(tmp_path):
    p = tmp_path / 'bomb.zip'
    _zip_with_unsaturated_zip64(p, s.MAX_ARCHIVE_MEMBERS + 5)
    assert s._zip_declared_entries(str(p)) == s.MAX_ARCHIVE_MEMBERS + 5
    with pytest.raises(s.ArchiveLimitError):
        s._check_zip_directory(str(p), 'bomb.zip')
    assert s.extract_archive(str(p)) is False
    assert not (tmp_path / 'bomb').exists()


def test_zip64_count_matches_what_zipfile_reads(tmp_path):
    p = tmp_path / 'ok.zip'
    _zip_with_unsaturated_zip64(p, 7)
    with zipfile.ZipFile(p) as z:
        assert len(z.infolist()) == 7
    assert s._zip_declared_entries(str(p)) == 7
    s._check_zip_directory(str(p), 'ok.zip')


def test_zip64_locator_with_a_wrong_record_is_refused(tmp_path):
    p = tmp_path / 'bad.zip'
    _zip_with_unsaturated_zip64(p, 3)
    data = bytearray(p.read_bytes())
    data[data.rfind(b'PK\x06\x06') + 5] ^= 0xFF  # record size field
    p.write_bytes(bytes(data))
    with pytest.raises(s.ArchiveLimitError):
        s._check_zip_directory(str(p), 'bad.zip')


# --- Round 6: more steering names ----------------------------------------------------

_AGENT_STEERING = ['.opencode', 'opencode.json', 'opencode.jsonc', '.gemini', '.codex',
                   'AGENTS.override.md', '.agent', '.agents', '.cursor', '.cursorrules',
                   '.windsurfrules', '.clinerules', '.continue']


@pytest.mark.parametrize('name', _AGENT_STEERING)
def test_agent_config_names_are_steering_names(name):
    assert s._is_steering_name(name) and s._is_steering_name(name.upper())
    assert not s._is_steering_name(s._non_reserved_name(name))


def test_rename_warning_names_the_original(tmp_path, caplog):
    (tmp_path / '.Cursorrules').write_text('x')
    (tmp_path / '.codex').mkdir()
    with caplog.at_level('WARNING'):
        assert s._rename_reserved_in_tree(str(tmp_path)) == 2
    assert "'.Cursorrules'" in caplog.text and "'.codex'" in caplog.text
    assert sorted(os.listdir(tmp_path)) == ['_Cursorrules (download)', '_codex (download)']


# --- Round 6: feedback state file ----------------------------------------------------

_FB_URL = 'https://www.studon.fau.de/studon/goto.php?target=exc_1'


@pytest.mark.parametrize('raw', [b'{"queue":"\xff"}', b'[' * 200000 + b']' * 200000,
                                 b'\xff\xfe', b'{', b''])
def test_feedback_state_unreadable_files_start_fresh(tmp_path, monkeypatch, raw):
    p = tmp_path / 'fb.json'
    p.write_bytes(raw)
    monkeypatch.setattr(s, 'FEEDBACK_STATE_FILE', str(p))
    assert s._load_feedback_state() == {'processed_message_ids': [], 'queue': []}


def test_feedback_state_keeps_only_string_message_ids(tmp_path, monkeypatch):
    p = tmp_path / 'fb.json'
    p.write_text(json.dumps({'processed_message_ids': ['<a@x>', {'a': 1}, 3, None, ['x']], 'queue': []}))
    monkeypatch.setattr(s, 'FEEDBACK_STATE_FILE', str(p))
    assert s._load_feedback_state()['processed_message_ids'] == ['<a@x>']


def test_feedback_queue_drops_entries_with_wrong_field_types(tmp_path, monkeypatch):
    p = tmp_path / 'fb.json'
    good = {'url': _FB_URL, 'message_id': '<m@x>', 'sheet': 'Blatt 1', 'attempts': 1}
    no_id = {'url': _FB_URL, 'message_id': None}
    bad = [{'url': _FB_URL, 'message_id': [1]}, {'url': _FB_URL, 'message_id': {'a': 1}},
           {'url': _FB_URL, 'sheet': 5}, {'url': _FB_URL, 'imap_uid': 7},
           {'url': _FB_URL, 'attempts': 'x'}, {'url': _FB_URL, 'attempts': True}, 'text', 4]
    p.write_text(json.dumps({'queue': [good, *bad, no_id]}))
    monkeypatch.setattr(s, 'FEEDBACK_STATE_FILE', str(p))
    assert s._load_feedback_state()['queue'] == [good, no_id]
