# ITAM API on EC2: set up, deploy, verify, roll back

Templates and scripts only. Nothing in this repository creates AWS resources or runs against a server by itself.
Read `AWS_DEPLOYMENT_READINESS_REPORT.md` first (decisions, limitations, checklist). The CloudFront / S3 / TLS-origin side is in `deploy/cloudfront/README.md`.

Files in this folder: `deploy.sh`, `rollback.sh`, `fetch-secrets.sh` (run on the instance), `itam-backend.service`, `itam.env.example` (non-secret configuration), `itam-secrets.env.example` (the shape of the generated secrets file),
`nginx-itam.conf.example`, `cloudwatch-agent-journald.json.example`.

## 0. Staging and production: same code, separate environments
`ENVIRONMENT` is one of `development`, `test`, `staging`, `production`. `staging` and `production` run exactly the same checks and
hardening (unsafe JWT secret / database URL / CORS / SQLite refused, no API docs, HSTS, origin-verification warning); `deploy.sh`
runs the same validation for both before it touches anything. Any other value (`prod`, `stage`, empty) makes the API refuse to start.
They are separated by configuration only, so give each its own: EC2 instance (the paths and the `itam-backend` unit name are fixed, so two
environments on ONE instance would collide), `/etc/itam/itam.env`, RDS database, SSM parameter path (`/itam/staging/backend/` vs `/itam/production/backend/`), `JWT_SECRET` (tokens of one
never work on the other), `ORIGIN_VERIFY_SECRET` and CloudFront distribution, Super Admin credentials, `CORS_ORIGINS`, CloudWatch log group.
The code adds three guards against mixing them up (all checked by `deploy.sh` before it touches anything, and again at every start):
- **`ORIGIN_VERIFY_SECRET` is required** in staging and production (and must differ from `JWT_SECRET`). Docker Compose and Render, which have no CloudFront, opt out with `ALLOW_MISSING_ORIGIN_VERIFY=true`; do not use that on AWS.
- **`EXPECTED_DATABASE_HOST` and `EXPECTED_DATABASE_NAME`** in `itam.env` pin the database: if `DATABASE_URL` (which comes from SSM) points at another host or database, the API refuses to start. They are optional in code (a start-up warning when unset) but **both MUST be set before a staging or production deployment**; otherwise nothing stops one environment from being pointed at the other's database. Only host and database NAMES appear in the error, never the user, password or URL.
- **`fetch-secrets.sh` checks the SSM path against `ENVIRONMENT`** in `itam.env`: `/itam/production/backend/` cannot be loaded on a host configured as staging.
What no code can detect: a whole production `itam.env` copied onto a staging host (the pin travels with it), or the same secret value used in both. Keep the two environments' files and parameters separate.

## 1. Server prerequisites (a person does this once per environment)

### 1.1 Python 3.11 or newer (required: SQLAlchemy 2.1 does not install on older Python)
Use **Amazon Linux 2023** (AL2 ships Python 3.7 and cannot be used). The system `python3` can stay as it is; install a second interpreter next to it and point the deploy at it.
```
python3 --version                              # informational; may be older than 3.11
dnf list available 'python3.1*' 2>/dev/null    # see which 3.11+ packages your AL2023 release offers
sudo dnf install -y python3.11                 # or python3.12 / python3.13 if that is what the list shows
python3.11 -c 'import sys; print(sys.version); assert sys.version_info >= (3, 11)'
python3.11 -m venv /tmp/venv-check && /tmp/venv-check/bin/pip --version && rm -rf /tmp/venv-check
```
All three must succeed. Use the same name as `PYTHON=` in every deploy (`PYTHON=python3.11`). `deploy.sh` also refuses to run with an older interpreter. Do not replace the system `python3` (`dnf`/`cloud-init` depend on it). Tested with Python 3.13; 3.11 is the minimum, not tested here.
`curl` is needed too (health checks). It is present on AL2023 as `curl-minimal`.

### 1.2 Reaching PyPI from a private instance (no NAT Gateway assumed)
`deploy.sh` runs `pip install -r requirements.txt` ON the instance, so every deploy needs a route to a Python package index. A private subnet with no internet route cannot do this. Pick ONE (decision for the infrastructure owner; this repository does not choose it):

| Option | Notes |
|---|---|
| Instance in a public subnet with a public/Elastic IP | Simplest. Keep the security group closed (8000 only from CloudFront, SSH/SSM from you). |
| NAT Gateway or NAT instance | Standard for private subnets; has a running cost. |
| Private package index (AWS CodeArtifact PyPI repository + a VPC endpoint) | No internet needed. Set `PIP_INDEX_URL` for the deploy user. The index must contain every pinned package. |
| Build the virtualenv elsewhere and ship it | NOT implemented by these scripts. Packages with compiled parts must be built for the same OS/architecture/Python as the instance. |

Whichever you choose, prove it before the first deploy, on the instance, as the deploy user:
```
python3.11 -m venv /tmp/pipcheck && /tmp/pipcheck/bin/pip download --no-deps --dest /tmp/pipcheck/dl fastapi && echo "package index reachable"; rm -rf /tmp/pipcheck
```
For CodeArtifact, `aws codeartifact login --tool pip ...` writes the index URL into pip's configuration for that user (an additional IAM permission and, in a VPC without internet, the CodeArtifact + S3 endpoints are required: AWS side, not covered here). `deploy.sh` honours the standard pip settings (`PIP_INDEX_URL`, `pip.conf`).
The same private instance also needs: RDS (port 5432, within the VPC), and, for Parameter Store and CloudWatch Logs, the public AWS endpoints or VPC interface endpoints for `ssm` and `logs`.

### 1.3 Directories, and the tooling on the instance
The repository is NOT on the instance. Copy these files from your laptop (repository root) once, and again whenever they change in Git:
```
# laptop
scp deploy/ec2/deploy.sh deploy/ec2/rollback.sh deploy/ec2/fetch-secrets.sh deploy/ec2/itam-backend.service \
    ec2-user@<host>:/tmp/

# instance
mkdir -p /home/ec2-user/itam/bin /home/ec2-user/itam-releases
install -m 755 /tmp/deploy.sh /tmp/rollback.sh /tmp/fetch-secrets.sh /home/ec2-user/itam/bin/
sudo install -m 644 /tmp/itam-backend.service /etc/systemd/system/itam-backend.service
sudo systemctl daemon-reload
sudo systemctl enable itam-backend          # do not start yet: there is no release and no configuration
```
(With SSM Session Manager instead of SSH, upload through S3 or paste the files; the content is what matters.) Review the unit first: user `ec2-user`, paths under `/home/ec2-user/itam`, one worker, listens on 127.0.0.1:8000.

### 1.4 Configuration file permissions (read this before creating the files)
`deploy.sh` runs as `ec2-user` and reads the configuration to validate it and to run Alembic. systemd reads the same file as root. So the files are **owner root, group ec2-user, mode 640**: root alone can change them, `ec2-user` can read them, nobody else can. (Mode 600 root-only breaks `deploy.sh`; it now stops early with a message that says so.)
```
sudo install -d -m 750 -o root -g ec2-user /etc/itam
sudo install -m 640 -o root -g ec2-user /dev/null /etc/itam/itam.env      # then fill it from itam.env.example (non-secret values only)
# /etc/itam/itam-secrets.env is NOT created by hand: fetch-secrets.sh (section 1.5) generates it with the same owner and mode
```
Edit with `sudo nano /etc/itam/itam.env`. If a file is not readable, fix it with `sudo chown root:ec2-user <file> && sudo chmod 640 <file>`.
Do not put real values in Git, tickets or chat. Do not leave a `.env` file inside a release.

### 1.5 Where each value lives (SSM Parameter Store approach)
The application reads ONLY environment variables; there is no AWS SDK in it. AWS Systems Manager Parameter Store is the store, and `fetch-secrets.sh` copies the SecureString parameters of ONE path into a file that systemd and `deploy.sh` load. Two files:

| File | Content | Source |
|---|---|---|
| `/etc/itam/itam.env` | Non-secret settings: `ENVIRONMENT=staging` (or `production`), `EXPECTED_DATABASE_HOST`, `EXPECTED_DATABASE_NAME`, `CORS_ORIGINS`, `TRUSTED_PROXY_COUNT=2`, `ALLOW_PUBLIC_*`, `SEED_SUPER_ADMIN_EMAIL`, `LOG_LEVEL`, rate limits, pool sizes | typed by a person from `itam.env.example`, which contains NO secrets (never put a secret in this file) |
| `/etc/itam/itam-secrets.env` | `DATABASE_URL`, `JWT_SECRET`, `ORIGIN_VERIFY_SECRET`, `ORIGIN_VERIFY_SECRET_PREVIOUS` (rotation only), `SEED_SUPER_ADMIN_PASSWORD` | generated by `fetch-secrets.sh` from Parameter Store; never edited by hand (`itam-secrets.env.example` shows its shape) |

**Naming rule: the last segment of the parameter name is the environment variable name.** For staging (type **SecureString** for all of them):

| SSM parameter | Becomes | Required |
|---|---|---|
| `/itam/staging/backend/DATABASE_URL` | `DATABASE_URL` (`postgresql+psycopg2://USER:URL-ENCODED-PASSWORD@<rds-endpoint>:5432/itam_db?sslmode=require`) | yes |
| `/itam/staging/backend/JWT_SECRET` | `JWT_SECRET` (`python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`) | yes |
| `/itam/staging/backend/ORIGIN_VERIFY_SECRET` | `ORIGIN_VERIFY_SECRET` (a different `token_urlsafe(48)`, not equal to `JWT_SECRET`, the same value as the CloudFront origin custom header) | **yes** (the API refuses to start without it; see `deploy/cloudfront/README.md` 4A for the rollout order) |
| `/itam/staging/backend/ORIGIN_VERIFY_SECRET_PREVIOUS` | rotation only | no |
| `/itam/staging/backend/SEED_SUPER_ADMIN_PASSWORD` | 12+ characters | only for the first start |

Only these five names are read; anything else under the path is ignored (listed by name, never by value). A parameter of type `String` (not SecureString), an empty value, a missing `DATABASE_URL` or `JWT_SECRET`, or any AWS error makes the script exit non-zero and leave the existing file untouched. The script refuses any path that is not `/itam/<environment>/<service>/`, and `<environment>` must equal `ENVIRONMENT` in `/etc/itam/itam.env` (a missing or unreadable file, a missing `ENVIRONMENT` line or an invalid value is a refusal, never a guess), so it can never read another application's parameters (for example the unrelated `/staging/sso/...` ones) or another environment's. SSM returns at most 10 parameters per call; the script follows every page itself and any failure on any page stops everything. Never reuse a value between staging and production.
Values are plain strings without a quote `'`, a backslash or a newline (the script refuses them); a password with `@ : / ? # %` must be URL-encoded inside `DATABASE_URL`; `token_urlsafe` values are always fine. The RDS "managed master password" secret has a different shape and cannot be used directly: assemble `DATABASE_URL` yourself.

The instance role needs `ssm:GetParametersByPath` on that path only (plus `kms:Decrypt` only if the parameters use a customer-managed key instead of the default `aws/ssm` key). Policy sketch (replace the account id; check it with the IAM policy simulator, this repository cannot):
```
{"Effect":"Allow","Action":"ssm:GetParametersByPath",
 "Resource":["arn:aws:ssm:ap-south-1:<ACCOUNT_ID>:parameter/itam/staging/backend",
             "arn:aws:ssm:ap-south-1:<ACCOUNT_ID>:parameter/itam/staging/backend/*"]}
```
Then, on the instance (the region is required, there is no guessing):
```
sudo /home/ec2-user/itam/bin/fetch-secrets.sh /itam/staging/backend/ ap-south-1
```
It writes `/etc/itam/itam-secrets.env` (root:ec2-user, 640) atomically and never prints values. Run it as a step that must succeed before the deploy: `sudo fetch-secrets.sh ... && PYTHON=python3.11 deploy.sh <tarball>`. If it is skipped or fails, `deploy.sh` still refuses to switch releases: with no `JWT_SECRET` / `DATABASE_URL` the configuration check stops it (exit 3) before anything changes. Changing a parameter = update it in Parameter Store, run the command again, `sudo systemctl restart itam-backend`. (For `ORIGIN_VERIFY_SECRET` follow the rotation steps in `deploy/cloudfront/README.md` section 4A, using `ORIGIN_VERIFY_SECRET_PREVIOUS`.) Nothing refreshes the file automatically; that is deliberate for a first staging.
**Rotating `ORIGIN_VERIFY_SECRET`** (zero downtime; the SSM changes and the CloudFront change are made by the infrastructure owner, see `deploy/cloudfront/README.md` section 4A for the why): (1) in SSM set `ORIGIN_VERIFY_SECRET_PREVIOUS` = the old value and `ORIGIN_VERIFY_SECRET` = the new one (SecureString), run `sudo fetch-secrets.sh ...` and `sudo systemctl restart itam-backend`: the API now accepts both; (2) change the CloudFront origin custom header to the new value and wait for "Deployed"; (3) delete the `ORIGIN_VERIFY_SECRET_PREVIOUS` parameter in SSM, run `fetch-secrets.sh` again (the file is regenerated without it) and restart.
**One-file alternative (NOT the default for staging, not recommended):** you may paste the five variables into `/etc/itam/itam.env` yourself and never run `fetch-secrets.sh`; the secrets file is optional, and if both files exist the secrets file wins. You then give up the SSM workflow, the path/`ENVIRONMENT` check and the rotation steps above, and a secret sits in the same file as the plain configuration. The default staging deployment is the two-file workflow described here.

### 1.6 Security groups
RDS accepts 5432 only from the instance; the instance accepts the public port only from CloudFront (managed prefix list) and SSH/SSM from you.

## 2. Deploy a release
```
# laptop, repository root
COPYFILE_DISABLE=1 tar --exclude='__pycache__' --exclude='.venv' --exclude='*.pyc' --exclude='.env*' \
    -czf itam-<id>.tgz backend
scp itam-<id>.tgz ec2-user@<host>:/tmp/

# instance (as ec2-user)
PYTHON=python3.11 /home/ec2-user/itam/bin/deploy.sh /tmp/itam-<id>.tgz
```
`deploy.sh` checks the files and the Python version, unpacks to `itam-releases/<timestamp>`, installs the pinned requirements, validates the configuration for the environment named in `ENVIRONMENT` (no database connection), runs `alembic upgrade head`, points `current` at the new release, restarts the service and waits for `/api/health/ready`. If the new release is not healthy it points `current` back at the previous release by itself and exits 5.
Exit codes: 2 input/environment problem (missing file, unreadable file, Python too old), 3 configuration refused (unsafe values or an unknown `ENVIRONMENT`), 4 migration failed (the running release is untouched in 2, 3 and 4), 5 not healthy.
The migration runs while the old release is still serving, then the service restarts. Take an RDS snapshot first when the release contains a new migration.

## 3. Logs to CloudWatch (the `itam-backend` journal)
The service writes to the systemd journal (`SyslogIdentifier=itam-backend`). AWS announced that the CloudWatch agent can read the systemd journal directly and says to run the latest agent ([announcement](https://aws.amazon.com/about-aws/whats-new/2026/08/amazon-cloudwatch-agent-journald/)); it does NOT state a minimum version, and this repository does not claim one. The `journald` / `collect_list` / `units` key names in the example come from a third-party walkthrough, not from the AWS documentation, so treat the example as a starting point and PROVE it on the instance (the check below). This repository does not install or configure the agent.
```
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -m ec2 -a status | head      # shows the installed version
sudo dnf install -y amazon-cloudwatch-agent                                                    # if absent; update it to the latest available build
sudo install -m 644 cloudwatch-agent-journald.json.example /opt/aws/amazon-cloudwatch-agent/etc/itam-journald.json
sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c file:/opt/aws/amazon-cloudwatch-agent/etc/itam-journald.json
```
(`cloudwatch-agent-journald.json.example` must be copied to the instance first, like the scripts in 1.3.) The example sends unit `itam-backend` to the log group `/itm/staging/backend`, one stream per instance (`{instance_id}`); change the group name for production. Notes:
- `fetch-config` REPLACES the agent's current configuration. If the host already ships other logs or metrics, merge this block into that file instead.
- No `retention_in_days` is set, so the agent does not need `logs:PutRetentionPolicy`; set the retention on the log group itself.
- The instance role needs `logs:CreateLogStream` and `logs:PutLogEvents` on that log group (`logs:CreateLogGroup` is not needed because the group exists).
- The default journal priority is `info`, which includes everything the API writes at `LOG_LEVEL=INFO`. With `LOG_LEVEL=DEBUG`, add `"priority": "debug"` to the entry.
- Proof it works (not assumed): `fetch-config` must print no error; the agent log `/opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log` must show no configuration or journald error; `journalctl -u itam-backend -n 20` must show lines; and a new stream named after the instance id must appear in `/itm/staging/backend` within a minute or two. If the agent rejects the `journald` section, update the agent first; if it still does, the file-based alternative is not implemented here.
- Check: `journalctl -u itam-backend -n 20`, then look for the stream in CloudWatch. The application does not log secrets or request bodies (the origin-verification log never prints the value).

## 4. Verify
- `curl -s http://127.0.0.1:8000/api/health/live` (process) and `/api/health/ready` (database; 503 when it is down)
- `journalctl -u itam-backend -f`, `systemctl status itam-backend`
- sign in as the seeded Super Admin

## 5. Roll back
`/home/ec2-user/itam/bin/rollback.sh` (previous release) or `rollback.sh <release-id>`. This moves the code only. Alembic migrations are NOT
undone: a rollback across a migration needs `alembic downgrade <revision>` run by a person after reading that migration, or a
database snapshot restore. Take an RDS snapshot before every deploy that contains a new migration.

## 6. AWS verification checklist (the INFRASTRUCTURE OWNER runs these; nothing in this repository touches AWS)
Everything in this section is an AWS operation or a check of AWS-side state. It is the infrastructure owner's responsibility: the code, the scripts and the tests in this repository do not create, change or read any AWS resource, and no one else is expected to. None of these commands prints a secret value. Replace `<...>`.

**1. Instance (on the EC2 host)**
```
uname -m                       # x86_64 or aarch64 (aarch64: psycopg2-binary 2.9.13 has no wheel there; pip would need gcc + libpq-devel)
grep -E '^(NAME|VERSION)=' /etc/os-release
python3.11 --version           # 3.11.x
systemctl --version | head -1
systemd-analyze verify /etc/systemd/system/itam-backend.service     # no output = no warnings
```
**2. Package index reachable** (section 1.2): the `pip download` command there must print `package index reachable`.

**3. Identity and SSM parameters** (names and types only, values are not requested):
```
aws sts get-caller-identity --region ap-south-1
aws ssm get-parameters-by-path --path /itam/staging/backend/ --with-decryption --region ap-south-1 \
  --query 'Parameters[].[Name,Type]' --output table
```
Expected under `/itam/staging/backend/`, all `SecureString`: `DATABASE_URL`, `JWT_SECRET`, `ORIGIN_VERIFY_SECRET` (+ `SEED_SUPER_ADMIN_PASSWORD` for the first start). `AccessDenied` = the instance role lacks `ssm:GetParametersByPath` on that path (check the policy with the IAM policy simulator; the exact resource ARN form for this action is for you to confirm), or `kms:Decrypt` when a customer-managed key is used. `JWT_SECRET` and `ORIGIN_VERIFY_SECRET` must be two different values. More than 10 parameters under the path are fine (the script paginates).

**4. Files on the instance**
```
ls -l /etc/itam/                                   # itam.env and itam-secrets.env: -rw-r----- root ec2-user
grep -E '^(ENVIRONMENT|EXPECTED_DATABASE_HOST|EXPECTED_DATABASE_NAME)=' /etc/itam/itam.env   # all three present; ENVIRONMENT=staging
```
`EXPECTED_DATABASE_HOST` must be the staging RDS endpoint host and `EXPECTED_DATABASE_NAME` the staging database (`itam_db`), and `DATABASE_URL` must point at the same.

**5. RDS reachable from the instance**
```
timeout 5 bash -c '</dev/tcp/<rds-endpoint>/5432' && echo "port 5432 open"
```
(`sslmode=require` and the real connection are proven by the health check in step 7.)

**6. Load the secrets, then deploy (one command, so a failed fetch stops the deploy)**
```
sudo /home/ec2-user/itam/bin/fetch-secrets.sh /itam/staging/backend/ ap-south-1 \
  && PYTHON=python3.11 /home/ec2-user/itam/bin/deploy.sh /tmp/itam-<id>.tgz
```
Exit codes: `fetch-secrets.sh` 2 = refused before anything was read (path, `ENVIRONMENT` mismatch, region, missing tool), 1 = AWS or parameter problem; `deploy.sh` 3 = configuration refused (unsafe value, missing origin secret, a database pin that does not match, unknown `ENVIRONMENT`).

**7. After the deploy**
```
curl -s http://127.0.0.1:8000/api/health/live
curl -s http://127.0.0.1:8000/api/health/ready      # 503 if the database cannot be reached
sudo systemctl status itam-backend --no-pager
journalctl -u itam-backend -n 30 --no-pager         # the "EXPECTED_DATABASE_* is not set" warnings must NOT appear
```
**8. CloudFront origin check:** through CloudFront `200`; the origin name directly without the header `403`; health endpoints `200` (`deploy/cloudfront/README.md`, section 4A).

**9. CloudWatch agent** (section 3): `amazon-cloudwatch-agent-ctl -m ec2 -a status`; after `fetch-config` no error in `/opt/aws/amazon-cloudwatch-agent/logs/amazon-cloudwatch-agent.log`; a new stream appears in `/itm/staging/backend`:
```
aws logs describe-log-streams --log-group-name /itm/staging/backend --region ap-south-1 --order-by LastEventTime --descending --limit 3
```
