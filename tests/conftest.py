from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.shared.acl import StaticAclConfigStore  # noqa: E402
from tests.fakes import FakeLlm  # noqa: E402,F401
from backend.shared.models import UserContext  # noqa: E402
from backend.uc01_chat.skills import SkillRegistry  # noqa: E402

SKILLS_PATH = ROOT / "backend" / "uc01_chat" / "config" / "skills.json"
DEV_ACL_PATH = ROOT / "backend" / "shared" / "config" / "dev_acl.json"


@pytest.fixture
def registry() -> SkillRegistry:
    return SkillRegistry.from_file(SKILLS_PATH)


@pytest.fixture
def acl_store() -> StaticAclConfigStore:
    return StaticAclConfigStore.from_file(DEV_ACL_PATH)


@pytest.fixture
def user() -> UserContext:
    return UserContext(
        user_id="u1",
        email="u1@example.com",
        department="บบญ",
        uc_code="UC-02",
        visible_scopes=["UC-02-9", "UC-02-12"],
    )
