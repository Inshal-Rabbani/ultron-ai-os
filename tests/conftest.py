import os
import shutil
import sys

os.environ["JARVIS_CREDENTIAL_STORE"] = "off"   # tests never read or write the real Windows Credential Manager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis.app import Jarvis  # noqa: E402
from jarvis.core.config import WORKSPACE_DIR  # noqa: E402


@pytest.fixture
def jarvis(tmp_path):
    j = Jarvis(db_path=tmp_path / "test.db", settings_path=tmp_path / "settings.json",
               policy_path=tmp_path / "permissions.json")
    j.settings.set("llm.provider", "none-for-tests")
    j.settings.set("learning.enabled", False, persist=False)  # test_learning.py turns it on explicitly
    j.settings.set("memory.semantic", False, persist=False)  # no real embedding model in tests (fakes are used)
    j.settings.set("research.web_search", False, persist=False)  # tests never search the real web

    class OfflineRouter:  # tests must never call a real AI provider
        def active_provider(self):
            return None

        def refresh(self):
            return {}

        def describe(self):
            return "offline (tests)"

    j.services.router = OfflineRouter()
    approvals = {"answer": True, "seen": []}

    def approver(req):
        approvals["seen"].append(req)
        return approvals["answer"]

    j.security.approver = approver
    j.approvals = approvals
    yield j
    j.services.tasks.shutdown()
    j.store.close()


@pytest.fixture
def workdir():
    d = WORKSPACE_DIR / "_pytest"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _gemini_cooling_reset():
    """2.19: the Gemini rate-limit cool-down is process-wide; no test may inherit another test's."""
    from jarvis.integrations.llm import gemini_provider

    gemini_provider._COOLING.clear()
    yield
    gemini_provider._COOLING.clear()
