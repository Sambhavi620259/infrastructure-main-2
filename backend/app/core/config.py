"""Implementation file: app/core/config.py"""
import os
import re
from typing import List, Union
from pydantic import field_validator
from sqlalchemy.engine import make_url
from pydantic_settings import BaseSettings, SettingsConfigDict


_DEFAULT_SECRET = "production-itam-super-secret-key-change-me-2026"
_DEFAULT_DATABASE_URL = "postgresql+psycopg2://itam_user:itam_password@localhost:5432/itam_db"
_DEFAULT_CORS = "http://localhost:3000,http://localhost:3001,http://127.0.0.1:3000,http://127.0.0.1:3001"


# "development" and "test" are local modes (relaxed defaults, API docs on). "staging" and "production" are deployed modes:
# identical safety checks, no API docs, HSTS. Anything else (a typo such as "prod") is refused at start-up.
LOCAL_ENVIRONMENTS = ("development", "test")
DEPLOYED_ENVIRONMENTS = ("staging", "production")
KNOWN_ENVIRONMENTS = LOCAL_ENVIRONMENTS + DEPLOYED_ENVIRONMENTS

# What a host name / database name may look like when it is shown in an error message (see Settings._database_pin_problems).
_PLAIN_HOST = re.compile(r"[A-Za-z0-9._-]{1,255}")
_PLAIN_NAME = re.compile(r"[A-Za-z0-9._$-]{1,255}")


def _plain(value, pattern) -> str:
    """Quote a host / database name for an error message, or hide anything that does not look like one."""
    return repr(value) if isinstance(value, str) and pattern.fullmatch(value) else "(not a plain name)"


class Settings(BaseSettings):
    PROJECT_NAME: str = "ITAM Enterprise API"
    # One of: development, test, staging, production (see KNOWN_ENVIRONMENTS). Staging and production run the SAME
    # safety checks and hardening; any other value is refused at start-up.
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development")
    API_V1_STR: str = "/api"
    
    # Server configuration
    SERVER_HOST: str = "0.0.0.0"
    SERVER_PORT: int = 8000
    
    # Database Connection
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL", 
        _DEFAULT_DATABASE_URL
    )

    # JWT Security settings
    SECRET_KEY: str = os.getenv("JWT_SECRET", _DEFAULT_SECRET)
    ALGORITHM: str = "HS256"
    # Session lifetime; a token also stops working as soon as its owner's password changes.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", str(60 * 12)))

    # CORS Configuration (Supports both port 3000 and 3001 for Next.js dev server shifts)
    CORS_ORIGINS: Union[str, List[str]] = os.getenv(
        "CORS_ORIGINS", 
        _DEFAULT_CORS
    )

    # Optional first Super Admin, created on startup only when both are set and
    # no Super Admin exists yet. Otherwise the first Super Admin registers.
    SEED_SUPER_ADMIN_EMAIL: str = os.getenv("SEED_SUPER_ADMIN_EMAIL", "")
    SEED_SUPER_ADMIN_PASSWORD: str = os.getenv("SEED_SUPER_ADMIN_PASSWORD", "")

    # Attempts per client IP per minute on sign-in and registration.
    AUTH_RATE_LIMIT_PER_MINUTE: int = int(os.getenv("AUTH_RATE_LIMIT_PER_MINUTE", "20"))

    # How many reverse proxies in front of this app each append to X-Forwarded-For.
    # 0 (default) ignores that header and uses the connection's own address, so a
    # caller cannot pick the address the rate limit sees. Behind one proxy use 1;
    # Vercel -> Render use 2.
    TRUSTED_PROXY_COUNT: int = int(os.getenv("TRUSTED_PROXY_COUNT", "0"))
    # Shared secret between the frontend proxy and this API (also set as BACKEND_PROXY_KEY on the
    # frontend). When set, the visitor address is taken only from requests that carry it, so a
    # caller who reaches the API directly cannot choose the address the limits see.
    PROXY_SHARED_SECRET: str = os.getenv("PROXY_SHARED_SECRET", "")
    # Failed sign-ins per account per 15 minutes before the account is paused.
    LOGIN_FAILURE_LIMIT: int = int(os.getenv("LOGIN_FAILURE_LIMIT", "10"))

    # Public sign-up switches. All default to closed: IT Admins and users are created by the
    # Super Admin (and IT Admins create users in their own organization). Turn one on only for
    # a deliberate self-service setup. IT Agents who sign up on their own have no organization
    # until the Super Admin places them. The first Super Admin comes from SEED_SUPER_ADMIN_*; setting
    # ALLOW_PUBLIC_SUPER_ADMIN_SIGNUP=true lets the first visitor register as Super Admin instead (only one
    # Super Admin is ever allowed), which is for a deliberate first-run setup only.
    ALLOW_PUBLIC_IT_ADMIN_SIGNUP: bool = os.getenv("ALLOW_PUBLIC_IT_ADMIN_SIGNUP", "false").lower() in ("1", "true", "yes")
    ALLOW_PUBLIC_AGENT_SIGNUP: bool = os.getenv("ALLOW_PUBLIC_AGENT_SIGNUP", "false").lower() in ("1", "true", "yes")
    ALLOW_PUBLIC_SUPER_ADMIN_SIGNUP: bool = os.getenv("ALLOW_PUBLIC_SUPER_ADMIN_SIGNUP", "false").lower() in ("1", "true", "yes")

    # CloudFront origin verification. When ORIGIN_VERIFY_SECRET is set, every request must carry the header
    # "X-Origin-Verify: <that value>", which CloudFront adds as an ORIGIN CUSTOM HEADER. A request that went
    # round CloudFront (straight to the instance) has no such header and is refused with 403. Empty = off
    # (local development and Docker). ORIGIN_VERIFY_SECRET_PREVIOUS is accepted as well, only to rotate the
    # secret without downtime. Never log, print or return either value. See deploy/cloudfront/README.md.
    ORIGIN_VERIFY_SECRET: str = os.getenv("ORIGIN_VERIFY_SECRET", "")
    ORIGIN_VERIFY_SECRET_PREVIOUS: str = os.getenv("ORIGIN_VERIFY_SECRET_PREVIOUS", "")
    # In staging and production ORIGIN_VERIFY_SECRET is REQUIRED (start-up is refused without it). Set this to true only
    # for a deployment that has no CloudFront in front, such as the Docker Compose and Render setups: it logs a warning.
    ALLOW_MISSING_ORIGIN_VERIFY: bool = os.getenv("ALLOW_MISSING_ORIGIN_VERIFY", "false").lower() in ("1", "true", "yes")

    # Optional guard against pointing an environment at another environment's database (for example staging at the
    # production RDS). When set, the host / database name in DATABASE_URL must match exactly (case-insensitive) or
    # start-up is refused. Keep them in the environment's own non-secret config file (itam.env), NOT next to the
    # DATABASE_URL secret: they then come from a different place than the URL. Unset = a warning at start-up.
    EXPECTED_DATABASE_HOST: str = os.getenv("EXPECTED_DATABASE_HOST", "")
    EXPECTED_DATABASE_NAME: str = os.getenv("EXPECTED_DATABASE_NAME", "")

    # Largest request body the API accepts, in bytes (file uploads are base64 in JSON).
    MAX_REQUEST_BODY_BYTES: int = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(8 * 1024 * 1024)))

    # Database connections.
    DB_POOL_SIZE: int = int(os.getenv("DB_POOL_SIZE", "10"))
    DB_MAX_OVERFLOW: int = int(os.getenv("DB_MAX_OVERFLOW", "10"))

    @property
    def environment_name(self) -> str:
        return self.ENVIRONMENT.strip().lower()

    @property
    def is_production(self) -> bool:
        return self.environment_name == "production"

    @property
    def is_local(self) -> bool:
        """development or test. Anything else, including an unknown value, gets the hardened behaviour."""
        return self.environment_name in LOCAL_ENVIRONMENTS

    @property
    def is_deployed(self) -> bool:
        """staging or production: the same safety checks and hardening apply to both."""
        return self.environment_name in DEPLOYED_ENVIRONMENTS

    def check_production_safety(self) -> None:
        """Fail fast instead of running a deployed environment (staging or production) with unsafe settings.

        Name kept for compatibility (deploy.sh and the start-up code call it). Also refuses unknown ENVIRONMENT values.
        """
        if self.environment_name not in KNOWN_ENVIRONMENTS:
            raise RuntimeError(
                f"Unknown ENVIRONMENT {self.ENVIRONMENT!r}: use one of {', '.join(KNOWN_ENVIRONMENTS)}"
            )
        if not self.is_deployed:
            return
        problems = []
        if self.SECRET_KEY == _DEFAULT_SECRET or len(self.SECRET_KEY) < 32:
            problems.append("JWT_SECRET must be set to a random value of at least 32 characters")
        if "CHANGE_ME" in self.SECRET_KEY or "CHANGE_ME" in self.DATABASE_URL:
            problems.append("a CHANGE_ME placeholder from the example environment file is still in JWT_SECRET or DATABASE_URL")
        if self.ORIGIN_VERIFY_SECRET_PREVIOUS and not self.ORIGIN_VERIFY_SECRET:
            problems.append("ORIGIN_VERIFY_SECRET_PREVIOUS is set but ORIGIN_VERIFY_SECRET is not")
        for name in ("ORIGIN_VERIFY_SECRET", "ORIGIN_VERIFY_SECRET_PREVIOUS"):
            value = getattr(self, name)
            if value and (len(value) < 32 or "CHANGE_ME" in value):
                problems.append(f"{name} must be a random value of at least 32 characters (not a placeholder)")
        if not self.ORIGIN_VERIFY_SECRET and not self.ALLOW_MISSING_ORIGIN_VERIFY:
            problems.append(
                "ORIGIN_VERIFY_SECRET is required (the CloudFront X-Origin-Verify header value, 32+ random characters); "
                "set ALLOW_MISSING_ORIGIN_VERIFY=true only for a deployment with no CloudFront in front, such as Docker Compose or Render"
            )
        for name in ("ORIGIN_VERIFY_SECRET", "ORIGIN_VERIFY_SECRET_PREVIOUS"):
            value = getattr(self, name)
            if value and value == self.SECRET_KEY:
                problems.append(f"{name} must be different from JWT_SECRET")
        problems.extend(self._database_pin_problems())
        if self.DATABASE_URL == _DEFAULT_DATABASE_URL:
            problems.append("DATABASE_URL is not set (the development default must never run in production)")
        elif "itam_password" in self.DATABASE_URL:
            problems.append("DATABASE_URL still uses the example database password")
        if not self.DATABASE_URL.startswith("postgresql"):
            problems.append("DATABASE_URL must point to PostgreSQL (SQLite is for local tests only)")
        if self.CORS_ORIGINS == [i.strip() for i in _DEFAULT_CORS.split(",")]:
            problems.append("CORS_ORIGINS is not set (it must list your real frontend origin)")
        if not self.CORS_ORIGINS:
            problems.append("CORS_ORIGINS must not be empty")
        if any(origin == "*" for origin in self.CORS_ORIGINS):
            problems.append("CORS_ORIGINS must list your real frontend origins, not *")
        if problems:
            raise RuntimeError(f"Unsafe {self.environment_name} configuration: " + "; ".join(problems))

    def _database_pin_problems(self) -> List[str]:
        """EXPECTED_DATABASE_HOST / _NAME against DATABASE_URL.

        Every value that reaches an error message goes through _plain(): it is echoed only when it looks like a host or a
        database name, otherwise the message says "(not a plain name)". So no URL, user, password or other unexpected
        text can be printed, whether it came from DATABASE_URL or from the EXPECTED_* settings themselves, and the
        parser's own message (which would quote the URL) is never used."""
        host_pin, name_pin = self.EXPECTED_DATABASE_HOST, self.EXPECTED_DATABASE_NAME
        if not (host_pin or name_pin):
            return []
        problems = []
        if host_pin and not _PLAIN_HOST.fullmatch(host_pin):
            problems.append("EXPECTED_DATABASE_HOST is not a plain host name (letters, digits, dots, hyphens, underscores only)")
            host_pin = ""
        if name_pin and not _PLAIN_NAME.fullmatch(name_pin):
            problems.append("EXPECTED_DATABASE_NAME is not a plain database name (letters, digits, dots, hyphens, underscores, $ only)")
            name_pin = ""
        if not (host_pin or name_pin):
            return problems
        try:
            url = make_url(self.DATABASE_URL)
        except Exception:
            return problems + ["DATABASE_URL could not be read, so EXPECTED_DATABASE_HOST / EXPECTED_DATABASE_NAME cannot be checked"]
        if host_pin and (url.host or "").lower() != host_pin.lower():
            problems.append(
                f"DATABASE_URL points at host {_plain(url.host, _PLAIN_HOST)} but EXPECTED_DATABASE_HOST is {_plain(host_pin, _PLAIN_HOST)}: "
                "this environment is configured with another environment's database"
            )
        if name_pin and (url.database or "").lower() != name_pin.lower():
            problems.append(
                f"DATABASE_URL uses database {_plain(url.database, _PLAIN_NAME)} but EXPECTED_DATABASE_NAME is {_plain(name_pin, _PLAIN_NAME)}"
            )
        return problems

    @field_validator("ALLOW_MISSING_ORIGIN_VERIFY", mode="before")
    @classmethod
    def empty_opt_out_is_false(cls, v):
        """`ALLOW_MISSING_ORIGIN_VERIFY=` (an empty value in an env file) means the default, not a crash."""
        return False if isinstance(v, str) and not v.strip() else v

    @field_validator("EXPECTED_DATABASE_HOST", "EXPECTED_DATABASE_NAME", mode="after")
    @classmethod
    def trim_expected_database(cls, v: str) -> str:
        return v.strip()

    @field_validator("ORIGIN_VERIFY_SECRET", "ORIGIN_VERIFY_SECRET_PREVIOUS", mode="after")
    @classmethod
    def trim_origin_secret(cls, v: str) -> str:
        """A trailing space or newline from an env file must not become part of the secret."""
        return v.strip()

    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def use_psycopg2_driver(cls, v: str) -> str:
        """Hosts such as Render give postgres:// or postgresql:// URLs; the installed driver is psycopg2."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg2://" + v[len(prefix):]
        return v

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",") if i.strip()]
        elif isinstance(v, list):
            return v
        raise ValueError(v)

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=".env",
        extra="ignore"
    )


settings = Settings()