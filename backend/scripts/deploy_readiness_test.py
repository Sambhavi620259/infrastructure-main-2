"""
Deployment-readiness checks for the EC2 + uvicorn + systemd + RDS PostgreSQL target.

Starts the real API as a separate OS process (the way systemd would), on a throw-away
SQLite file (the process is NOT in a deployed mode, so SQLite is allowed here), and checks:

  * production configuration validation (unsafe settings are refused, valid ones accepted)
  * the process starts with no Authify / SSO configuration at all
  * liveness vs readiness (/api/health/live, /api/health/ready, /api/health)
  * graceful shutdown on SIGTERM, restart, and logs that never contain secrets
  * uploaded files survive a restart (they live in the database, not in a release directory)
  * production mode: API docs are not published, and start-up with missing config fails safely

    cd backend && .venv/bin/python scripts/deploy_readiness_test.py

Exits non-zero if any check fails. PostgreSQL itself is checked by the other scripts
(see AWS_DEPLOYMENT_READINESS_REPORT.md); nothing here touches a real database.
"""
import base64
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, BACKEND)

WORKDIR = tempfile.mkdtemp(prefix="itam-deploy-")
DB_FILE = os.path.join(WORKDIR, "itam.db")
JWT = "deploy-readiness-test-secret-0123456789abcdef0123456789"
DB_PASSWORD_MARKER = "S3cretDbPassw0rd"  # used only in config-validation strings, to prove it is never logged

# The test process shares the secret with the server process so it can sign tokens.
os.environ["JWT_SECRET"] = JWT
os.environ["DATABASE_URL"] = f"sqlite:///{DB_FILE}"
for name in list(os.environ):
    if "AUTHIFY" in name.upper() or name.upper().startswith("SSO"):
        del os.environ[name]

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.core.database import Base  # noqa: E402
from app.core.security import issue_token  # noqa: E402
from app.models.models import AssetCategory, Company, PlatformRole, Subscription, User  # noqa: E402

RESULTS = []


def check(label, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + ("" if ok else f"  -> {detail}"))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- production config
print("Production configuration validation")
GOOD = dict(
    ENVIRONMENT="production",
    SECRET_KEY="x" * 48,
    DATABASE_URL=f"postgresql+psycopg2://itam:{DB_PASSWORD_MARKER}@itam.abc.eu-west-1.rds.amazonaws.com:5432/itam",
    CORS_ORIGINS="https://itam.example.com",
    # Most checks below are about other rules, so this base config carries the explicit opt-out; the origin-secret
    # rules themselves are tested without it in "Origin verification and database pin" further down.
    ALLOW_MISSING_ORIGIN_VERIFY=True,
)


def refused(**changes):
    values = {**GOOD, **changes}
    try:
        Settings(**values).check_production_safety()
    except RuntimeError as error:
        return str(error)
    return None


try:
    Settings(**GOOD).check_production_safety()
    check("a complete production configuration is accepted", True)
except RuntimeError as error:
    check("a complete production configuration is accepted", False, error)
msg = refused(SECRET_KEY="production-itam-super-secret-key-change-me-2026")
check("the built-in JWT secret is refused in production", msg and "JWT_SECRET" in msg, msg)
msg = refused(SECRET_KEY="short")
check("a short JWT secret is refused in production", msg and "JWT_SECRET" in msg, msg)
msg = refused(DATABASE_URL="sqlite:///./itam.db")
check("SQLite is refused in production", msg and "PostgreSQL" in msg, msg)
msg = refused(DATABASE_URL="postgresql+psycopg2://itam_user:itam_password@localhost:5432/itam_db")
check("the development database default is refused in production", msg and "DATABASE_URL" in msg, msg)
msg = refused(DATABASE_URL="postgresql+psycopg2://u:itam_password@rds.example.com:5432/itam")
check("the example database password is refused in production", msg and "example database password" in msg, msg)
msg = refused(CORS_ORIGINS="*")
check("CORS * is refused in production", msg and "CORS_ORIGINS" in msg, msg)
msg = refused(CORS_ORIGINS="http://localhost:3000,http://localhost:3001,http://127.0.0.1:3000,http://127.0.0.1:3001")
check("the development CORS default is refused in production", msg and "CORS_ORIGINS" in msg, msg)
check("the error message never repeats the database password", msg is not None and DB_PASSWORD_MARKER not in (refused(SECRET_KEY="short") or ""), "")
try:
    Settings(**{**GOOD, "ENVIRONMENT": "development", "SECRET_KEY": "short", "DATABASE_URL": "sqlite:///x.db"}).check_production_safety()
    check("development mode still allows local settings", True)
except RuntimeError as error:
    check("development mode still allows local settings", False, error)
ORIGIN_GOOD = "o" + "Kx9" * 15  # 46 characters
try:
    Settings(**GOOD, ORIGIN_VERIFY_SECRET=ORIGIN_GOOD).check_production_safety()
    check("a long random origin-verification secret is accepted in production", True)
except RuntimeError as error:
    check("a long random origin-verification secret is accepted in production", False, error)
msg = refused(ORIGIN_VERIFY_SECRET="short-secret")
check("a short origin-verification secret is refused in production", msg and "ORIGIN_VERIFY_SECRET" in msg, msg)
msg = refused(ORIGIN_VERIFY_SECRET="CHANGE_ME" + "x" * 40)
check("a CHANGE_ME placeholder origin-verification secret is refused in production", msg and "ORIGIN_VERIFY_SECRET" in msg, msg)
msg = refused(ORIGIN_VERIFY_SECRET_PREVIOUS=ORIGIN_GOOD)
check("a previous secret without a current one is refused", msg and "ORIGIN_VERIFY_SECRET_PREVIOUS" in msg, msg)
msg = refused(ORIGIN_VERIFY_SECRET=ORIGIN_GOOD, ORIGIN_VERIFY_SECRET_PREVIOUS="tiny")
check("a short previous secret is refused too", msg and "ORIGIN_VERIFY_SECRET_PREVIOUS" in msg, msg)
check("a trailing newline from an env file is not part of the secret", Settings(**GOOD, ORIGIN_VERIFY_SECRET=ORIGIN_GOOD + "\n").ORIGIN_VERIFY_SECRET == ORIGIN_GOOD)
check("the error message never repeats the origin-verification secret", ORIGIN_GOOD not in (refused(ORIGIN_VERIFY_SECRET=ORIGIN_GOOD, SECRET_KEY="short") or ""))
check("postgres:// URLs from a host are upgraded to the installed driver",
      Settings(**{**GOOD, "DATABASE_URL": "postgres://u:p@h:5432/d"}).DATABASE_URL.startswith("postgresql+psycopg2://"))

# --------------------------------------------------------------------------- schema + fixtures
engine = create_engine(f"sqlite:///{DB_FILE}", connect_args={"check_same_thread": False})
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine)
with Session() as db:
    company = Company(name="Deploy Co", code="DEP")
    db.add(company)
    db.flush()
    db.add(Subscription(company_id=company.id, plan="ENTERPRISE", user_limit=50, asset_limit=50))
    admin = User(email="admin@deploy.example.com", hashed_password="x", full_name="Admin", role=PlatformRole.IT_ADMIN,
                 company_id=company.id, status="ACTIVE")
    agent = User(email="agent@deploy.example.com", hashed_password="x", full_name="Agent", role=PlatformRole.EMPLOYEE,
                 company_id=company.id, status="ACTIVE")
    db.add_all([admin, agent])
    category = AssetCategory(company_id=company.id, name="Laptop")
    db.add(category)
    db.flush()
    ADMIN_TOKEN, AGENT_TOKEN, CATEGORY = issue_token(admin), issue_token(agent), category.id
    db.commit()

# --------------------------------------------------------------------------- real server process
LOG_FILE = os.path.join(WORKDIR, "server.log")


def start_server(port, extra_env=None, database=None):
    env = {k: v for k, v in os.environ.items() if "AUTHIFY" not in k.upper()}
    env.update({"DATABASE_URL": database or f"sqlite:///{DB_FILE}", "JWT_SECRET": JWT, "ENVIRONMENT": "development",
                "LOG_LEVEL": "INFO", "PYTHONUNBUFFERED": "1"})
    env.update(extra_env or {})
    log = open(LOG_FILE, "ab")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--no-proxy-headers"],
        cwd=BACKEND, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    return process


def wait_up(port, process, seconds=30):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if process.poll() is not None:
            return False
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health/live", timeout=1)
            return True
        except Exception:
            time.sleep(0.2)
    return False


def http(port, method, path, body=None, token=None, raw=False):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api{path}", data=json.dumps(body).encode() if body is not None else None, method=method,
        headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = response.read()
            return response.status, (data if raw else json.loads(data or b"{}"))
    except urllib.error.HTTPError as error:
        data = error.read()
        try:
            return error.code, (data if raw else json.loads(data))
        except Exception:
            return error.code, data


print("Server process: start, health, no Authify")
port = free_port()
server = start_server(port)
up = wait_up(port, server)
check("the API starts as its own process with no Authify / SSO configuration", up, open(LOG_FILE).read()[-400:])
code, data = http(port, "GET", "/health/live")
check("liveness answers 200", code == 200 and data == {"status": "ok"}, (code, data))
code, data = http(port, "GET", "/health/ready")
check("readiness answers 200 while the database is up", code == 200 and data == {"status": "ok"}, (code, data))
code, data = http(port, "GET", "/health")
check("/api/health (existing monitors and Docker) still answers 200", code == 200, (code, data))
check("health responses carry no sensitive detail", all(key == "status" for key in data), data)
code, data = http(port, "GET", "/auth/registration-options")
check("independent sign-in works without any SSO provider (registration options answer)", code == 200, (code, data))
code, data = http(port, "GET", "/profile", token=ADMIN_TOKEN)
check("a locally issued token is accepted: authentication is independent of Authify", code == 200, (code, data))
code, data = http(port, "GET", "/profile", token="not-a-token")
check("an invalid token is refused (401)", code == 401, (code, data))

print("Origin verification in a real process")
ORIGIN_SECRET = "p" + "Qr7" * 14
WRONG_SECRET = "w" + "Zt3" * 14
port_o = free_port()
server_o = start_server(port_o, {"ORIGIN_VERIFY_SECRET": ORIGIN_SECRET})
check("the API starts with origin verification on", wait_up(port_o, server_o), open(LOG_FILE).read()[-300:])


def call_o(path, token=None, headers=None):
    request = urllib.request.Request(f"http://127.0.0.1:{port_o}/api{path}", headers={**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


check("a request without the header is refused (403)", call_o("/profile", ADMIN_TOKEN) == 403)
check("a request with a wrong header is refused (403)", call_o("/profile", ADMIN_TOKEN, {"X-Origin-Verify": WRONG_SECRET}) == 403)
check("a request with the right header is accepted", call_o("/profile", ADMIN_TOKEN, {"X-Origin-Verify": ORIGIN_SECRET}) == 200)
check("the health endpoints stay open for the deploy script", call_o("/health/ready") == 200 and call_o("/health/live") == 200)
server_o.send_signal(signal.SIGTERM)
server_o.wait(timeout=20)
log_o = open(LOG_FILE).read()
check("start-up says origin verification is on", "Origin verification is on" in log_o, log_o[-300:])
check("the refusal is logged without any header value", "without a valid origin verification header" in log_o, log_o[-300:])
check("the log never contains the secret or the wrong value that was sent", ORIGIN_SECRET not in log_o and WRONG_SECRET not in log_o)

print("File upload survives a restart")
code, ticket = http(port, "POST", "/asset-requests", {"asset_category_id": CATEGORY, "reason": "needs a laptop"}, token=AGENT_TOKEN)
check("a ticket can be created", code == 201, (code, ticket))
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + os.urandom(64)).decode()
code, att = http(port, "POST", f"/asset-requests/{ticket.get('id')}/attachments",
                 {"filename": "photo.png", "content_type": "image/png", "data": PNG}, token=AGENT_TOKEN)
check("a PNG attachment uploads", code == 201 and att.get("size", 0) > 0, (code, att))
code, before = http(port, "GET", f"/asset-requests/{ticket.get('id')}/attachments/{att.get('id')}", token=AGENT_TOKEN, raw=True)
check("and downloads", code == 200 and before == base64.b64decode(PNG), (code, str(before)[:60]))
code, bad = http(port, "POST", f"/asset-requests/{ticket.get('id')}/attachments",
                 {"filename": "evil.png", "content_type": "image/png", "data": base64.b64encode(b"<script>").decode()}, token=AGENT_TOKEN)
check("a file whose content does not match its type is refused (400)", code == 400, (code, bad))

print("Graceful shutdown and restart")
server.send_signal(signal.SIGTERM)
try:
    exit_code = server.wait(timeout=20)
except subprocess.TimeoutExpired:
    server.kill()
    exit_code = "timeout"
# uvicorn finishes its shutdown, then re-raises SIGTERM, so a clean stop shows as 0 or -15 (143 under a shell).
check("SIGTERM stops the process (it exits by itself, it is not killed)", exit_code in (0, -signal.SIGTERM), exit_code)
log = open(LOG_FILE).read()
check("start-up is logged", "ITAM API started" in log, log[-300:])
check("shutdown is logged", "ITAM API shutting down" in log and "ITAM API stopped" in log, log[-300:])
port2 = free_port()
server = start_server(port2)
check("the process starts again after being stopped", wait_up(port2, server), open(LOG_FILE).read()[-300:])
code, after = http(port2, "GET", f"/asset-requests/{ticket.get('id')}/attachments/{att.get('id')}", token=AGENT_TOKEN, raw=True)
check("the uploaded file is still there after the restart (stored in the database)", code == 200 and after == before, code)
code, other = http(port2, "GET", f"/asset-requests/{ticket.get('id')}/attachments/{att.get('id')}")
check("the file is not downloadable without signing in (401)", code == 401, code)
server.send_signal(signal.SIGTERM)
server.wait(timeout=20)
log = open(LOG_FILE).read()
check("logs never contain the JWT secret", JWT not in log)
check("logs never contain the tokens", ADMIN_TOKEN not in log and AGENT_TOKEN not in log)

print("Readiness with the database gone (in-process)")
import threading  # noqa: E402
import uvicorn  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.main import app  # noqa: E402

broken = sessionmaker(bind=create_engine("sqlite:////nonexistent-folder/itam.db", connect_args={"check_same_thread": False}))


def broken_db():
    session = broken()
    try:
        yield session
    finally:
        session.close()


app.dependency_overrides[get_db] = broken_db
PORT_B = free_port()
inproc = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT_B, log_level="critical", lifespan="off", proxy_headers=False))
threading.Thread(target=inproc.run, daemon=True).start()
while not inproc.started:
    time.sleep(0.05)
code, data = http(PORT_B, "GET", "/health/live")
check("liveness stays 200 when the database is unavailable", code == 200, (code, data))
code, data = http(PORT_B, "GET", "/health/ready")
check("readiness answers 503 when the database is unavailable", code == 503, (code, data))
check("and says only 'unavailable'", data == {"status": "unavailable"}, data)
code, data = http(PORT_B, "GET", "/health")
check("/api/health answers 503 as well", code == 503, (code, data))
code, data = http(PORT_B, "POST", "/auth/login", {"email": "a@b.com", "password": "password123"})
body = json.dumps(data) if not isinstance(data, bytes) else data.decode(errors="replace")
check("an API error caused by the database never reveals internals (no SQL, path or driver names)",
      code >= 500 and "sqlite" not in body.lower() and "Traceback" not in body and "nonexistent" not in body
      and "sqlalchemy" not in body.lower(), (code, body[:200]))
app.dependency_overrides.clear()
inproc.should_exit = True

print("Production mode (separate processes; nothing connects to a database)")
PROD_ENV = {
    "ENVIRONMENT": "production", "JWT_SECRET": JWT,
    "DATABASE_URL": f"postgresql+psycopg2://itam:{DB_PASSWORD_MARKER}@127.0.0.1:1/itam",
    "CORS_ORIGINS": "https://itam.example.com",
}
probe = ("import os; from app.main import app; "
         "print('docs=%s openapi=%s redoc=%s' % (app.docs_url, app.openapi_url, app.redoc_url))")
result = subprocess.run([sys.executable, "-c", probe], cwd=BACKEND, env={**os.environ, **PROD_ENV}, capture_output=True, text=True)
check("in production the interactive API docs and schema are not published",
      "docs=None openapi=None redoc=None" in result.stdout, result.stdout + result.stderr[-200:])
# Missing config: must fail to start, say why, and not print secrets.
bad_env = {k: v for k, v in os.environ.items() if k not in ("JWT_SECRET", "DATABASE_URL", "CORS_ORIGINS")}
bad_env.update({"ENVIRONMENT": "production", "DATABASE_URL": f"postgresql+psycopg2://itam:{DB_PASSWORD_MARKER}@127.0.0.1:1/itam"})
port3 = free_port()
log3 = os.path.join(WORKDIR, "prod-missing.log")
with open(log3, "wb") as handle:
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port3)],
                               cwd=BACKEND, env=bad_env, stdout=handle, stderr=subprocess.STDOUT)
    try:
        code3 = process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        code3 = "still running"
text = open(log3).read()
check("start-up fails (non-zero exit) when production configuration is missing", code3 not in (0, "still running"), code3)
check("and the log says what is unsafe", "Unsafe production configuration" in text and "JWT_SECRET" in text, text[-300:])
check("and the log does not contain the database password", DB_PASSWORD_MARKER not in text, text[-300:])

print("Environment modes: development, test, staging, production (and unknown values)")
UNSAFE = {
    "built-in JWT secret": dict(SECRET_KEY="production-itam-super-secret-key-change-me-2026"),
    "short JWT secret": dict(SECRET_KEY="short"),
    "SQLite": dict(DATABASE_URL="sqlite:///./itam.db"),
    "development database default": dict(DATABASE_URL="postgresql+psycopg2://itam_user:itam_password@localhost:5432/itam_db"),
    "example database password": dict(DATABASE_URL="postgresql+psycopg2://u:itam_password@rds.example.com:5432/itam"),
    "CORS *": dict(CORS_ORIGINS="*"),
    "development CORS default": dict(CORS_ORIGINS="http://localhost:3000,http://localhost:3001,http://127.0.0.1:3000,http://127.0.0.1:3001"),
    "CHANGE_ME placeholder": dict(DATABASE_URL="postgresql+psycopg2://u:CHANGE_ME@rds.example.com:5432/itam"),
    "short origin-verification secret": dict(ORIGIN_VERIFY_SECRET="short-secret"),
    "previous origin secret without a current one": dict(ORIGIN_VERIFY_SECRET_PREVIOUS=ORIGIN_GOOD),
}
for name in ("staging", "production"):
    try:
        Settings(**{**GOOD, "ENVIRONMENT": name}).check_production_safety()
        check(f"{name}: a complete configuration is accepted", True)
    except RuntimeError as error:
        check(f"{name}: a complete configuration is accepted", False, error)
same = True
for label, change in UNSAFE.items():
    results = {}
    for name in ("staging", "production"):
        try:
            Settings(**{**GOOD, "ENVIRONMENT": name, **change}).check_production_safety()
            results[name] = None
        except RuntimeError as error:
            results[name] = str(error).split(": ", 1)[1]
    ok = results["staging"] is not None and results["staging"] == results["production"]
    same = same and ok
    check(f"staging and production both refuse: {label}, with the same reasons", ok, results)
msg = refused(ENVIRONMENT="staging", SECRET_KEY="short")
check("the staging error names the environment", msg and msg.startswith("Unsafe staging configuration"), msg)
check("the production error still names production", (refused(SECRET_KEY="short") or "").startswith("Unsafe production configuration"))
for name in ("development", "test"):
    try:
        Settings(**{**GOOD, "ENVIRONMENT": name, "SECRET_KEY": "short", "DATABASE_URL": "sqlite:///x.db", "CORS_ORIGINS": "*"}).check_production_safety()
        check(f"{name}: local settings are allowed", True)
    except RuntimeError as error:
        check(f"{name}: local settings are allowed", False, error)
for text in (" Staging ", "PRODUCTION", "Production"):
    check(f"{text!r} is read as {text.strip().lower()} (case and spaces ignored) and checked",
          refused(ENVIRONMENT=text, SECRET_KEY="short") is not None and Settings(**{**GOOD, "ENVIRONMENT": text}).is_deployed)
for text in ("prod", "stagging", "qa", "live", "", "   ", "production-eu", "dev"):
    msg = refused(ENVIRONMENT=text)
    check(f"unknown ENVIRONMENT {text!r} is refused even with a perfect configuration", msg and "Unknown ENVIRONMENT" in msg, msg)
    check(f"  and it is not treated as a local mode ({text!r})", not Settings(**{**GOOD, "ENVIRONMENT": text}).is_local)
check("the error for an unknown value never repeats secrets", ORIGIN_GOOD not in (refused(ENVIRONMENT="prod", ORIGIN_VERIFY_SECRET=ORIGIN_GOOD) or "")
      and DB_PASSWORD_MARKER not in (refused(ENVIRONMENT="prod") or ""))
flags = {n: (Settings(**{**GOOD, "ENVIRONMENT": n}).is_local, Settings(**{**GOOD, "ENVIRONMENT": n}).is_deployed,
             Settings(**{**GOOD, "ENVIRONMENT": n}).is_production) for n in ("development", "test", "staging", "production")}
check("is_local / is_deployed / is_production are right for the four modes",
      flags == {"development": (True, False, False), "test": (True, False, False),
                "staging": (False, True, False), "production": (False, True, True)}, flags)

# Behaviour per mode in a real process (imports the app; nothing connects to a database).
probe = ("from app.main import app; from app.core.http_guard import SecurityHeadersMiddleware as H; "
         "h = dict(H(None).headers); "
         "print('docs=%s openapi=%s hsts=%s nosniff=%s' % (app.docs_url, app.openapi_url, "
         "b'strict-transport-security' in h, b'x-content-type-options' in h))")
expected = {
    "development": "docs=/docs openapi=/openapi.json hsts=False nosniff=True",
    "test": "docs=/docs openapi=/openapi.json hsts=False nosniff=True",
    "staging": "docs=None openapi=None hsts=True nosniff=True",
    "production": "docs=None openapi=None hsts=True nosniff=True",
    "prod": "docs=None openapi=None hsts=True nosniff=True",   # unknown value: hardened, and start-up refuses it anyway
}
for name, want in expected.items():
    result = subprocess.run([sys.executable, "-c", probe], cwd=BACKEND, capture_output=True, text=True,
                            env={**os.environ, **PROD_ENV, "ENVIRONMENT": name})
    check(f"ENVIRONMENT={name}: API docs / HSTS / nosniff are {want.replace('openapi=', '').split(' nosniff')[0]}",
          result.stdout.strip() == want, result.stdout + result.stderr[-300:])


def start_refused(environment, drop=()):
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update({"ENVIRONMENT": environment, "DATABASE_URL": f"postgresql+psycopg2://itam:{DB_PASSWORD_MARKER}@127.0.0.1:1/itam"})
    log_path = os.path.join(WORKDIR, f"start-{environment or 'empty'}.log")
    with open(log_path, "wb") as handle:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(free_port())],
                                   cwd=BACKEND, env=env, stdout=handle, stderr=subprocess.STDOUT)
        try:
            code = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            code = "still running"
    return code, open(log_path).read()


for name in ("staging", "production"):
    code, text = start_refused(name, drop=("JWT_SECRET", "CORS_ORIGINS"))
    check(f"start-up with ENVIRONMENT={name} and no JWT secret / CORS fails and says why",
          code not in (0, "still running") and f"Unsafe {name} configuration" in text and "JWT_SECRET" in text, (code, text[-250:]))
    check(f"  and the {name} log does not contain the database password", DB_PASSWORD_MARKER not in text)
for name in ("prod", "stagging", ""):
    code, text = start_refused(name)   # JWT secret and CORS are present and valid: only the value is wrong
    check(f"start-up with invalid ENVIRONMENT={name!r} fails (non-zero) and says the value is unknown",
          code not in (0, "still running") and "Unknown ENVIRONMENT" in text, (code, text[-250:]))
    check(f"  and no API is served ({name!r}) and the log has no database password", "Application startup complete" not in text and DB_PASSWORD_MARKER not in text)

print("Origin verification is mandatory; the database pin; Docker Compose and Render")
import re  # noqa: E402

STRICT = {k: v for k, v in GOOD.items() if k != "ALLOW_MISSING_ORIGIN_VERIFY"}
ORIGIN_A = "A" + "q7Z" * 15
JWT_VALUE = GOOD["SECRET_KEY"]
PW = "Zq9wSECRETdbPW"
DB_PROD = f"postgresql+psycopg2://itam:{PW}@itam-prod-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com:5432/itam_prod"
DB_STAGING = f"postgresql+psycopg2://itam:{PW}@itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com:5432/itam_db"


def verdict(**changes):
    try:
        Settings(**{**STRICT, **changes}).check_production_safety()
        return None
    except RuntimeError as error:
        return str(error)


for name in ("staging", "production"):
    msg = verdict(ENVIRONMENT=name)
    check(f"{name}: no ORIGIN_VERIFY_SECRET and no opt-out is refused", msg and "ORIGIN_VERIFY_SECRET is required" in msg, msg)
    check(f"{name}: a valid ORIGIN_VERIFY_SECRET is accepted", verdict(ENVIRONMENT=name, ORIGIN_VERIFY_SECRET=ORIGIN_A) is None)
    check(f"{name}: the explicit opt-out accepts a missing secret", verdict(ENVIRONMENT=name, ALLOW_MISSING_ORIGIN_VERIFY=True) is None)
    check(f"{name}: the opt-out does not excuse a bad secret that IS set",
          "ORIGIN_VERIFY_SECRET" in (verdict(ENVIRONMENT=name, ALLOW_MISSING_ORIGIN_VERIFY=True, ORIGIN_VERIFY_SECRET="short") or ""))
    check(f"{name}: ORIGIN_VERIFY_SECRET equal to JWT_SECRET is refused",
          "must be different from JWT_SECRET" in (verdict(ENVIRONMENT=name, ORIGIN_VERIFY_SECRET=JWT_VALUE) or ""))
    check(f"{name}: a previous origin secret equal to JWT_SECRET is refused",
          "ORIGIN_VERIFY_SECRET_PREVIOUS must be different from JWT_SECRET" in (verdict(ENVIRONMENT=name, ORIGIN_VERIFY_SECRET=ORIGIN_A, ORIGIN_VERIFY_SECRET_PREVIOUS=JWT_VALUE) or ""))
    check(f"{name}: current and previous origin secrets that differ from JWT_SECRET are accepted",
          verdict(ENVIRONMENT=name, ORIGIN_VERIFY_SECRET=ORIGIN_A, ORIGIN_VERIFY_SECRET_PREVIOUS="B" + "w4K" * 15) is None)
for name in ("development", "test"):
    check(f"{name}: no origin secret needed (local mode)", verdict(ENVIRONMENT=name, SECRET_KEY="short", DATABASE_URL="sqlite:///x.db") is None)
check("ALLOW_MISSING_ORIGIN_VERIFY defaults to false", Settings(**STRICT).ALLOW_MISSING_ORIGIN_VERIFY is False)
for raw, expected in (("true", True), ("1", True), ("yes", True), ("false", False), ("", False), ("no", False)):
    out = subprocess.run([sys.executable, "-c", "from app.core.config import settings; print(settings.ALLOW_MISSING_ORIGIN_VERIFY)"], cwd=BACKEND,
                         capture_output=True, text=True, env={**os.environ, "ALLOW_MISSING_ORIGIN_VERIFY": raw}).stdout.strip()
    check(f"ALLOW_MISSING_ORIGIN_VERIFY={raw!r} from the environment reads as {expected}", out == str(expected), out)

# Database pin.
PIN = dict(ORIGIN_VERIFY_SECRET=ORIGIN_A)
for name in ("staging", "production"):
    ok = verdict(ENVIRONMENT=name, DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST="itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com",
                 EXPECTED_DATABASE_NAME="itam_db", **PIN)
    check(f"{name}: a matching database host and name are accepted", ok is None, ok)
    check(f"{name}: host and name compare case-insensitively and ignore surrounding spaces",
          verdict(ENVIRONMENT=name, DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST="  ITAM-Staging-DB.cne6y26k8ahr.ap-south-1.rds.amazonaws.com ",
                  EXPECTED_DATABASE_NAME=" ITAM_DB", **PIN) is None)
    msg = verdict(ENVIRONMENT=name, DATABASE_URL=DB_PROD, EXPECTED_DATABASE_HOST="itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com", **PIN)
    check(f"{name}: the production RDS host under a staging pin is refused", msg and "EXPECTED_DATABASE_HOST" in msg and "another environment" in msg, msg)
    msg = verdict(ENVIRONMENT=name, DATABASE_URL=DB_PROD, EXPECTED_DATABASE_NAME="itam_db", **PIN)
    check(f"{name}: a different database name is refused", msg and "EXPECTED_DATABASE_NAME" in msg, msg)
    msg = verdict(ENVIRONMENT=name, DATABASE_URL=DB_PROD, EXPECTED_DATABASE_HOST="itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com",
                  EXPECTED_DATABASE_NAME="itam_db", **PIN)
    check(f"{name}: host and name both wrong -> both are reported", msg and "EXPECTED_DATABASE_HOST" in msg and "EXPECTED_DATABASE_NAME" in msg, msg)
    check(f"{name}: only the host pinned and matching -> accepted (the name pin is optional)",
          verdict(ENVIRONMENT=name, DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST="itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com", **PIN) is None)
    check(f"{name}: no pins set -> accepted (a warning is logged at start-up instead)", verdict(ENVIRONMENT=name, DATABASE_URL=DB_STAGING, **PIN) is None)
    check(f"{name}: a pin never makes an otherwise unsafe configuration pass",
          "JWT_SECRET" in (verdict(ENVIRONMENT=name, DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST="itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com", SECRET_KEY="short", **PIN) or ""))
# The error messages must not carry the credentials, the user, the full URL, or the parser's own text.
for label, url in (("wrong host", DB_PROD), ("unparsable URL", f"postgresql+psycopg2://itam:{PW}@@@:::/x"), ("password with a slash", f"postgresql+psycopg2://itam:pa/{PW}@h.example:5432/d")):
    msg = verdict(ENVIRONMENT="staging", DATABASE_URL=url, EXPECTED_DATABASE_HOST="itam-staging-db.example", EXPECTED_DATABASE_NAME="itam_db", **PIN) or ""
    check(f"the pin error for a {label} contains no password or URL", PW not in msg and "postgresql+psycopg2" not in msg and ":itam" not in msg and msg != "", msg)
check("the pin check does not leak the password when the pin matches either",
      PW not in (verdict(ENVIRONMENT="staging", DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST="x", **PIN) or ""))
check("SQLite under a pin is still refused (and without echoing the file)",
      "PostgreSQL" in (verdict(ENVIRONMENT="staging", DATABASE_URL="sqlite:///secret.db", EXPECTED_DATABASE_HOST="x", **PIN) or ""))
check("development / test ignore the pins (they are for deployed environments)",
      verdict(ENVIRONMENT="development", DATABASE_URL="sqlite:///x.db", SECRET_KEY="short", EXPECTED_DATABASE_HOST="other") is None)

# The EXPECTED_* settings are echoed only when they look like a host / database name (they are typed by a person and
# could contain anything, including a pasted URL); nothing sensitive-looking may reach a message.
MARK = "Zq9wSECRETdbPW"
HOST_OK = "itam-staging-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com"
for label, host in (("a user:password@host value", f"itam:{MARK}@h.example"), ("a pasted URL", f"postgresql://itam:{MARK}@h.example:5432/itam_db"),
                    ("spaces", f"host with spaces {MARK}"), ("a slash", f"host/{MARK}"), ("an embedded newline", f"{MARK}\nsecond"),
                    ("a 300 character value", "h" * 300 + MARK), ("unicode", f"h\u00f6st-{MARK}"), ("quotes", f"'{MARK}'"), ("a query string", f"h.example?password={MARK}")):
    for name in ("staging", "production"):
        msg = verdict(ENVIRONMENT=name, DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST=host, **PIN) or ""
        check(f"{name}: EXPECTED_DATABASE_HOST with {label} is refused and not echoed",
              "EXPECTED_DATABASE_HOST is not a plain host name" in msg and MARK not in msg and "postgresql" not in msg and "itam:" not in msg, msg)
for label, dbname in (("a user:password@host value", f"x:{MARK}@h"), ("a URL", f"postgresql://itam:{MARK}@h/d"), ("spaces", f"my db {MARK}"),
                      ("a semicolon", f"db;{MARK}"), ("quotes", f"\"{MARK}\""), ("a 300 character value", "d" * 300 + MARK), ("a slash", f"a/{MARK}")):
    msg = verdict(ENVIRONMENT="staging", DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_NAME=dbname, **PIN) or ""
    check(f"EXPECTED_DATABASE_NAME with {label} is refused and not echoed",
          "EXPECTED_DATABASE_NAME is not a plain database name" in msg and MARK not in msg and "postgresql" not in msg, msg)
msg = verdict(ENVIRONMENT="staging", DATABASE_URL=DB_STAGING, EXPECTED_DATABASE_HOST=f"itam:{MARK}@h", EXPECTED_DATABASE_NAME=f"x:{MARK}@d", **PIN) or ""
check("both pins unsafe -> both are refused, neither echoed", "EXPECTED_DATABASE_HOST is not a plain" in msg and "EXPECTED_DATABASE_NAME is not a plain" in msg and MARK not in msg, msg)
msg = verdict(ENVIRONMENT="staging", DATABASE_URL=DB_PROD, EXPECTED_DATABASE_HOST=f"itam:{MARK}@h", EXPECTED_DATABASE_NAME="itam_db", **PIN) or ""
check("an unsafe host pin does not stop the (safe) name pin from being checked, and nothing is echoed",
      "EXPECTED_DATABASE_NAME" in msg and "itam_prod" in msg and MARK not in msg and PW not in msg, msg)
msg = verdict(ENVIRONMENT="staging", DATABASE_URL=f"postgresql+psycopg2://itam:{MARK}@@@:::/x", EXPECTED_DATABASE_HOST=HOST_OK, **PIN) or ""
check("a safe pin with an unreadable DATABASE_URL: the message has no URL or password", "could not be read" in msg and MARK not in msg and "postgresql+psycopg2" not in msg, msg)
# Normal values: host and database names are shown (they are not credentials) so an operator can see the mix-up.
msg = verdict(ENVIRONMENT="staging", DATABASE_URL=DB_PROD, EXPECTED_DATABASE_HOST=HOST_OK, EXPECTED_DATABASE_NAME="itam_db", **PIN) or ""
check("a normal mismatch names both hosts and both databases",
      "'itam-prod-db.cne6y26k8ahr.ap-south-1.rds.amazonaws.com'" in msg and f"'{HOST_OK}'" in msg and "'itam_prod'" in msg and "'itam_db'" in msg and PW not in msg, msg)
for ok_host in (HOST_OK, "localhost", "10.0.12.34", "db_1.internal-corp", "A.B-c.d"):
    check(f"a normal host pin {ok_host!r} is accepted when it matches",
          verdict(ENVIRONMENT="staging", DATABASE_URL=f"postgresql+psycopg2://itam:{PW}@{ok_host}:5432/itam_db", EXPECTED_DATABASE_HOST=ok_host, **PIN) is None)
for ok_name in ("itam_db", "itam-db", "itam.db", "itam_db$1", "ITAM_DB"):
    check(f"a normal database pin {ok_name!r} is accepted when it matches",
          verdict(ENVIRONMENT="staging", DATABASE_URL=f"postgresql+psycopg2://itam:{PW}@h.example:5432/{ok_name.replace('$', '%24')}", EXPECTED_DATABASE_NAME=ok_name, **PIN) is None)

# Real start-up: the warnings for unset pins, and the opt-out warning (the process stops later at the unreachable database).
def start_log(environment, **extra):
    env = {k: v for k, v in os.environ.items() if k not in ("EXPECTED_DATABASE_HOST", "EXPECTED_DATABASE_NAME", "ORIGIN_VERIFY_SECRET", "ALLOW_MISSING_ORIGIN_VERIFY")}
    env.update({"ENVIRONMENT": environment, "JWT_SECRET": JWT, "CORS_ORIGINS": "https://itam.example.com", "LOG_LEVEL": "INFO",
                "DATABASE_URL": f"postgresql+psycopg2://itam:{DB_PASSWORD_MARKER}@127.0.0.1:1/itam_db", **extra})
    path = os.path.join(WORKDIR, f"warn-{environment}-{len(extra)}.log")
    with open(path, "wb") as handle:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(free_port())],
                                   cwd=BACKEND, env=env, stdout=handle, stderr=subprocess.STDOUT)
        try:
            code = process.wait(timeout=40)
        except subprocess.TimeoutExpired:
            process.kill()
            code = "still running"
    return code, open(path).read()


for name in ("staging", "production"):
    code, text = start_log(name, ORIGIN_VERIFY_SECRET=ORIGIN_A)
    check(f"{name}: start-up passes the safety check, warns that EXPECTED_DATABASE_HOST and _NAME are unset",
          "Unsafe" not in text and "EXPECTED_DATABASE_HOST is not set" in text and "EXPECTED_DATABASE_NAME is not set" in text, text[-300:])
    check(f"  {name}: and the warnings carry no secret or password", DB_PASSWORD_MARKER not in text and ORIGIN_A not in text and JWT not in text)
    code, text = start_log(name, ORIGIN_VERIFY_SECRET=ORIGIN_A, EXPECTED_DATABASE_HOST="127.0.0.1", EXPECTED_DATABASE_NAME="itam_db")
    check(f"{name}: with both pins set and matching there is no pin warning", "is not set" not in text and "Unsafe" not in text, text[-300:])
    code, text = start_log(name, ORIGIN_VERIFY_SECRET=ORIGIN_A, EXPECTED_DATABASE_HOST="itam-prod-db.example", EXPECTED_DATABASE_NAME="itam_db")
    check(f"{name}: a host pin that does not match stops start-up (non-zero, no API) and prints no password",
          code not in (0, "still running") and "EXPECTED_DATABASE_HOST" in text and DB_PASSWORD_MARKER not in text and "Application startup complete" not in text, (code, text[-300:]))
    code, text = start_log(name)
    check(f"{name}: no origin secret and no opt-out stops start-up with the reason",
          code not in (0, "still running") and "ORIGIN_VERIFY_SECRET is required" in text and "Application startup complete" not in text, (code, text[-300:]))
    code, text = start_log(name, ALLOW_MISSING_ORIGIN_VERIFY="true")
    check(f"{name}: the explicit opt-out starts past the safety check and logs the warning",
          "Unsafe" not in text and "ALLOW_MISSING_ORIGIN_VERIFY=true" in text and "accepts requests that did not come through CloudFront" in text, text[-300:])
    code, text = start_log(name, ORIGIN_VERIFY_SECRET=JWT)
    check(f"{name}: ORIGIN_VERIFY_SECRET equal to JWT_SECRET stops start-up and the message does not print it",
          code not in (0, "still running") and "must be different from JWT_SECRET" in text and text.count(JWT) == 0, (code, text[-300:]))
code, text = start_log("staging", ORIGIN_VERIFY_SECRET=ORIGIN_A, EXPECTED_DATABASE_HOST=f"itam:{MARK}@h.example", EXPECTED_DATABASE_NAME="itam_db")
check("staging: an unsafe-looking EXPECTED_DATABASE_HOST stops start-up and is not printed anywhere in the log",
      code not in (0, "still running") and "EXPECTED_DATABASE_HOST is not a plain host name" in text and MARK not in text and DB_PASSWORD_MARKER not in text, (code, text[-300:]))
code, text = start_log("development")
check("development: no origin-secret or pin warnings (local mode)", "EXPECTED_DATABASE" not in text and "ORIGIN_VERIFY_SECRET is not set" not in text and "Unsafe" not in text, text[-300:])

# Docker Compose and Render keep working: they run ENVIRONMENT=production without CloudFront, so they carry the opt-out.
compose_text = open(os.path.join(BACKEND, "..", "docker-compose.yml")).read()
render_text = open(os.path.join(BACKEND, "..", "render.yaml")).read()
check("docker-compose.yml sets ENVIRONMENT=production and ALLOW_MISSING_ORIGIN_VERIFY=true for the backend",
      re.search(r"^\s+ENVIRONMENT: production\s*$", compose_text, re.M) and re.search(r'^\s+ALLOW_MISSING_ORIGIN_VERIFY: "true"\s*$', compose_text, re.M))
check("render.yaml sets ENVIRONMENT=production and ALLOW_MISSING_ORIGIN_VERIFY=true",
      re.search(r"key: ENVIRONMENT\s*\n\s+value: production", render_text) and re.search(r'key: ALLOW_MISSING_ORIGIN_VERIFY\s*\n\s+value: "true"', render_text))
compose_like = dict(ENVIRONMENT="production", SECRET_KEY="c" * 48, CORS_ORIGINS="http://localhost:3000",
                    DATABASE_URL="postgresql+psycopg2://itam_user:ComposePw1@db:5432/itam_db", TRUSTED_PROXY_COUNT=1, ALLOW_MISSING_ORIGIN_VERIFY=True)
try:
    Settings(**compose_like).check_production_safety()
    check("the Docker Compose / Render settings (production, no origin secret, opt-out) pass the safety check", True)
except RuntimeError as error:
    check("the Docker Compose / Render settings (production, no origin secret, opt-out) pass the safety check", False, error)
check("the same settings WITHOUT the opt-out would be refused (so the opt-out is what keeps them starting)",
      "ORIGIN_VERIFY_SECRET is required" in (verdict(**{**compose_like, "ALLOW_MISSING_ORIGIN_VERIFY": False, "DATABASE_URL": compose_like["DATABASE_URL"]}) or ""))
check("neither file contains a real origin secret", "ORIGIN_VERIFY_SECRET" not in compose_text and not re.search(r"key: ORIGIN_VERIFY_SECRET\b", render_text))

print("Configuration files and committed secrets")
import re  # noqa: E402

REPO = os.path.join(BACKEND, "..")
SECRET_NAMES = ("DATABASE_URL", "JWT_SECRET", "ORIGIN_VERIFY_SECRET", "ORIGIN_VERIFY_SECRET_PREVIOUS", "SEED_SUPER_ADMIN_PASSWORD")


def read_template(name):
    found = {}
    for line in open(os.path.join(REPO, "deploy", "ec2", name)):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            found[key] = value
    return found


values = read_template("itam.env.example")            # non-secret configuration (/etc/itam/itam.env)
secret_values = read_template("itam-secrets.env.example")   # the shape of /etc/itam/itam-secrets.env (generated from SSM)
secrets_template_text = open(os.path.join(REPO, "deploy", "ec2", "itam-secrets.env.example")).read()
fetch_script_text = open(os.path.join(REPO, "deploy", "ec2", "fetch-secrets.sh")).read()
check("the non-secret template names the required configuration",
      all(k in values for k in ("ENVIRONMENT", "EXPECTED_DATABASE_HOST", "EXPECTED_DATABASE_NAME", "CORS_ORIGINS", "TRUSTED_PROXY_COUNT", "ALLOW_MISSING_ORIGIN_VERIFY")), sorted(values))
check("the non-secret template (itam.env) contains NO secret variable: the secrets belong in itam-secrets.env only",
      [k for k in SECRET_NAMES if k in values] == [], [k for k in SECRET_NAMES if k in values])
allowed = re.search(r'^ALLOWED="([^"]+)"', fetch_script_text, re.M)
check("fetch-secrets.sh reads exactly the five secret variables", allowed and tuple(allowed.group(1).split()) == SECRET_NAMES, allowed and allowed.group(1))
check("the secrets template lists the required ones and shows the rotation-only one commented out",
      all(k in secret_values for k in ("DATABASE_URL", "JWT_SECRET", "ORIGIN_VERIFY_SECRET", "SEED_SUPER_ADMIN_PASSWORD"))
      and "ORIGIN_VERIFY_SECRET_PREVIOUS" not in secret_values and "# ORIGIN_VERIFY_SECRET_PREVIOUS=" in secrets_template_text
      and set(secret_values) <= set(SECRET_NAMES), sorted(secret_values))
combined = {**values, **secret_values}
msg = None
try:
    Settings(ENVIRONMENT=combined["ENVIRONMENT"], SECRET_KEY=combined["JWT_SECRET"], DATABASE_URL=combined["DATABASE_URL"],
             CORS_ORIGINS=combined["CORS_ORIGINS"]).check_production_safety()
except RuntimeError as error:
    msg = str(error)
check("the templates cannot be started as they are: their CHANGE_ME placeholders are refused", msg is not None and "CHANGE_ME" in msg, msg)
msg_origin = None
try:
    Settings(**{**GOOD, "ORIGIN_VERIFY_SECRET": secret_values["ORIGIN_VERIFY_SECRET"]}).check_production_safety()
except RuntimeError as error:
    msg_origin = str(error)
check("the template's origin secret placeholder is refused on its own", msg_origin is not None and "ORIGIN_VERIFY_SECRET" in msg_origin, msg_origin)
check("the templates ship TRUSTED_PROXY_COUNT=2 and no previous origin secret", values.get("TRUSTED_PROXY_COUNT") == "2" and "ORIGIN_VERIFY_SECRET_PREVIOUS" not in combined, combined)
check("the templates keep the opt-out OFF and ship both database pins for itam_db in ap-south-1",
      values.get("ALLOW_MISSING_ORIGIN_VERIFY") == "false" and values.get("EXPECTED_DATABASE_HOST", "").endswith(".ap-south-1.rds.amazonaws.com")
      and values.get("EXPECTED_DATABASE_NAME") == "itam_db" and "itam_db" in secret_values.get("DATABASE_URL", "") and "ap-south-1" in secret_values.get("DATABASE_URL", ""), combined)
check("the template cannot pass the pin by accident: its placeholder pin does not equal a real RDS host",
      "RDS_ENDPOINT" in values.get("EXPECTED_DATABASE_HOST", ""), values.get("EXPECTED_DATABASE_HOST"))
check("the template defaults keep public sign-up closed",
      all(values.get(k) == "false" for k in ("ALLOW_PUBLIC_IT_ADMIN_SIGNUP", "ALLOW_PUBLIC_AGENT_SIGNUP", "ALLOW_PUBLIC_SUPER_ADMIN_SIGNUP")), values)
# Documentation must tell one story: itam.env = non-secret, itam-secrets.env = SSM, both root:ec2-user mode 640.
docs = {name: open(os.path.join(REPO, name)).read() for name in ("deploy/ec2/README.md", "deploy/cloudfront/README.md", "AWS_DEPLOYMENT_READINESS_REPORT.md", "deploy/ec2/itam.env.example")}
check("no document gives mode 600 for the environment files (deploy.sh runs as ec2-user: root:ec2-user, mode 640)",
      not [n for n, t in docs.items() if re.search(r"mode 600|root, mode 600|owner root, mode", t)], [n for n, t in docs.items() if "mode 600" in t])
check("the EC2 and CloudFront READMEs both state root:ec2-user / mode 640", all("640" in docs[n] and "ec2-user" in docs[n] for n in ("deploy/ec2/README.md", "deploy/cloudfront/README.md")))
cloudfront_4a = docs["deploy/cloudfront/README.md"].split("## 4A.")[1].split("## 5.")[0]
check("CloudFront README 4A sends the origin secret through SSM -> itam-secrets.env, not into itam.env",
      "itam-secrets.env" in cloudfront_4a and "fetch-secrets.sh" in cloudfront_4a and "/ORIGIN_VERIFY_SECRET" in cloudfront_4a
      and not re.search(r"write it into `/etc/itam/itam\.env`", cloudfront_4a) and "Do **not** put it in `/etc/itam/itam.env`" in cloudfront_4a, cloudfront_4a[:200])
check("CloudFront README 4A rotation uses the SSM parameters and fetch-secrets.sh", "ORIGIN_VERIFY_SECRET_PREVIOUS" in cloudfront_4a and cloudfront_4a.count("fetch-secrets.sh") >= 3)
check("the EC2 README marks the one-file setup as a non-default alternative", "One-file alternative (NOT the default for staging" in docs["deploy/ec2/README.md"])
tracked = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True)
if tracked.returncode == 0 and tracked.stdout.strip():
    files = [f for f in tracked.stdout.splitlines() if not f.endswith((".png", ".jpg", ".ico", ".svg", ".woff2", ".lock"))
             and "package-lock" not in f and "node_modules" not in f]
    check("no .env file is committed", not [f for f in files if os.path.basename(f) in (".env", ".env.local", ".env.production")],
          [f for f in files if os.path.basename(f).startswith(".env") and f.endswith(("env", "local", "production"))])
    patterns = {"AWS access key": re.compile(r"AKIA[0-9A-Z]{16}"), "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
                "AWS secret key": re.compile(r"aws_secret_access_key\s*[=:]\s*['\"]?[A-Za-z0-9/+=]{40}")}
    hits = []
    for name in files:
        try:
            body = open(os.path.join(REPO, name), errors="ignore").read()
        except OSError:
            continue
        hits += [f"{name}: {label}" for label, pattern in patterns.items() if pattern.search(body)]
    check("no AWS keys or private keys are committed", hits == [], hits)
    # Environment variables that hold real values must come from the environment, not from code.
    code_hits = []
    for name in files:
        if name.startswith("backend/app/") and name.endswith(".py"):
            body = open(os.path.join(REPO, name), errors="ignore").read()
            if re.search(r"(password|secret)\s*=\s*['\"][^'\"]{8,}['\"]", body, re.I) and "config.py" not in name:
                code_hits.append(name)
    check("no password or secret is assigned from a string literal in application code", code_hits == [], code_hits)
else:
    print("  (skipped: not a git checkout)")

print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
sys.exit(0 if all(RESULTS) else 1)
