# Cloud Hygiene & Cost Optimization Bot

A scheduled Python automation bot (Boto3 + AWS Lambda + EventBridge) that finds
**orphaned or idle resources** in non-production AWS accounts, **notifies their
owners** (SNS email / Slack), and **archives or deletes** eligible resources
after a **7-day grace period** — with dry-run safety on by default.

Built for the Amazon bootcamp Assignment 2. Runs fully locally against mocked
AWS (moto) with zero credentials, and deploys to real AWS with one SAM command.

**Repository:** https://github.com/AashrithaSura/cloud-hygiene-bot
**Submission docs:** [Assignment 2 walkthrough (PDF)](docs/assignment2-submission.pdf) · [Assignment 1 troubleshooting (PDF)](docs/assignment1-troubleshooting.pdf) · see [SUBMISSIONS.md](SUBMISSIONS.md).

---

## What it does

| Capability | How |
|---|---|
| **Discovery** | EBS unattached volumes, idle RDS (CloudWatch CPU + connections), stale S3 buckets (last-modified + optional Access Analyzer evidence) |
| **Cost estimation** | Configurable regional price lists; clearly labeled as *estimates*, not billing |
| **Notifications** | SNS email + optional Slack webhook; every message has resource ID, type, region, owner, reason, cost, action, expiry |
| **Grace period** | 7 days, DynamoDB-tracked lifecycle with day-3/day-6 reminders |
| **Safe cleanup** | Dry-run default, explicit approval required, protected/production never touched, revalidation before delete, S3 archive-before-delete, RDS final snapshot, idempotent, fully audited |
| **Automation** | Two Lambda functions + EventBridge schedules (SAM template included) |
| **Observability** | Structured JSON logs, CloudWatch custom metrics, append-only audit table, JSON scan reports |
| **Dashboard** | Streamlit app reading the same DynamoDB tables the bot writes |

## Architecture

```
                        +---------------------------+
                        |   EventBridge schedules   |
                        |  (scan: rate(1 day),      |
                        |   cleanup: rate(1 day))   |
                        +------+------+-------------+
                               |      |
              trigger           |      |          owner replies / ops API
                               v      v                    |
                 +----------------------+   +-----------------------------+
                 |  Lambda: ScanFunc    |   |  Lambda: CleanupFunc        |
                 |  EBS/RDS/S3 scanners |   |  (also consumes SNS         |
                 |  cost estimator      |   |   approval messages)        |
                 +----------+-----------+   +--------------+--------------+
                            |                             |
        publish findings    |                             | cleanup APPROVED items
                            v                             v
                 +----------------------+   +-----------------------------+
                 |  SNS topic           |   |  Live AWS APIs (revalidate, |
                 |  (email + Slack)     |   |  snapshot, archive, delete) |
                 +----------+-----------+   +--------------+--------------+
                            |                             |
                 notify owners (7-day grace)              | audit + state
                            v                             v
                 +---------------------------------------------+
                 |  DynamoDB: cloud-hygiene-resources (state,  |
                 |  timestamps, costs) + cloud-hygiene-audit   |
                 +----------------------+----------------------+
                                        |
                                        v
                          +---------------------------+
                          |  Streamlit dashboard      |
                          |  KPIs, breakdown, audit   |
                          +---------------------------+
```

**Lifecycle state machine** (enforced in `src/storage/dynamodb_repository.py`):

```
DISCOVERED -> NOTIFIED -> PENDING_APPROVAL -> APPROVED -> CLEANED_UP
     |            \-> REJECTED (owner says keep)      \-> CANCELLED
     \-> CANCELLED (protected / production)            (no longer eligible)
```

## Project structure

```
cloud-hygiene-bot/
├── src/
│   ├── settings.py                  # YAML config + env overrides
│   ├── models.py                    # Resource model, owner/env/protected rules
│   ├── services.py                  # composition root (scan/lifecycle/cleanup)
│   ├── discovery/
│   │   ├── ebs_scanner.py           # unattached volumes
│   │   ├── rds_scanner.py           # idle instances via CloudWatch
│   │   └── s3_scanner.py            # stale buckets w/ evidence
│   ├── cost/estimator.py            # monthly savings estimates
│   ├── notifications/notifier.py    # SNS + Slack, dedupe
│   ├── lifecycle/grace_period.py    # 7-day state machine
│   ├── cleanup/cleanup_manager.py   # safe, idempotent, audited cleanup
│   ├── storage/dynamodb_repository.py  # tracking + audit tables
│   ├── monitoring/logger.py         # JSON logs, CW metrics, audit
│   └── lambda_handlers/
│       ├── scan_handler.py          # EventBridge -> scan
│       └── cleanup_handler.py       # EventBridge -> cleanup; SNS -> approve
├── dashboard/app.py                 # Streamlit dashboard
├── tests/                           # pytest + moto (60 tests, no AWS needed)
├── config/config.yaml               # thresholds, pricing, protection rules
├── infrastructure/template.yaml     # SAM: Lambda x2, EventBridge, DynamoDB, SNS
├── scripts/demo.py                  # full pipeline demo on mocked AWS
├── docs/                            # sample output, dashboard screenshot,
│                                    # Assignment 1 write-up, AWS deploy walkthrough
├── run_bot.py                       # local CLI (scan/lifecycle/cleanup/approve)
├── requirements.txt
├── .env.example
└── README.md
```

## Quick start (no AWS account needed)

```bash
pip install -r requirements.txt

# 1. Run the test suite (60 tests, all mocked with moto)
python -m pytest tests/

# 2. Watch the full pipeline run end-to-end on simulated AWS:
#    create resources -> scan -> notify -> reminders -> grace expiry
#    -> approve -> dry-run cleanup -> execute cleanup -> audit trail
python scripts/demo.py

# 3. Sample output is saved in docs/sample-output.txt
```

### Local CLI against a real (non-prod) account

```bash
cp .env.example .env       # fill in SNS topic, table names, etc.
export $(grep -v '^#' .env | xargs)

python run_bot.py scan            # discover + notify + write reports/
python run_bot.py lifecycle       # reminders + grace expiry
python run_bot.py cleanup         # DRY RUN by default
python run_bot.py approve vol-0abc123 us-east-1
python run_bot.py cleanup         # now actually cleans approved items
```

### Dashboard

```bash
pip install streamlit
streamlit run dashboard/app.py
```

Reads the DynamoDB tables directly — same repository class the bot uses.

![Streamlit dashboard reading moto-mocked DynamoDB](docs/screenshots/dashboard.png)

*Dashboard running against a seeded mock (moto) DynamoDB: KPIs, breakdown
charts, tracked resources, and the append-only audit log.*

## Deploying to AWS

```bash
# 1. Package and deploy (creates Lambda x2, tables, SNS, schedules)
sam deploy --template-file infrastructure/template.yaml \
  --guided --stack-name cloud-hygiene-bot \
  --capabilities CAPABILITY_IAM

# 2. Subscribe owner emails to the SNS topic created by the stack
#    (SNS console -> cloud-hygiene-notifications -> Create subscription -> Email)

# 3. (Optional) create the S3 archive bucket and point the stack at it:
#    Parameter ArchiveBucketName=my-org-hygiene-archive-us-east-1

# 4. Approvals: post to the cleanup function (or subscribe an email/SQS
#    bridge) with {"action":"approve","resource_id":"...","region":"..."}

# 5. SAFETY: real deletion requires BOTH:
#    - config cleanup.dry_run: false (in the deployed config.yaml), AND
#    - Lambda env CLEANUP_EXECUTE=true on the cleanup function
#    Until then, cleanup runs in dry-run mode.
```

The scan function's IAM policy is read-only except SNS publish; the cleanup
function's delete permissions are the only destructive grants in the stack.

Step-by-step console walkthrough (IAM user, CLI install, guided deploy, SNS
email subscription, smoke test, teardown):
[docs/aws-deploy-walkthrough.md](docs/aws-deploy-walkthrough.md).

## How each component works

- **EBS scanner** (`src/discovery/ebs_scanner.py`) — pages
  `describe_volumes` filtered to `status=available`, skips volumes newer than
  `min_available_hours` (racing with ASGs), and flags `protected`/production
  by tag rules instead of dropping them silently.
- **RDS scanner** (`src/discovery/rds_scanner.py`) — for each instance, fetches
  14-day averages of `CPUUtilization` and `DatabaseConnections` from CloudWatch;
  idle means *both* below configurable thresholds. **No metric data is never
  treated as idle.** Production-tagged instances and name patterns
  (`prod`, `production`, `live`) are hard-excluded.
- **S3 scanner** (`src/discovery/s3_scanner.py`) — evidence-based: bucket age
  gate, newest object `LastModified` (empty bucket falls back to creation
  date), and S3 Access Analyzer *access* findings when the account has an
  analysis configured. Old ≠ unused: a recently-modified bucket is never
  flagged.
- **Cost estimator** (`src/cost/estimator.py`) — size × configurable
  per-region prices (EBS $/GiB-mo, RDS $/hr × 730 + storage, S3 $/GiB-mo).
  Every report states these are estimates, not billing.
- **Notifier** (`src/notifications/notifier.py`) — builds the full message
  (ID, type, region, owner, reason, cost, action, expiry) and publishes to SNS;
  optional Slack webhook. Same-day duplicate suppression per (resource, message
  class).
- **Grace period** (`src/lifecycle/grace_period.py`) — the only component that
  moves state. First sighting → notify → `NOTIFIED`; day-3/day-6 reminders;
  day-7 → `PENDING_APPROVAL`. Owners can also approve/reject early (directly
  from `NOTIFIED`). Approval/rejection are explicit and audited.
- **Repository** (`src/storage/dynamodb_repository.py`) — conditional DynamoDB
  writes with an explicit transition table, so concurrent Lambda invocations
  can't double-notify or double-clean. Rediscovery refreshes metadata but never
  resets lifecycle state.
- **Cleanup manager** (`src/cleanup/cleanup_manager.py`) — gates: dry-run
  default → approved-only → protected/production/name-rule checks →
  **revalidation against live AWS: state *and* live tags** → action → audit.
  A `do-not-delete` tag added, or an environment flipped to prod, during the
  grace period cancels the cleanup. EBS delete; RDS final snapshot *then*
  delete; S3 copy-to-archive *then* empty *then* delete. Already-gone
  resources are idempotent no-ops (`CANCELLED`, not errors).
- **Lambda handlers** — `scan_handler` runs discovery + lifecycle each schedule;
  `cleanup_handler` runs cleanup and also accepts SNS-wrapped approval messages.
  Both reuse `Services`, the exact same composition root the CLI uses.
- **Observability** (`src/monitoring/logger.py`, `src/services.py`) — JSON logs,
  CloudWatch custom metrics (`ResourcesDiscovered`, `EstimatedMonthlySavingsUSD`,
  `RemindersSent`, `MovedToPendingApproval`, `ResourcesCleanedUp`, `Errors` —
  the last one drives the `cloud-hygiene-scan-errors` alarm in the template),
  append-only audit table, and JSON scan reports. On Lambda the report goes to
  `/tmp/reports/` (the code dir is read-only) and is also emitted to logs, so a
  report-write failure can never fail a scan.

## Safety checklist

- [x] Dry-run enabled by default (double gate: config + env var)
- [x] Explicit approval required before any destructive action
- [x] Protected tags and production environments never deleted
- [x] RDS name-pattern hard block (`prod`/`production`/`live`)
- [x] Revalidation immediately before every deletion
- [x] Live tags re-checked at cleanup time (late `do-not-delete` / prod tag cancels)
- [x] S3 archive-before-delete; RDS final snapshot before delete
- [x] Idempotent operations; per-resource error isolation
- [x] Every action written to the audit table
- [x] No hardcoded credentials — env vars + IAM roles only
- [x] Tests never touch real AWS (moto) and never execute destructive paths
      outside mocks

## Requirements coverage (assignment checklist)

| Requirement | Status | Where |
|---|---|---|
| EBS discovery (ID, size, region, tags, creation date, protected exclusion) | ✅ | `src/discovery/ebs_scanner.py` |
| RDS idle detection via CloudWatch, configurable thresholds, prod protection | ✅ | `src/discovery/rds_scanner.py` |
| S3 stale detection w/ access evidence, no old≠unused assumption | ✅ | `src/discovery/s3_scanner.py` |
| Cost estimation, configurable pricing, estimate-vs-billing distinction | ✅ | `src/cost/estimator.py` |
| SNS + Slack notifications with all 8 required fields, no duplicates | ✅ | `src/notifications/notifier.py` |
| 7-day grace period, full lifecycle, reminders, revalidation, manual approve/reject | ✅ | `src/lifecycle/grace_period.py`, `src/storage/dynamodb_repository.py` |
| Safe cleanup (dry-run, approval, protection, logging, idempotency, S3 archive) | ✅ | `src/cleanup/cleanup_manager.py` |
| Lambda + EventBridge + DynamoDB + SNS + CloudWatch, multi-region config | ✅ | `infrastructure/template.yaml`, `src/services.py` |
| Structured logs, custom metrics, audit log, reports | ✅ | `src/monitoring/logger.py`, `src/services.py` |
| Streamlit dashboard | ✅ | `dashboard/app.py` |
| pytest + moto tests with mocked AWS and sample responses | ✅ | `tests/` (60 passing) |
| Deployment config + instructions | ✅ | `infrastructure/template.yaml`, this README |
| Sample output | ✅ | `docs/sample-output.txt` |

## Testing

```bash
python -m pytest tests/ -v
```

60 tests cover: EBS attach/protect/age rules, RDS idle/busy/no-data/prod/
unsupported-engine/metric-failure, S3 stale/recent/active/protected/excluded/
empty, cost math for all three types, cleanup dry-run/execute/idempotency/
revalidation (reattached volume, live do-not-delete tag added during grace,
bucket retagged to prod)/snapshot/archive/no-archive-refusal, lifecycle
transitions/reminders/grace expiry/approve/reject, notifier dedupe + message
shape, both Lambda handlers end-to-end through `Services` (EventBridge scan,
SNS approval envelope, scheduled dry-run and execute), and the Streamlit
dashboard rendered headlessly against mocked DynamoDB. Sample AWS payloads
(EventBridge, SNS, CloudWatch) live in `tests/fixtures/`.

## Notes and limitations (honest ones)

- EBS "available for N hours" is approximated from `CreateTime` (the EC2 API
  does not expose state-transition timestamps); the threshold is configurable.
- RDS idleness uses CPU + connections only; add `FreeLocalStorage`/IOPS metrics
  per engine if needed.
- S3 staleness uses object `LastModified` + optional Access Analyzer findings;
  buckets with never-accessed-but-old objects are flagged conservatively.
- The dashboard reads live from DynamoDB; it is read-only (approve/reject via
  the CLI or the approval API, not the UI). Its rendering is verified
  headlessly (populated and empty states) by `tests/test_dashboard.py`.
- Nothing in this repo's history has run against a real AWS account: all
  tests and the demo use moto. `docs/aws-deploy-walkthrough.md` is the exact
  script to verify it on your own account (and tear it down again).