"""Exercise Ask Rahvan sign-in in native Qt with synthetic tokens and no network."""
from concurrent.futures import Future
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from aqt.qt import QApplication, QMainWindow

addon = Path(__file__).resolve().parents[1] / "addon"
package = ModuleType("rahvan_session_test")
package.__path__ = [str(addon)]
sys.modules[package.__name__] = package
ask = __import__(package.__name__ + ".ask_rahvan", fromlist=["ask_rahvan"])
from rahvan_session_test.ask_rahvan_session_store import session_store

profile = str((addon / f"Rahvan temporary sign-in test {uuid4()}").resolve())
store = session_store(profile)
other = session_store(f"{profile} separate")
app = QApplication([])
window = QMainWindow()
window.pm = SimpleNamespace(name=profile, profileFolder=lambda create: profile)


class TaskManager:
    def run_in_background(self, operation, done):
        future = Future()
        try:
            future.set_result(operation())
        except Exception as error:
            future.set_exception(error)
        done(future)


window.taskman = TaskManager()


def open_panel():
    panel = ask._panel = ask.AskPanel(window)
    panel._account_task(panel.session.restore, "", "")
    return panel


def restart_panel():
    ask.close()
    ask._sessions.clear()
    return open_panel()


def auth_result(index):
    return {"access_token": f"fixture-access-{index}", "refresh_token": f"fixture-refresh-{index}",
            "expires_in": 3600}


calls = []
failure = None


def post(url, payload, headers=None):
    global failure
    calls.append((url, payload, headers))
    if url.endswith("grant_type=password"):
        return auth_result(1)
    if url.endswith("grant_type=refresh_token"):
        if failure == "offline":
            raise ask.ServiceError("Offline")
        if failure == "revoked":
            raise ask.ServiceError("Rejected", 400, "refresh_token_not_found")
        current = int(payload["refresh_token"].rsplit("-", 1)[1])
        return auth_result(current + 1)
    if url.endswith("/logout?scope=local"):
        if failure == "logout offline":
            raise ask.ServiceError("Offline")
        assert headers["Authorization"].startswith("Bearer fixture-access-")
        return None
    if failure == "expired":
        failure = None
        raise ask.ServiceError("Expired", 401)
    return {"answer": "Fixture answer"}


try:
    with patch.object(ask, "post", post):
        panel = open_panel()
        assert panel.login.text() == "Sign in"
        panel._account_task(lambda: panel.session.sign_in("fixture@example.com", "fixture"), "", "Signed in")
        assert panel.login.text() == "Sign out"
        assert store.read() == "fixture-refresh-1" and other.read() == ""
        assert panel.session.ask({}) == {"answer": "Fixture answer"}
        assert calls[-1][2] == {"Authorization": "Bearer fixture-access-1"}

        panel = restart_panel()
        assert panel.login.text() == "Sign out"
        assert panel.session.ask({}) == {"answer": "Fixture answer"}
        assert store.read() == "fixture-refresh-2"

        failure = "expired"
        assert panel.session.ask({}) == {"answer": "Fixture answer"}
        assert store.read() == "fixture-refresh-3"
        assert calls[-1][2] == {"Authorization": "Bearer fixture-access-3"}

        panel = restart_panel()
        failure = "offline"
        try:
            panel.session.ask({})
        except ask.ServiceError as error:
            assert "Try again" in str(error)
        else:
            raise AssertionError("A temporary failure must reach the caller")
        assert store.read() == "fixture-refresh-3"
        assert panel.login.text() == "Sign out"

        failure = "revoked"
        panel.request("Fixture question", {}, panel.generation)
        assert "Sign in again" in panel.status.text()
        assert panel.login.text() == "Sign in" and store.read() == ""
        panel = restart_panel()
        assert panel.login.text() == "Sign in"
        failure = None
        panel._account_task(lambda: panel.session.sign_in("fixture@example.com", "fixture"), "", "")
        panel = restart_panel()
        panel.login.click()
        assert calls[-2][0].endswith("grant_type=refresh_token")
        assert calls[-1][0].endswith("/logout?scope=local")
        assert calls[-1][2]["Authorization"] == "Bearer fixture-access-2"
        assert panel.login.text() == "Sign in" and store.read() == ""
        assert panel.session.ask({}) == {"answer": "Fixture answer"}
        assert calls[-1][2] is None

        panel._account_task(lambda: panel.session.sign_in("fixture@example.com", "fixture"), "", "")
        failure = "logout offline"
        panel.login.click()
        assert "could not confirm server sign-out" in panel.status.text()
        assert panel.login.text() == "Sign in" and store.read() == ""

        panel._account_task(lambda: panel.session.sign_in("fixture@example.com", "fixture"), "", "")
        failure = None
        with patch.object(panel.session.store, "clear", side_effect=ask.SessionStorageError("Locked")):
            panel.login.click()
        assert panel.login.text() == "Sign in"
        assert "could not remove the saved sign-in" in panel.status.text()
        assert calls[-1][0].endswith("/logout?scope=local")
finally:
    ask.close()
    store.clear()
    window.close()

print("Passed native Qt and credential storage checks for sign-in, restart, rotation, offline retry, revocation, and sign-out.")
