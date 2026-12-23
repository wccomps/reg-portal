"""
Django settings for the competition portal (CCDC for now; CIRCUS later).

Everything deployment-specific comes from environment variables (see
.env.example) or the INI file portal.ini (see portal.ini.example); environment
variables win. Defaults are safe for local development only.
"""

import logging
import os
from pathlib import Path

import dj_database_url

from . import config as portal_config

BASE_DIR = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


def _load_dotenv(path):
    """Minimal .env support: KEY=value lines; real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


_load_dotenv(BASE_DIR / ".env")
CONFIG = portal_config.load(BASE_DIR)


def env(name, default=None):
    """Environment variable, else portal.ini, else the default."""
    value = os.environ.get(name)
    if value is None:
        value = CONFIG.get(name)
    return default if value in (None, "") else value


def env_bool(name, default=False):
    value = env(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=""):
    return [item.strip() for item in env(name, default).split(",") if item.strip()]


DEBUG = env_bool("DJANGO_DEBUG", False)

SECRET_KEY = env("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if not DEBUG:
        raise RuntimeError("DJANGO_SECRET_KEY must be set when DJANGO_DEBUG is off.")
    SECRET_KEY = "dev-only-insecure-key"

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

# Public base URL, used in emailed links (verification, invitations).
SITE_URL = env("SITE_URL", "http://localhost:8000").rstrip("/")
SITE_NAME = env("SITE_NAME", "Competition Registration")
# Optional square logo (a static path, e.g. img/logo-512.png for CIRCUS). Without
# one, the site and admin show the site name as text.
SITE_LOGO = env("SITE_LOGO", "")


INSTALLED_APPS = [
    # Unfold reskins the configuration pages; it must come before the admin.
    # BasicAppConfig, because the default one replaces admin.site with its own
    # and drops our role-based RegistrationAdminSite.
    "unfold.apps.BasicAppConfig",
    "registration.apps.RegistrationAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "mozilla_django_oidc",
    "accounts",
    "core",
    "teams",
    "documents",
    "competitions",
]

MIDDLEWARE = [
    # Answers /healthz before host checks, so Kubernetes probes work by pod IP.
    "core.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Serves collected static files from the app (no separate web server needed).
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Content-Security-Policy (a looser one for the admin portal's scripts).
    "core.middleware.ContentSecurityPolicyMiddleware",
    # Permissions-Policy, and no-store for signed-in pages and private links.
    "core.middleware.PrivacyHeadersMiddleware",
]

ROOT_URLCONF = "registration.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.portal",
            ],
        },
    },
]

WSGI_APPLICATION = "registration.wsgi.application"

DATABASES = {
    "default": dj_database_url.parse(
        env("DATABASE_URL", f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
        conn_max_age=600,
    )
}

if DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3":
    # SQLite has no SELECT FOR UPDATE: reserve its writer before reading the roster.
    DATABASES["default"].setdefault("OPTIONS", {})["transaction_mode"] = "IMMEDIATE"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# Authentication

AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "home"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

# Staff sessions are capped so removing someone from an IdP group takes effect
# within a working day even if they never log out.
SESSION_COOKIE_AGE = int(env("SESSION_COOKIE_AGE", 12 * 60 * 60))
# Behind a TLS-terminating proxy or ingress that sets X-Forwarded-Proto.
if env_bool("BEHIND_PROXY", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = True  # nothing reads it from JavaScript
CSRF_COOKIE_SAMESITE = "Lax"

# HTTPS and browser security headers. HSTS is sent only on HTTPS requests
# (with BEHIND_PROXY, when the proxy says the request came in over HTTPS).
SECURE_HSTS_SECONDS = int(env("SECURE_HSTS_SECONDS", 0 if DEBUG else 365 * 24 * 60 * 60))
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", False)
SECURE_HSTS_PRELOAD = env_bool("SECURE_HSTS_PRELOAD", False)
# Off by default: the proxy (e.g. Cloudflare) usually redirects to HTTPS already,
# and a proxy that doesn't send X-Forwarded-Proto would cause a redirect loop.
SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", False)
SECURE_REDIRECT_EXEMPT = [r"^healthz$"]
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"  # private links never leak to other sites
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# Failed local logins allowed per email+IP before a temporary lockout.
LOGIN_MAX_FAILURES = int(env("LOGIN_MAX_FAILURES", 5))
LOGIN_LOCKOUT_SECONDS = int(env("LOGIN_LOCKOUT_SECONDS", 15 * 60))

# How long emailed verification and invitation links stay valid.
VERIFICATION_MAX_AGE = int(env("VERIFICATION_MAX_AGE", 48 * 60 * 60))  # invitation and verification links
# Password reset links last as long.
PASSWORD_RESET_TIMEOUT = VERIFICATION_MAX_AGE

AUTHENTICATION_BACKENDS = [
    "accounts.backends.LocalBackend",
    "accounts.backends.RolePermissionBackend",
]


# Staff SSO: any standards-compliant OpenID Connect provider (Authentik first).
# Set OIDC_DISCOVERY_URL, or the issuer and endpoints, plus the client credentials.

OIDC_RP_CLIENT_ID = env("OIDC_RP_CLIENT_ID")
OIDC_RP_CLIENT_SECRET = env("OIDC_RP_CLIENT_SECRET")
OIDC_DISCOVERY_URL = env("OIDC_DISCOVERY_URL")
OIDC_OP_ISSUER = env("OIDC_OP_ISSUER")
OIDC_OP_AUTHORIZATION_ENDPOINT = env("OIDC_OP_AUTHORIZATION_ENDPOINT")
OIDC_OP_TOKEN_ENDPOINT = env("OIDC_OP_TOKEN_ENDPOINT")
OIDC_OP_USER_ENDPOINT = env("OIDC_OP_USER_ENDPOINT")
OIDC_OP_JWKS_ENDPOINT = env("OIDC_OP_JWKS_ENDPOINT")
OIDC_OP_LOGOUT_ENDPOINT = env("OIDC_OP_LOGOUT_ENDPOINT")
OIDC_RP_SIGN_ALGO = env("OIDC_RP_SIGN_ALGO", "RS256")
OIDC_RP_SCOPES = env("OIDC_RP_SCOPES", "openid email profile")
OIDC_GROUPS_CLAIM = env("OIDC_GROUPS_CLAIM", "groups")
OIDC_USE_PKCE = True
OIDC_TIMEOUT = 10
OIDC_AUTHENTICATION_CALLBACK_URL = "oidc_authentication_callback"
LOGIN_REDIRECT_URL_FAILURE = "accounts:staff_login_failed"


def _discover_oidc():
    """Fill in unset endpoints from the provider's discovery document."""
    import requests

    try:
        response = requests.get(OIDC_DISCOVERY_URL, timeout=OIDC_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except Exception as exc:  # noqa: BLE001 - never block startup on the IdP
        logger.warning("OIDC discovery failed (%s); staff SSO is disabled.", exc)
        return None


if OIDC_RP_CLIENT_ID and OIDC_DISCOVERY_URL and not (OIDC_OP_TOKEN_ENDPOINT and OIDC_OP_ISSUER):
    _discovery = _discover_oidc()
    if _discovery:
        OIDC_OP_ISSUER = OIDC_OP_ISSUER or _discovery.get("issuer")
        OIDC_OP_AUTHORIZATION_ENDPOINT = OIDC_OP_AUTHORIZATION_ENDPOINT or _discovery.get("authorization_endpoint")
        OIDC_OP_TOKEN_ENDPOINT = OIDC_OP_TOKEN_ENDPOINT or _discovery.get("token_endpoint")
        OIDC_OP_USER_ENDPOINT = OIDC_OP_USER_ENDPOINT or _discovery.get("userinfo_endpoint")
        OIDC_OP_JWKS_ENDPOINT = OIDC_OP_JWKS_ENDPOINT or _discovery.get("jwks_uri")
        OIDC_OP_LOGOUT_ENDPOINT = OIDC_OP_LOGOUT_ENDPOINT or _discovery.get(
            "end_session_endpoint"
        )

OIDC_CONFIGURED = bool(
    OIDC_RP_CLIENT_ID
    and isinstance(OIDC_OP_ISSUER, str)
    and OIDC_OP_ISSUER
    and OIDC_OP_AUTHORIZATION_ENDPOINT
    and OIDC_OP_TOKEN_ENDPOINT
    and OIDC_OP_USER_ENDPOINT
)

# How staff sign in:
#   sso   - single sign-on only (roles from IdP groups)
#   local - email + password accounts managed in the portal (roles from the
#           groups an administrator gives them); SSO is off even if configured
#   both  - either
# Default: sso when SSO is configured, otherwise local.
STAFF_LOGIN = (env("STAFF_LOGIN") or ("sso" if OIDC_CONFIGURED else "local")).strip().lower()
if STAFF_LOGIN not in {"sso", "local", "both"}:
    raise RuntimeError(f"STAFF_LOGIN / [auth] staff_login must be sso, local or both, not {STAFF_LOGIN!r}.")
if STAFF_LOGIN in {"sso", "both"} and not OIDC_CONFIGURED:
    logger.warning("Staff login is %r but SSO isn't configured; staff SSO is unavailable.", STAFF_LOGIN)
OIDC_ENABLED = OIDC_CONFIGURED and STAFF_LOGIN in {"sso", "both"}
LOCAL_STAFF_LOGIN = STAFF_LOGIN in {"local", "both"}
# The break-glass superuser (createsuperuser) can always use a password unless
# this is turned off. Turn it off once SSO is proven, if policy requires.
BREAK_GLASS_LOGIN = env_bool("BREAK_GLASS_LOGIN", True)
if OIDC_ENABLED:
    # mozilla-django-oidc's backend refuses to load without its settings, so it
    # is only registered once SSO is configured.
    AUTHENTICATION_BACKENDS.insert(0, "accounts.backends.StaffOIDCBackend")


# Configuration pages (Django admin, reskinned with Unfold).

def _admin_link(name):
    from django.urls import reverse_lazy

    return reverse_lazy(f"admin:{name}_changelist")


def _static(path):
    def resolve(request):
        from django.templatetags.static import static

        return static(path)

    return resolve


# Sidebar links only administrators see. Team pages are open to every portal role.
ADMIN_ONLY = "registration.admin_site.is_administrator"
ORGANIZERS = "registration.admin_site.is_organizer"

UNFOLD = {
    "SITE_TITLE": f"{SITE_NAME} admin",
    "SITE_HEADER": SITE_NAME,
    "SITE_SUBHEADER": "Admin portal",
    "STYLES": [_static("admin/css/portal.css")],
    "SITE_URL": "/",
    "SITE_ICON": "core.context_processors.site_logo_url",
    "SITE_FAVICONS": "core.context_processors.site_favicons",
    "ENVIRONMENT": "registration.admin_site.environment_label",
    "DASHBOARD_CALLBACK": "registration.admin_site.dashboard",
    "SHOW_VIEW_ON_SITE": False,
    "COLORS": {
        # Tailwind's red palette, matching the logo and Pico's red theme.
        "primary": {
            "50": "oklch(97.1% .013 17.38)",
            "100": "oklch(93.6% .032 17.717)",
            "200": "oklch(88.5% .062 18.334)",
            "300": "oklch(80.8% .114 19.571)",
            "400": "oklch(70.4% .191 22.216)",
            "500": "oklch(63.7% .237 25.331)",
            "600": "oklch(57.7% .245 27.325)",
            "700": "oklch(50.5% .213 27.518)",
            "800": "oklch(44.4% .177 26.899)",
            "900": "oklch(39.6% .141 25.723)",
            "950": "oklch(25.8% .092 26.042)",
        },
    },
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": False,
        "navigation": [
            {
                "title": "Teams",
                "items": [
                    {"title": "Teams", "icon": "groups", "link": _admin_link("teams_team")},
                    {"title": "Documents", "icon": "description", "link": _admin_link("documents_document")},
                    {"title": "Region schedules", "icon": "event_upcoming", "link": _admin_link("core_regionschedule"), "permission": ORGANIZERS},
                    {"title": "Audit log", "icon": "history", "link": _admin_link("core_auditevent"), "permission": ADMIN_ONLY},
                    {"title": "Email log", "icon": "mail", "link": _admin_link("core_emaillog"), "permission": ADMIN_ONLY},
                ],
            },
            {
                "title": "Competitions",
                "items": [
                    {"title": "Competitions", "icon": "emoji_events", "link": _admin_link("competitions_competition"), "permission": ORGANIZERS},
                    {"title": "Submissions", "icon": "upload", "link": _admin_link("competitions_submission"), "permission": ORGANIZERS},
                ],
            },
            {
                "title": "Events",
                "items": [
                    {"title": "Events", "icon": "event", "link": _admin_link("core_event"), "permission": ADMIN_ONLY},
                    {"title": "Event categories", "icon": "label", "link": _admin_link("core_eventcategory"), "permission": ADMIN_ONLY},
                ],
            },
            {
                "title": "Season",
                "items": [
                    {"title": "Seasons", "icon": "calendar_month", "link": _admin_link("core_season"), "permission": ADMIN_ONLY},
                    {"title": "Regions", "icon": "map", "link": _admin_link("core_region"), "permission": ADMIN_ONLY},
                    {"title": "Team states", "icon": "flag", "link": _admin_link("core_teamstate"), "permission": ADMIN_ONLY},
                    {"title": "Status changes", "icon": "alt_route", "link": _admin_link("core_teamtransition"), "permission": ADMIN_ONLY},
                    {"title": "Document types", "icon": "upload_file", "link": _admin_link("documents_documenttype"), "permission": ORGANIZERS},
                    {"title": "Registration questions", "icon": "dynamic_form", "link": _admin_link("core_customfield"), "permission": ORGANIZERS},
                    {"title": "Presentation roles", "icon": "badge", "link": _admin_link("core_presentationrole"), "permission": ADMIN_ONLY},
                    {"title": "Payment pages", "icon": "payments", "link": _admin_link("core_paymentpage"), "permission": ORGANIZERS},
                ],
            },
            {
                "title": "Settings and Access",
                "items": [
                    {"title": "Portal settings", "icon": "settings", "link": _admin_link("core_portalsettings"), "permission": ADMIN_ONLY},
                    {"title": "Role mappings", "icon": "admin_panel_settings", "link": _admin_link("accounts_rolemapping"), "permission": ADMIN_ONLY},
                    {"title": "Users", "icon": "person", "link": _admin_link("accounts_user"), "permission": ADMIN_ONLY},
                ],
            },
        ],
    },
}


# Internationalization

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True


# Static files

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = Path(env("STATIC_ROOT", BASE_DIR / "staticfiles"))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}


# Uploaded documents (resumes, media releases). Kept outside the web root and
# only ever served through the portal's permission-checked download view, so
# never point a web server alias at this directory.
PRIVATE_MEDIA_ROOT = Path(env("PRIVATE_MEDIA_ROOT", BASE_DIR / "private_media"))
DOCUMENT_LINK_MAX_AGE = int(env("DOCUMENT_LINK_MAX_AGE", 48 * 60 * 60))  # upload links: 48 hours


# System email (verification, invitations, notifications). Correspondence
# mailboxes for staff are configured in the admin UI in Phase 2.

EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend"
    if DEBUG
    else "django.core.mail.backends.smtp.EmailBackend",
)
EMAIL_HOST = env("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("EMAIL_PORT", 587))
EMAIL_TIMEOUT = int(env("EMAIL_TIMEOUT", 15))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", False)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", f"{SITE_NAME} <no-reply@wccomps.org>")


LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact": {"()": "registration.redact.RedactFilter"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "filters": ["redact"]}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
}


# Content-Security-Policy. Pages load only this site's own scripts and styles
# (plus the Pico stylesheet from jsDelivr); no frames, plugins or off-site forms.
# The admin portal's UI library (Alpine.js) needs 'unsafe-eval', so it gets its
# own policy (core.middleware.ContentSecurityPolicyMiddleware).
from urllib.parse import urlsplit as _urlsplit  # noqa: E402

from django.utils.csp import CSP  # noqa: E402

_sso_origin = []
if OIDC_OP_AUTHORIZATION_ENDPOINT:
    _parts = _urlsplit(OIDC_OP_AUTHORIZATION_ENDPOINT)
    _sso_origin = [f"{_parts.scheme}://{_parts.netloc}"]

SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, CSP.UNSAFE_INLINE],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE, "https://cdn.jsdelivr.net"],
    "img-src": [CSP.SELF, "data:"],
    "font-src": [CSP.SELF, "data:"],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
    "form-action": [CSP.SELF, *_sso_origin],
}
ADMIN_CSP = {**SECURE_CSP, "script-src": [CSP.SELF, CSP.UNSAFE_INLINE, CSP.UNSAFE_EVAL]}


# Cache, shared by all workers: login lockouts and rate limits count across
# every gunicorn worker. The table is made by `createcachetable` (the image's
# migrate step runs it).
CACHES = {
    "default": {
        "BACKEND": env("CACHE_BACKEND", "django.core.cache.backends.db.DatabaseCache"),
        "LOCATION": env("CACHE_LOCATION", "portal_cache"),
    }
}
