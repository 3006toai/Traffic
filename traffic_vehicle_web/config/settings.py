import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = "django-insecure-change-me"

DEBUG = True

ALLOWED_HOSTS = []

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "detector",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

LANGUAGE_CODE = "vi"

TIME_ZONE = "Asia/Ho_Chi_Minh"

USE_I18N = True

USE_TZ = True

STATIC_URL = "static/"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

MODEL_PATH = BASE_DIR / "models" / "best1.pt"

POWERBI_ENABLED = os.getenv("POWERBI_ENABLED", "false").lower() == "true"
POWERBI_PUSH_URL = os.getenv("POWERBI_PUSH_URL", "")
POWERBI_PUSH_INTERVAL_SECONDS = int(os.getenv("POWERBI_PUSH_INTERVAL_SECONDS", "20"))

STATS_WRITE_INTERVAL_SECONDS = int(os.getenv("STATS_WRITE_INTERVAL_SECONDS", "300"))
STATS_OUTPUT_DIR = os.getenv("STATS_OUTPUT_DIR", str(MEDIA_ROOT / "results"))

CSV_EXPORT_INTERVAL_CHOICES = [
    (60, "1 phut"),
    (120, "2 phut"),
    (300, "5 phut"),
    (600, "10 phut"),
    (900, "15 phut"),
    (1800, "30 phut"),
]
CSV_EXPORT_INTERVAL_SECONDS_DEFAULT = 300
CSV_EXPORT_INTERVAL_SECONDS = int(os.getenv("CSV_EXPORT_INTERVAL_SECONDS", "300"))
CSV_OUTPUT_DIR = os.getenv("CSV_OUTPUT_DIR", str(MEDIA_ROOT / "csv_exports"))

DEFAULT_ROAD_TYPE = "noi_do"

ROAD_TYPE_CAPACITY = {
    "cao_toc": 2000,
    "quoc_lo": 1400,
    "noi_do": 800,
    "hem": 400,
}
ROAD_TYPE_LABELS = {
    "cao_toc": "Cao toc",
    "quoc_lo": "Quoc lo",
    "noi_do": "Duong noi do",
    "hem": "Hem",
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
