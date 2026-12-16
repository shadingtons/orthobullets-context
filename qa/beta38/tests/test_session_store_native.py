"""Check the desktop credential store in two processes using disposable tokens."""
from pathlib import Path
from subprocess import run
import sys
from types import ModuleType
from uuid import uuid4

package = ModuleType("rahvan_store_test")
parent = Path(__file__).resolve().parents[1]
package.__path__ = [str(parent / "addon")]
sys.modules[package.__name__] = package
from rahvan_store_test.ask_rahvan_session_store import session_store

if len(sys.argv) > 1:
    assert session_store(sys.argv[1]).read() == sys.argv[2]
    raise SystemExit(0)

profile = "Rahvan temporary credential-store test " + str(uuid4())
store = session_store(profile)
other = session_store(profile + " other")
assert store is not None and other is not None
assert store.read() == other.read() == ""
store.clear()
try:
    store.write("fixture-refresh-1")
    run([sys.executable, __file__, profile, "fixture-refresh-1"], check=True)
    store.write("fixture-refresh-2")
    run([sys.executable, __file__, profile, "fixture-refresh-2"], check=True)
    assert other.read() == ""
    store.clear()
    run([sys.executable, __file__, profile, ""], check=True)
finally:
    store.clear()
    other.clear()
print(f"Passed {sys.platform} credential-store persistence, rotation, profile isolation, and deletion.")
