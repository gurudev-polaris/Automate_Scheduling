import os
import shutil
from pathlib import Path

from .base import *  # noqa: F401, F403

DEBUG = False
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "timegrid-vercel-demo-secret-change-in-production")

ALLOWED_HOSTS = [".vercel.app", "localhost", "127.0.0.1"]
CSRF_TRUSTED_ORIGINS = [
    "https://*.vercel.app",
]

# Vercel's filesystem is read-only except /tmp.
# Copy the pre-seeded SQLite snapshot to /tmp/db.sqlite3 on cold start.
_SEED_DB = Path(BASE_DIR) / "seed_db.sqlite3"  # noqa: F405
_TMP_DB = Path("/tmp/db.sqlite3")
if _SEED_DB.exists() and not _TMP_DB.exists():
    shutil.copy2(_SEED_DB, _TMP_DB)

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(_TMP_DB),
        "OPTIONS": {
            "timeout": 20,
        },
    }
}
