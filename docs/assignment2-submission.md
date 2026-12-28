# Assignment 2 · Automation — Cloud Hygiene & Cost Optimization Bot

**Submission walkthrough: what I built, what I verified, and how you can run it**

| | |
|---|---|
| **Author** | Aashritha Sura |
| **Date** | 28 December 2026 |
| **Assignment** | Automation — scheduled Python bot (Boto3 + Lambda + EventBridge) |
| **Deliverable** | Project folder `cloud-hygiene-bot` (this folder) |
| **Live link** | None — not deployed to a live AWS account. Everything is demonstrated locally against mocked AWS (moto). See section 4. |
| **Verified** | 60/60 pytest tests pass · end-to-end demo runs clean · dashboard rendered (evidence in section 3) |

> **At a glance**
> *What it is:* a scheduled bot that finds orphaned/idle resources in non-production AWS accounts (unattached EBS volumes, idle RDS instances, stale S3 buckets), estimates their monthly cost, notifies the owners (SNS email + optional Slack), gives them a 7-day grace period, and archives or deletes only what they approve — dry-run on by default.
> *Why there is no live link:* deploying to AWS needs the account owner's credentials, so I built and shipped a numbered deploy script instead (`docs/aws-deploy-walkthrough.md`, ~20 minutes, includes teardown).
> *See it work right now:* the three commands in section 5 — no AWS account needed.

---

## 1. What the assignment asked → what I built

| Assignment ask | What I built | Where it lives |
|---|---|---|
| Find orphaned / idle resources in non-prod accounts | EBS: unattached volumes (age-gated, never racing autoscaling). RDS: idle = low CPU **and** low connections over 14 days of CloudWatch; no data ≠ idle; prod/protected/name-patterns hard-excluded. S3: stale via newest object `LastModified` + optional Access Analyzer evidence (old ≠ unused). | `src/discovery/ebs_scanner.py`, `rds_scanner.py`, `s3_scanner.py` |
| Scheduled Python: Boto3 + Lambda + EventBridge | Two Lambda handlers (scan, cleanup) and a SAM template creating both functions, two daily EventBridge schedules, DynamoDB tables, SNS topic, CloudWatch alarm. Handlers reuse the same composition root as the CLI. | `src/lambda_handlers/`, `infrastructure/template.yaml`, `src/services.py` |
| Notify owners (Slack / email) | SNS email + optional Slack webhook. Every notification carries resource ID, type, region, owner, reason, estimated cost, suggested action, expiry. Same-day duplicate suppression per resource. | `src/notifications/notifier.py` |
| 7-day grace period before archive/delete | DynamoDB-tracked state machine `DISCOVERED → NOTIFIED → PENDING_APPROVAL → APPROVED / REJECTED → CLEANED_UP / CANCELLED`, day-3 and day-6 reminders, owner can approve or reject early; every transition audited. | `src/lifecycle/grace_period.py`, `src/storage/dynamodb_repository.py` |
| Impact & ROI: $ saved / month vs build time | Configurable regional price lists (EBS $/GiB-mo, RDS $/hr × 730 + storage, S3 $/GiB-mo); per-resource estimate and total monthly savings excluding protected/prod. Bot running cost at this scale ≈ $0 (Lambda/DynamoDB/EventBridge are pay-per-use, inside free tier). | `src/cost/estimator.py`, `config/config.yaml` |
| Reliable & resilient: dry run, idempotent, retries, prod guard, snapshot before delete | Dry-run default with a **double gate** (config `cleanup.dry_run: true` AND Lambda env `CLEANUP_EXECUTE=false`); explicit approval required; conditional DynamoDB writes (optimistic locking — retries can't double-advance or double-delete); protected-tag, production and RDS name-pattern guards; live state **and live tags** re-validated right before deletion; RDS final snapshot before delete; S3 archive-to-bucket before delete; per-resource error isolation. | `src/cleanup/cleanup_manager.py` |
| Observable: metrics, audit log, dashboard | JSON logs, CloudWatch custom metrics (`ResourcesDiscovered`, `EstimatedMonthlySavingsUSD`, `RemindersSent`, `ResourcesCleanedUp`, `Errors` — wired to an alarm in the template), append-only audit table (90-day TTL), JSON scan reports, Streamlit dashboard. | `src/monitoring/logger.py`, `dashboard/app.py` |
| Pluggable: accounts & rules in config | One YAML file: scan regions, environment allow-list, thresholds, lookback days, stale days, exclusions, price lists, reminder days, grace period, cleanup gates, table names; env-var overrides. | `config/config.yaml`, `src/settings.py` |

## 2. How it works — the short version

```
EventBridge (daily) ──► Lambda: cloud-hygiene-scan ──► scanners (EBS / RDS / S3)
                                │                        └─► cost estimator
                                ▼
                         SNS topic (email / Slack)  ◄── notifier (dedupe)
                                │
                                ▼
              DynamoDB: cloud-hygiene-resources (lifecycle state)
                        cloud-hygiene-audit     (append-only)
                                │
EventBridge (daily) ──► Lambda: cloud-hygiene-cleanup
                        • only APPROVED items
                        • re-checks protected / production / live tags
                        • dry-run by default (double gate)
                        • RDS snapshot → delete · S3 archive → delete · EBS delete
                                │
                                ▼
                      Streamlit dashboard (reads the same tables)
```

**Lifecycle:** `DISCOVERED → NOTIFIED → PENDING_APPROVAL → APPROVED → CLEANED_UP`
(with `REJECTED` and `CANCELLED` as exits; illegal transitions are rejected by
an explicit transition table and conditional DynamoDB writes).

**Safety chain at cleanup time:** dry-run check → approved-only → protected /
production / name-rule check → **revalidation against live AWS (state + live
tags)** → snapshot / archive → delete → audit. A `do-not-delete` tag added — or
an environment flipped to prod — during the 7-day grace period cancels the
cleanup. Already-gone resources are idempotent no-ops.

## 3. Evidence — how I verified it

### 3.1 Automated tests — 60 passed, mocked AWS, no credentials

```
> python -m pytest tests/
............................................................             [100%]
60 passed in 51.77s
```

Coverage highlights: EBS attach / protect / age rules · RDS idle, busy,
no-data, prod, unsupported engine, metric failure · S3 stale, recent, active,
protected, excluded, empty · cost math for all three types · cleanup dry-run /
execute / idempotency / revalidation (reattached volume, live `do-not-delete`
tag, bucket retagged to prod) / snapshot / archive / no-archive refusal ·
lifecycle transitions, reminders, grace expiry, approve/reject · notifier
dedupe and message shape · both Lambda handlers end-to-end through `Services`
with real EventBridge and SNS event fixtures · Streamlit dashboard rendered
headlessly (populated and empty states).

### 3.2 End-to-end demo — the real pipeline on mocked AWS

```
> python scripts/demo.py

1. Creating simulated AWS resources (moto mocks)
Created: 2 EBS volumes (1 protected), 1 RDS instance, 1 stale S3 bucket

2. Discovery scan (EBS + RDS + S3)
  EBS  vol-57b3ea678ae9acf71   $  8.00/mo  [dev]
  EBS  vol-1a65abdda2edc1298   $ 50.00/mo  [PROTECTED]
  RDS  analytics-sandbox-db    $ 14.41/mo  [staging]
  S3   old-marketing-site-assets           [dev]

3. Owner notification + 7-day grace period
  vol-57b3ea678ae9acf71   -> NOTIFIED
  vol-1a65abdda2edc1298   -> CANCELLED        # protected: never notified

4. Simulate 4 days passing -> day-3 reminder fires
  lifecycle summary: {'reminders_sent': 1, 'moved_to_pending': 0, 'unchanged': 3}

5. Simulate 8 days passing -> grace expired, PENDING_APPROVAL
  lifecycle summary: {'reminders_sent': 1, 'moved_to_pending': 1, 'unchanged': 2}

6. Owner approves eligible items (manual approval)
  approved: ['vol-57b3ea678ae9acf71', 'analytics-sandbox-db',
             'old-marketing-site-assets']

7. Cleanup run - DRY RUN (default, nothing deleted)
  dry-run summary: {'cleaned': 0, 'dry_run': 3, 'cancelled': 0,
                    'skipped': 0, 'failed': 0}

8. Cleanup run - EXECUTE (CLEANUP_EXECUTE=true, still mocked)
  execute summary: {'cleaned': 3, 'dry_run': 0, 'cancelled': 0,
                    'skipped': 0, 'failed': 0}
  analytics-sandbox-db final state: CLEANED_UP
  final snapshots kept: ['hygiene-final-snapshot-analytics-sandbox-db-20261228104641']

9. Audit trail: DISCOVERED, STATE->NOTIFIED, STATE->APPROVED,
   CLEANUP_DRY_RUN, CLEANUP_DONE, STATE->CLEANED_UP ...
```

Full output: `docs/sample-output.txt`. Exit code 0, no tracebacks.

### 3.3 Dashboard — real screenshot

![Dashboard screenshot](DASHBOARD_IMG)

*The Streamlit dashboard reading the same DynamoDB tables the bot writes
(seeded demo data in moto DynamoDB): KPIs, breakdown charts, tracked
resources, and the append-only audit log. Run it with
`streamlit run dashboard/app.py` once the tables exist.*

## 4. Deployment status — no live link, and the exact next step

**What is verified:** all bot logic, AWS API call paths, IAM policies, Lambda
handlers (invoked with the real EventBridge and SNS event shapes from
`tests/fixtures/`), and the SAM template itself.

**What is NOT verified (mock-only):** anything that requires real AWS
execution — `sam deploy` itself, SNS email delivery, Slack webhook delivery,
and real resource deletion. I did not have AWS credentials, so nothing was
ever run against a real account.

**To put it live (about 20 minutes):** follow
`docs/aws-deploy-walkthrough.md` — numbered console and terminal steps:
create an IAM deploy user → install AWS + SAM CLI → `aws configure` →
`sam build` + `sam deploy --guided` → confirm a real SNS email → trigger one
scan from the Lambda console → verify the email, the DynamoDB row, and the
dashboard → tear the whole stack down again. Cleanup stays disabled during the
walkthrough (the same double gate as above), and teardown steps are included.

## 5. Run it yourself — 3 commands, no AWS account

```
cd C:\Users\suraa\Downloads\cloud-hygiene-bot
pip install -r requirements.txt
python -m pytest tests/           # 60 passed
python scripts/demo.py            # full pipeline demo, ~10 seconds
```

**Folder map**

| Path | What's there |
|---|---|
| `src/discovery/` | EBS, RDS, S3 scanners |
| `src/cost/`, `src/notifications/` | Cost estimator · SNS + Slack notifier |
| `src/lifecycle/`, `src/cleanup/` | Grace-period state machine · safe cleanup manager |
| `src/storage/`, `src/monitoring/` | DynamoDB repository + audit · logging, metrics |
| `src/lambda_handlers/` | Lambda entry points (scan, cleanup + approvals) |
| `dashboard/app.py` | Streamlit dashboard |
| `tests/` | 60 pytest tests (moto) + AWS event fixtures |
| `config/config.yaml` | Every rule, threshold and price in one place |
| `infrastructure/template.yaml` | SAM stack: Lambdas, schedules, tables, SNS, alarm |
| `scripts/demo.py`, `run_bot.py` | End-to-end demo · local CLI (scan/lifecycle/cleanup/approve) |
| `docs/` | This document, sample output, screenshot, deploy walkthrough, Assignment 1 |

## 6. Honest notes and limitations

- **Nothing has run against real AWS** — tests and demo use moto. Treat live
  behavior as unverified until you run the deploy walkthrough.
- EBS "available for N hours" is approximated from `CreateTime` (the EC2 API
  doesn't expose state-transition timestamps); threshold is configurable.
- RDS idleness uses CPU + connections only; extend per engine if needed.
- S3 staleness is evidence-based but conservative: old, never-accessed buckets
  are flagged; Access Analyzer findings are used when available.
- Approvals come via the CLI or the approval API (an SNS-delivered JSON
  payload / cleanup Lambda invocation), not by replying to the email.
- The dashboard is read-only by design.
