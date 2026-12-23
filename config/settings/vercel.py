import os
import shutil
from pathlib import Path

from .base import *  # noqa: F401, F403

DEBUG = False
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "timegrid-vercel-demo-secret-change-in-production")

ALLOWED_HOSTS = [".vercel.app", "localhost", "127.0.0.1"]

# Vercel terminates TLS at the edge proxy. Tell Django to trust X-Forwarded-Proto/Host
# so HTTPS POSTs (login, HTMX edits) pass CSRF verification cleanly.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

CSRF_TRUSTED_ORIGINS = ["https://*.vercel.app"]
for _env_key in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_BRANCH_URL"):
    _host = os.environ.get(_env_key, "").strip().removeprefix("https://").removeprefix("http://").strip("/")
    if _host:
        _origin = f"https://{_host}"
        if _origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(_origin)
        if _host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(_host)

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

_DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if _DATABASE_URL:
    import dj_database_url

    DATABASES = {
        "default": dj_database_url.parse(
            _DATABASE_URL,
            conn_max_age=0,
            ssl_require=True,
        )
    }
else:
    # Vercel's filesystem is read-only except /tmp.
    # Fallback: copy the pre-seeded SQLite snapshot to /tmp/db.sqlite3 on cold start.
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
