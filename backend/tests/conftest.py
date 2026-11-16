import os
import tempfile

from argon2 import PasswordHasher
from cryptography.fernet import Fernet

_tmp = tempfile.mkdtemp(prefix="am-test-")
os.environ.update(
    {
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD_HASH": PasswordHasher().hash("correct-horse-battery"),
        "SESSION_SECRET": "test-session-secret",
        "SECRETS_KEY": Fernet.generate_key().decode(),
        "DATABASE_URL": f"sqlite:///{_tmp}/test.db",
        "SECURE_COOKIES": "false",
        "VALIDATE_TELEGRAM": "false",
        "AGENT_MANAGER_DISABLE_RECONCILER": "1",
        "PICOCLAW_IMAGE": "agent-manager/fake-picoclaw:test",
        "AGENT_NETWORK": "am-test-agents",
        "AGENT_START_TIMEOUT": "40",
        "FRONTEND_DIST": f"{_tmp}/no-frontend",
        "BACKUP_DIR": f"{_tmp}/backups",
        "SITE_VERIFY": "false",
    }
)

import pytest  # noqa: E402

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmn"
TOKEN2 = "987654321:AAAnotherFakeTokenForTests_abcdefghijk"


@pytest.fixture
def token():
    return TOKEN


@pytest.fixture
def token2():
    return TOKEN2
