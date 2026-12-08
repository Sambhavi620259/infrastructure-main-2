#!/usr/bin/env bash
# Render /etc/itam/itam-secrets.env from AWS Systems Manager Parameter Store (SecureString parameters under ONE path).
# Run ON the instance as root (sudo), by a person or by your provisioning, before a deploy and after changing a parameter.
# The application is unchanged: it still only reads environment variables. Nothing is written to a release or to Git.
#
#   sudo ./fetch-secrets.sh <ssm-path> <region>
#   sudo ./fetch-secrets.sh /itam/staging/backend/ ap-south-1
#
# The last segment of each parameter name IS the environment variable name:
#   /itam/staging/backend/DATABASE_URL  ->  DATABASE_URL='...'
# Only the names in ALLOWED are read; any other parameter under the path is ignored (reported by name, never by value).
# They must be type SecureString (a plain String is refused), and DATABASE_URL and JWT_SECRET must exist.
#
# Guards (each one stops the script before anything is written):
#   * the path must be EXACTLY /itam/<environment>/<service>/ (no extra segments, no empty ones, no dots or wildcards) and
#     <environment> must equal ENVIRONMENT in the environment file
#     (/etc/itam/itam.env): /itam/production/backend/ can never be loaded on a host configured as staging. A missing or
#     unreadable environment file, or a missing ENVIRONMENT line, is a refusal, not a guess.
#   * the path starts with /itam/, so this script can never read another application's parameters (e.g. /staging/sso/...).
#   * the region must be given (argument, or AWS_REGION / AWS_DEFAULT_REGION): there is no guessing.
# Pagination is explicit (SSM returns at most 10 parameters per call): every page is read, and a failure on any page
# stops everything. Needs: AWS CLI (preinstalled on Amazon Linux 2023), python3, and an instance role that allows
# ssm:GetParametersByPath on that path (and kms:Decrypt only if the parameters use a customer-managed key).
# Any failure exits non-zero and leaves the existing file untouched. Values are never printed, never put on a
# command line (the AWS CLI is called with the path only) and never logged.
set -euo pipefail
umask 027

SSM_PATH="${1:?usage: fetch-secrets.sh <ssm-path, e.g. /itam/staging/backend/> <region>}"
REGION="${2:-${AWS_REGION:-${AWS_DEFAULT_REGION:-}}}"
OUT="${ITAM_SECRETS_FILE:-/etc/itam/itam-secrets.env}"
ENV_FILE="${ITAM_ENV_FILE:-/etc/itam/itam.env}"
GROUP="${ITAM_ENV_GROUP:-ec2-user}"
ALLOWED="DATABASE_URL JWT_SECRET ORIGIN_VERIFY_SECRET ORIGIN_VERIFY_SECRET_PREVIOUS SEED_SUPER_ADMIN_PASSWORD"

# EXACTLY /itam/<environment>/<service>/ : two non-empty segments, nothing before, after or between them. No extra
# nesting (/itam/staging/backend/extra/), no empty segment (//), no dots, spaces or wildcards. Checked before anything else.
PATH_RE='^/itam/([a-z0-9_-]+)/([A-Za-z0-9_-]+)/$'
if [[ ! "$SSM_PATH" =~ $PATH_RE ]]; then
  echo "refused: the SSM path must be exactly /itam/<environment>/<service>/ (for example /itam/staging/backend/), got: $SSM_PATH" >&2
  exit 2
fi
PATH_ENV="${BASH_REMATCH[1]}"

[ -r "$ENV_FILE" ] || { echo "refused: cannot read the environment file $ENV_FILE, so the path cannot be checked against ENVIRONMENT" >&2; exit 2; }
# The file is parsed, not sourced. The last ENVIRONMENT= line wins (as in a shell); quotes and spaces are ignored.
CONFIG_ENV="$(sed -n 's/^[[:space:]]*ENVIRONMENT=//p' "$ENV_FILE" | tail -n 1 | tr -d "\"'[:space:]" | tr '[:upper:]' '[:lower:]')"
[ -n "$CONFIG_ENV" ] || { echo "refused: no ENVIRONMENT=... line in $ENV_FILE, so the path cannot be checked" >&2; exit 2; }
case "$CONFIG_ENV" in
  development|test|staging|production) ;;
  *) echo "refused: ENVIRONMENT in $ENV_FILE is '$CONFIG_ENV' (use development, test, staging or production)" >&2; exit 2 ;;
esac
if [ "$PATH_ENV" != "$CONFIG_ENV" ]; then
  echo "refused: the path is for '$PATH_ENV' but $ENV_FILE says ENVIRONMENT=$CONFIG_ENV. Not loading another environment's secrets." >&2
  exit 2
fi

[ -n "$REGION" ] || { echo "refused: no region. Pass it as the second argument or set AWS_REGION (for example ap-south-1)." >&2; exit 2; }
command -v aws >/dev/null 2>&1 || { echo "the AWS CLI is not installed" >&2; exit 2; }
command -v python3 >/dev/null 2>&1 || { echo "python3 is not installed" >&2; exit 2; }

mkdir -p "$(dirname "$OUT")"
TMP="$(mktemp "$OUT.XXXXXX")"
trap 'rm -f "$TMP"' EXIT

# python reads every page by calling the AWS CLI (arguments: the path, the region and a pagination token, no values),
# keeps the answers in memory only, validates, and writes the file content to stdout. Any failure exits non-zero.
ALLOWED="$ALLOWED" SSM_PATH="$SSM_PATH" REGION="$REGION" python3 -c '
import json, os, subprocess, sys
allowed = os.environ["ALLOWED"].split()
path, region = os.environ["SSM_PATH"], os.environ["REGION"]
MAX_PAGES = 100

def page(token):
    cmd = ["aws", "ssm", "get-parameters-by-path", "--path", path, "--with-decryption", "--region", region,
           "--output", "json", "--no-paginate"]
    if token:
        cmd += ["--next-token", token]
    done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=None, text=True)
    if done.returncode != 0:
        sys.exit("could not read the SSM parameters under %s in %s (see the AWS error above). Nothing was changed." % (path, region))
    try:
        data = json.loads(done.stdout)
        items = data["Parameters"]
    except (ValueError, KeyError, TypeError):
        sys.exit("unexpected answer from SSM (no Parameters list). Nothing was changed.")
    return items, data.get("NextToken")

items, token, seen, pages = [], None, set(), 0
while True:
    got, token = page(token)
    items += got
    pages += 1
    if not token:
        break
    if token in seen or pages >= MAX_PAGES:
        sys.exit("SSM pagination did not finish (repeated token or more than %d pages). Nothing was changed." % MAX_PAGES)
    seen.add(token)

found, ignored = {}, []
for item in items:
    name = item.get("Name", "")
    key = name[len(path):] if name.startswith(path) else ""
    if key not in allowed:
        ignored.append(name); continue
    if key in found:
        sys.exit("parameter %s was returned twice" % name)
    if item.get("Type") != "SecureString":
        sys.exit("parameter %s is not a SecureString: recreate it as SecureString" % name)
    value = item.get("Value")
    if not isinstance(value, str) or value == "":
        sys.exit("parameter %s is empty" % name)
    # The file is read by a shell (deploy.sh) AND by systemd. Single quotes make both treat $ # spaces literally;
    # these characters cannot be represented the same way in both, so refuse them instead of guessing.
    if any(c in value for c in ("\x27", "\\", "\n", "\r", "\x00")):
        sys.exit("parameter %s contains a quote, backslash or newline: use a URL-encoded / token_urlsafe value" % name)
    found[key] = value
if ignored:
    sys.stderr.write("ignored parameters: %s\n" % ", ".join(sorted(ignored)))
missing = [k for k in ("DATABASE_URL", "JWT_SECRET") if k not in found]
if missing:
    sys.exit("missing required parameter(s) under %s: %s" % (path, ", ".join(missing)))
sys.stdout.write("".join("%s=\x27%s\x27\n" % (k, found[k]) for k in sorted(found)))
' > "$TMP"

if [ "$(id -u)" -eq 0 ]; then chown "root:$GROUP" "$TMP"; fi
chmod 640 "$TMP"
mv -f "$TMP" "$OUT"; trap - EXIT
echo "wrote $OUT ($(wc -l < "$OUT") variables from $SSM_PATH). Restart the service to apply: sudo systemctl restart itam-backend"
