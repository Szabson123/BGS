from pathlib import Path
from dotenv import load_dotenv
import os

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(os.path.join(BASE_DIR, '.env'))


SECRET_KEY = os.getenv('SECRET_KEY')
DEBUG = os.getenv('DEBUG')

AUTH_USER_MODEL = 'user.CustomUser'

# Hosty po przecinku w .env, np. ALLOWED_HOSTS=10.140.113.13,127.0.0.1,localhost
# (pusto lokalnie – przy DEBUG Django i tak wpuszcza localhost)
ALLOWED_HOSTS = [h.strip() for h in os.getenv('ALLOWED_HOSTS', '').split(',') if h.strip()]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'drf_spectacular',
    'rest_framework',
    'corsheaders',
    'django_filters',

    'common',
    'user',
    'ur',
    'operatorknowlage',
    'doc',
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'querycount.middleware.QueryCountMiddleware',
]

CORS_ALLOW_CREDENTIALS = True

CORS_ALLOWED_ORIGINS = [
    'http://localhost:5173',
]

CSRF_TRUSTED_ORIGINS = [
    "http://localhost:5173",
]

ROOT_URLCONF = 'BGS.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'BGS.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('DB_NAME'),
        'USER': os.getenv('DB_USER'),
        'PASSWORD': os.getenv('DB_PASSWORD'),
        'HOST': os.getenv('DB_HOST'),
        'PORT': os.getenv('DB_PORT'),
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True

STATIC_URL = 'static/'

MEDIA_URL = '/media/'

MEDIA_ROOT = os.path.join(BASE_DIR, 'media')


REST_FRAMEWORK = {
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_FILTER_BACKENDS': ['django_filters.rest_framework.DjangoFilterBackend']
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'BGS',
    'DESCRIPTION': 'BGS docs',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}


# Start systemu UR (RRRR-MM-DD): analiza warsztatu nie liczy okresu sprzed tej daty (MTBF, dostępność).
# Pusta wartość w .env wyłącza ograniczenie.
UR_ANALYSIS_START_DATE = os.getenv('UR_ANALYSIS_START_DATE', '2026-12-01') or None

EMAIL_BACKEND = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = os.getenv('EMAIL_HOST', '')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '25'))
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', '').lower() in ('1', 'true', 'yes')
EMAIL_TIMEOUT = 15
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', 'BGS <bgs@bitron.pl>')
BGS_APP_URL = os.getenv('BGS_APP_URL', '').rstrip('/')


DOC_CONVERTER_URL = os.getenv('DOC_CONVERTER_URL', '').rstrip('/')
DOC_CONVERTER_API_KEY = os.getenv('DOC_CONVERTER_API_KEY', '')
DOC_CONVERTER_CALLBACK_BASE = os.getenv('DOC_CONVERTER_CALLBACK_BASE', 'http://127.0.0.1:8000').rstrip('/')
DOC_CONVERTER_STALE_MINUTES = int(os.getenv('DOC_CONVERTER_STALE_MINUTES', '15'))
CYCLE_GUARD_OFFLINE_SECONDS = int(os.getenv('CYCLE_GUARD_OFFLINE_SECONDS', '30'))
CYCLE_GUARD_KEY_CONFLICT_SECONDS = int(os.getenv('CYCLE_GUARD_KEY_CONFLICT_SECONDS', '120'))
CYCLE_GUARD_ECLIPSE_API_KEY = os.getenv('CYCLE_GUARD_ECLIPSE_API_KEY', '')

# Testy: szybki hasher haseł. Domyślny PBKDF2 liczy ~3 s na każde zakładane konto,
# a testy zakładają ich setki. Działa tylko przy `manage.py test`, produkcja bez zmian.
import sys  # noqa: E402
if len(sys.argv) > 1 and sys.argv[1] == 'test':
    PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
