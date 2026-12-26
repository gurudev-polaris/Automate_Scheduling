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

# Serve Django Admin / DRF static assets directly via WhiteNoise on @vercel/python
# (without requiring a separate collectstatic build step).
STATIC_URL = "/static/"
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    *[m for m in MIDDLEWARE if m != "django.middleware.security.SecurityMiddleware"],  # noqa: F405
]
WHITENOISE_USE_FINDERS = True

_DATABASE_URL = os.environ.get("DATABASE_URL", "").strip().strip('"').strip("'")
if _DATABASE_URL:
    from urllib.parse import parse_qsl, unquote, urlparse

    _parsed = urlparse(_DATABASE_URL)
    _query = dict(parse_qsl(_parsed.query, keep_blank_values=True))
    _query.pop("channel_binding", None)
    _sslmode = _query.get("sslmode", "require")

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _parsed.path.lstrip("/") or "neondb",
            "USER": unquote(_parsed.username or ""),
            "PASSWORD": unquote(_parsed.password or ""),
            "HOST": _parsed.hostname or "",
            "PORT": str(_parsed.port or 5432),
            "CONN_MAX_AGE": 0,
            "OPTIONS": {
                "sslmode": _sslmode,
            },
        }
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
