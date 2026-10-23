"""Keep the tests away from the real per-host state directory.

studon_client.py reads STUDON_STATE_DIR when it is imported (tray status, daemon socket
and locks). Some older tests (run_daily_sync) write the tray status, which used to land in
the live ~/.local/state/studon-client/tray_status.json. Setting the variable here, before
any test module imports studon_client, sends those writes to a throwaway directory.
"""
import os
import shutil
import tempfile

_STATE = tempfile.mkdtemp(prefix="studon-t-", dir="/tmp")
os.environ["STUDON_STATE_DIR"] = _STATE
os.environ.pop("STUDON_DAEMON_SOCKET", None)


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_STATE, ignore_errors=True)
