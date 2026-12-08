"""
Tests for deploy/ec2/fetch-secrets.sh (SSM Parameter Store -> /etc/itam/itam-secrets.env) with a stand-in `aws`.

    python3 scripts/fetch_secrets_test.py        (needs only bash and python3; touches no AWS account and no network)

The stand-in answers like `aws ssm get-parameters-by-path --no-paginate`: at most 10 parameters per call and a
NextToken, so pagination, failures on a later page, loops and duplicates can be exercised. It writes only the
ARGUMENTS it receives to a log (never a value), which is how the tests also prove that no secret reaches a command line.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "..", "deploy", "ec2", "fetch-secrets.sh")
WORK = tempfile.mkdtemp(prefix="itam-fetch-")
BIN = os.path.join(WORK, "bin")
os.makedirs(BIN)
CALLS = os.path.join(WORK, "calls.log")
ENV_FILE = os.path.join(WORK, "itam.env")
OUT = os.path.join(WORK, "itam-secrets.env")
RESULTS = []

DB_URL = "postgresql+psycopg2://itam:Zq9w%40x$y@db.ap-south-1.rds.amazonaws.com:5432/itam_db?sslmode=require"
JWT = "jwt secret with spaces and $ # chars"
ORIGIN = "o" * 48
SEED_PW = "SeedPassword-12345"
MARKERS = ("Zq9w", "jwt secret with", ORIGIN, SEED_PW)

STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write(" ".join(args) + "\n")
mode = os.environ.get("FAKE_MODE", "ok")
if "--no-paginate" not in args or "--with-decryption" not in args or "--path" not in args:
    sys.stderr.write("stub: missing --no-paginate / --with-decryption / --path\n"); sys.exit(2)
params = json.load(open(os.environ["FAKE_PARAMS"]))
call_no = len(open(os.environ["FAKE_CALLS"]).read().splitlines())
if mode == "fail_page2" and call_no == 2:
    sys.stderr.write("An error occurred (ThrottlingException) when calling the GetParametersByPath operation\n"); sys.exit(254)
if mode == "denied":
    sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
if mode == "loop":
    print(json.dumps({"Parameters": params[:1], "NextToken": "same"})); sys.exit(0)
if mode == "endless":
    print(json.dumps({"Parameters": [], "NextToken": "t%d" % call_no})); sys.exit(0)
if mode == "garbage":
    print("not json"); sys.exit(0)
offset = int(args[args.index("--next-token") + 1]) if "--next-token" in args else 0
page = params[offset:offset + 10]
out = {"Parameters": page}
if offset + 10 < len(params):
    out["NextToken"] = str(offset + 10)
print(json.dumps(out))
'''
with open(os.path.join(BIN, "aws"), "w") as handle:
    handle.write(STUB)
os.chmod(os.path.join(BIN, "aws"), 0o755)


def check(label, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + ("" if ok else f"  -> {detail}"))


def param(name, value="x", kind="SecureString", path="/itam/staging/backend/"):
    return {"Name": path + name, "Type": kind, "Value": value}


def real_params(extra=0, path="/itam/staging/backend/", jwt_page_first=True):
    """The five real parameters spread over the pages, with `extra` unrelated ones in front of them."""
    filler = [param(f"UNRELATED_{i:02d}", f"filler-{i}", "String", path) for i in range(extra)]
    real = [param("JWT_SECRET", JWT, path=path), param("ORIGIN_VERIFY_SECRET", ORIGIN, path=path),
            param("SEED_SUPER_ADMIN_PASSWORD", SEED_PW, path=path)]
    tail = [param("DATABASE_URL", DB_URL, path=path)]
    return (real if jwt_page_first else []) + filler + (tail if True else [])


def write_env(text):
    with open(ENV_FILE, "w") as handle:
        handle.write(text)
    os.chmod(ENV_FILE, 0o640)


def run(path="/itam/staging/backend/", region="ap-south-1", params=None, mode="ok", env_text="ENVIRONMENT=staging\n",
        extra_env=None, drop_region_env=True):
    open(CALLS, "w").close()
    if env_text is not None:
        write_env(env_text)
    elif os.path.exists(ENV_FILE):
        os.chmod(ENV_FILE, 0o640); os.remove(ENV_FILE)
    with open(os.path.join(WORK, "params.json"), "w") as handle:
        json.dump(params if params is not None else real_params(), handle)
    env = {k: v for k, v in os.environ.items() if k not in ("AWS_REGION", "AWS_DEFAULT_REGION")} if drop_region_env else dict(os.environ)
    env.update(PATH=BIN + os.pathsep + env["PATH"], FAKE_CALLS=CALLS, FAKE_PARAMS=os.path.join(WORK, "params.json"),
               FAKE_MODE=mode, ITAM_SECRETS_FILE=OUT, ITAM_ENV_FILE=ENV_FILE)
    if os.geteuid() == 0:
        env["ITAM_ENV_GROUP"] = "root"   # as root the script chowns to root:<group>; a bare container has no ec2-user group
    env.update(extra_env or {})
    args = ["bash", SCRIPT, path] + ([region] if region else [])
    done = subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)
    calls = open(CALLS).read().splitlines()
    return done, calls


def leaked(done):
    text = done.stdout + done.stderr
    return [m for m in MARKERS if m in text]


def out_text():
    return open(OUT).read() if os.path.exists(OUT) else None


def reset_out(content="OLD='kept'\n"):
    with open(OUT, "w") as handle:
        handle.write(content)


print("Happy path and file format")
reset_out()
done, calls = run()
text = out_text()
check("a valid path, region and parameters give exit 0", done.returncode == 0, done.stderr[-300:])
check("the file has the variables, sorted, single-quoted", text is not None and text.splitlines() == sorted(text.splitlines())
      and "DATABASE_URL='" + DB_URL + "'" in text and "JWT_SECRET='" + JWT + "'" in text
      and "ORIGIN_VERIFY_SECRET='" + ORIGIN + "'" in text and "SEED_SUPER_ADMIN_PASSWORD='" + SEED_PW + "'" in text, text)
check("the file is mode 640", stat.S_IMODE(os.stat(OUT).st_mode) == 0o640, oct(os.stat(OUT).st_mode))
shell = subprocess.run(["bash", "-c", f"set -a; . {OUT}; set +a; printf '%s|%s' \"$DATABASE_URL\" \"$JWT_SECRET\""],
                       capture_output=True, text=True).stdout
check("a shell reads $, # and spaces literally", shell == DB_URL + "|" + JWT, shell)
check("no secret value on stdout/stderr", leaked(done) == [], leaked(done))
check("no secret value on any command line the AWS CLI received", not any(m in line for line in calls for m in MARKERS), calls)
check("the CLI is called with the path, the region and --with-decryption only",
      all("--path /itam/staging/backend/" in c and "--region ap-south-1" in c and "--with-decryption" in c for c in calls), calls)
check("AWS_REGION in the environment is enough when no region argument is given",
      run(region=None, extra_env={"AWS_REGION": "ap-south-1"}, drop_region_env=False)[0].returncode == 0)

print("More than 10 parameters: explicit pagination")
for extra, pages in ((0, 1), (6, 1), (7, 2), (23, 3)):
    reset_out()
    done, calls = run(params=real_params(extra=extra))
    got = out_text() or ""
    ok = done.returncode == 0 and len(calls) == pages and "DATABASE_URL=" in got and "JWT_SECRET=" in got and got.count("\n") == 4
    check(f"{4 + extra} parameters -> {pages} call(s), all 4 real values found (DATABASE_URL is on the LAST page)", ok, (done.returncode, len(calls), done.stderr[-200:]))
reset_out()
done, calls = run(params=real_params(extra=23))
check("the second and third call pass the NextToken from the previous page", len(calls) == 3 and "--next-token 10" in calls[1] and "--next-token 20" in calls[2], calls)
check("an unrelated parameter is reported by NAME only", "ignored parameters:" in done.stderr and "UNRELATED_00" in done.stderr
      and "filler-0" not in done.stderr and "filler-0" not in (out_text() or ""), done.stderr[-200:])
reset_out()
done, calls = run(params=real_params(extra=23), mode="fail_page2")
check("a failure on page 2 stops everything (exit 1) and says nothing was changed", done.returncode == 1 and "Nothing was changed" in done.stderr, done.stderr[-200:])
check("  and the existing file is untouched, with no temp file left", out_text() == "OLD='kept'\n" and not [f for f in os.listdir(WORK) if f.startswith("itam-secrets.env.")])
done, calls = run(params=real_params(extra=23), mode="loop")
check("a NextToken that repeats is detected (exit 1, no endless loop)", done.returncode == 1 and "pagination did not finish" in done.stderr and len(calls) <= 3, (done.returncode, len(calls)))
done, calls = run(params=[], mode="endless")
check("more than 100 pages is refused (exit 1)", done.returncode == 1 and "pagination did not finish" in done.stderr and len(calls) == 100, (done.returncode, len(calls)))
dup = real_params(extra=8) + [param("JWT_SECRET", "other-value-123")]
done, _ = run(params=dup)
check("the same parameter returned twice is refused", done.returncode == 1 and "returned twice" in done.stderr, done.stderr[-200:])
missing_last = [p for p in real_params(extra=12) if not p["Name"].endswith("DATABASE_URL")]
done, _ = run(params=missing_last)
check("a required parameter missing after reading every page is refused", done.returncode == 1 and "DATABASE_URL" in done.stderr, done.stderr[-200:])

print("Validation of the parameters themselves")
for label, params, needle in (
    ("a String (not SecureString) parameter", [param("DATABASE_URL", DB_URL, "String"), param("JWT_SECRET", JWT)], "SecureString"),
    ("an empty value", [param("DATABASE_URL", ""), param("JWT_SECRET", JWT)], "empty"),
    ("a value with a single quote", [param("DATABASE_URL", "a'b"), param("JWT_SECRET", JWT)], "quote"),
    ("a value with a backslash", [param("DATABASE_URL", DB_URL), param("JWT_SECRET", "a\\b")], "backslash"),
    ("a value with a newline", [param("DATABASE_URL", DB_URL), param("JWT_SECRET", "a\nb")], "newline"),
    ("no JWT_SECRET", [param("DATABASE_URL", DB_URL)], "JWT_SECRET"),
    ("no parameters at all", [], "missing required"),
):
    reset_out()
    done, _ = run(params=params)
    check(f"{label} is refused (exit 1), the old file stays", done.returncode == 1 and needle in done.stderr and out_text() == "OLD='kept'\n", (done.returncode, done.stderr[-200:]))
    check(f"  and the message repeats no value ({label})", leaked(done) == [] and "a'b" not in done.stderr)
reset_out()
for mode, needle in (("denied", "Nothing was changed"), ("garbage", "unexpected answer")):
    done, _ = run(mode=mode)
    check(f"AWS error mode '{mode}' stops with exit 1 and leaves the file", done.returncode == 1 and needle in done.stderr and out_text() == "OLD='kept'\n", done.stderr[-200:])

print("Path / ENVIRONMENT match")
reset_out()
for env_text, label in (("ENVIRONMENT=staging\n", "plain"), ('ENVIRONMENT="Staging"\n', "quoted and capitalised"), ("ENVIRONMENT = staging \n".replace(" = ", "="), "trailing space"),
                        ("# ENVIRONMENT=production\nENVIRONMENT=staging\n", "a commented-out line is ignored"),
                        ("ENVIRONMENT=production\nENVIRONMENT=staging\n", "the last line wins")):
    done, calls = run(env_text=env_text)
    check(f"/itam/staging/backend/ with ENVIRONMENT {label} -> accepted", done.returncode == 0 and calls, (done.returncode, done.stderr[-200:]))
reset_out()
done, calls = run(path="/itam/production/backend/", params=real_params(path="/itam/production/backend/"))
check("/itam/production/backend/ on a host whose file says staging -> refused (exit 2)", done.returncode == 2 and "not loading another environment" in done.stderr.lower(), (done.returncode, done.stderr[-200:]))
check("  and the AWS CLI was never called", calls == [], calls)
check("  and the existing file is untouched", out_text() == "OLD='kept'\n")
done, calls = run(env_text="ENVIRONMENT=production\n")
check("/itam/staging/backend/ on a host whose file says production -> refused (exit 2), no AWS call", done.returncode == 2 and calls == [], (done.returncode, calls))
done, calls = run(path="/itam/production/backend/", params=real_params(path="/itam/production/backend/"), env_text="ENVIRONMENT=production\n")
check("/itam/production/backend/ with ENVIRONMENT=production -> accepted", done.returncode == 0, done.stderr[-200:])
done, calls = run(env_text=None)
check("a missing environment file is a refusal (exit 2), not a guess; no AWS call", done.returncode == 2 and "cannot read the environment file" in done.stderr and calls == [], (done.returncode, done.stderr[-200:]))
done, calls = run(env_text="CORS_ORIGINS=https://x.example\n")
check("an environment file without ENVIRONMENT is refused (exit 2)", done.returncode == 2 and "no ENVIRONMENT" in done.stderr and calls == [], (done.returncode, done.stderr[-200:]))
done, calls = run(env_text="# ENVIRONMENT=staging\n")
check("only a commented-out ENVIRONMENT counts as missing (exit 2)", done.returncode == 2 and calls == [], (done.returncode, done.stderr[-200:]))
for value in ("prod", "stagging", "qa", "'  '"):
    done, calls = run(env_text=f"ENVIRONMENT={value}\n")
    check(f"an invalid ENVIRONMENT value {value!r} in the file is refused (exit 2), no AWS call", done.returncode == 2 and calls == [], (done.returncode, done.stderr[-200:]))
if os.geteuid() != 0:
    write_env("ENVIRONMENT=staging\n"); os.chmod(ENV_FILE, 0)
    done, calls = run(env_text=None) if False else (subprocess.run(["bash", SCRIPT, "/itam/staging/backend/", "ap-south-1"],
        env={**os.environ, "PATH": BIN + os.pathsep + os.environ["PATH"], "FAKE_CALLS": CALLS, "FAKE_PARAMS": os.path.join(WORK, "params.json"),
             "ITAM_SECRETS_FILE": OUT, "ITAM_ENV_FILE": ENV_FILE}, capture_output=True, text=True), [])
    check("an unreadable environment file is refused (exit 2)", done.returncode == 2 and "cannot read" in done.stderr, (done.returncode, done.stderr[-200:]))
    os.chmod(ENV_FILE, 0o640)

print("Path rules: EXACTLY /itam/<environment>/<service>/ (no AWS call for anything else)")
for path in ("/itam/staging/backend/", "/itam/production/backend/", "/itam/staging/itam-api/", "/itam/staging/Backend_2/"):
    env_name = path.split("/")[2]
    done, calls = run(path=path, params=real_params(path=path), env_text=f"ENVIRONMENT={env_name}\n")
    check(f"valid path {path!r} is accepted", done.returncode == 0 and len(calls) == 1, (done.returncode, done.stderr[-200:]))
BAD = {
    "an extra nested segment": "/itam/staging/backend/extra/",
    "two extra segments": "/itam/staging/backend/a/b/",
    "a missing service segment": "/itam/staging/",
    "only /itam/": "/itam/",
    "no trailing slash": "/itam/staging/backend",
    "an empty environment segment": "/itam//backend/",
    "an empty service segment": "/itam/staging//",
    "a double slash at the end": "/itam/staging/backend//",
    "a double slash at the start": "//itam/staging/backend/",
    "a double slash inside": "/itam//staging/backend/",
    "no leading slash": "itam/staging/backend/",
    "another root": "/other/staging/backend/",
    "another application's parameters": "/staging/sso/",
    "another application's parameter name": "/staging/sso/s2s-secret",
    "the root": "/",
    "a parent-directory segment": "/itam/staging/../backend/",
    "a dot segment": "/itam/staging/./",
    "a dot inside a segment": "/itam/staging/back.end/",
    "a space": "/itam/staging/back end/",
    "a trailing space": "/itam/staging/backend/ ",
    "a trailing newline": "/itam/staging/backend/\n",
    "an embedded newline": "/itam/staging\n/backend/",
    "a tab": "/itam/staging/back\tend/",
    "a wildcard in the environment": "/itam/stag*/backend/",
    "a wildcard in the service": "/itam/staging/*/",
    "a question mark": "/itam/staging/back?/",
    "a semicolon": "/itam/staging/back;end/",
    "a dollar sign": "/itam/staging/$HOME/",
    "a backtick": "/itam/staging/`id`/",
    "an uppercase environment": "/itam/Staging/backend/",
    "an empty path": "",
}
for label, path in BAD.items():
    reset_out()
    done, calls = run(path=path, params=real_params(path="/itam/staging/backend/"))
    if path == "":   # an empty argument is caught by the usage check of the script itself (exit 1, "usage:")
        check(f"{label} ({path!r}) is refused with the usage message and the AWS CLI is never called", done.returncode != 0 and "usage:" in done.stderr and calls == [], (done.returncode, calls, done.stderr[-150:]))
    else:
        check(f"{label} ({path!r}) is refused (exit 2) and the AWS CLI is never called", done.returncode == 2 and "exactly /itam/<environment>/<service>/" in done.stderr and calls == [], (done.returncode, calls, done.stderr[-150:]))
    check("  and the existing file is untouched", out_text() == "OLD='kept'\n")
done, calls = run(path="/itam/staging/backend/extra/", params=real_params(path="/itam/staging/backend/extra/"))
check("even when ENVIRONMENT matches and the parameters exist, the nested path is refused", done.returncode == 2 and calls == [], (done.returncode, calls))
done, calls = run(path="/itam/staging/backend/", env_text="ENVIRONMENT=production\n")
check("the exact path with a MISMATCHING ENVIRONMENT is still refused by the environment check (preserved)", done.returncode == 2 and "another environment" in done.stderr and calls == [], (done.returncode, done.stderr[-200:]))

print("Region and tooling rules")
done, calls = run(region=None)
check("no region anywhere -> refused (exit 2), no AWS call", done.returncode == 2 and "no region" in done.stderr and calls == [], (done.returncode, done.stderr[-200:]))
done, _ = run(extra_env={"PATH": "/usr/bin:/bin"})
check("the AWS CLI missing from PATH -> refused (exit 2)", done.returncode == 2 and "AWS CLI" in done.stderr, (done.returncode, done.stderr[-200:]))

print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
sys.exit(0 if all(RESULTS) else 1)
