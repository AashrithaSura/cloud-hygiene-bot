# Assignment 1 · Troubleshooting Write-up

**Duplicate owner notifications after every scheduled rescan**

| | |
|---|---|
| **Author** | Aashritha Sura |
| **Date** | 28 December 2026 |
| **Project** | Cloud Hygiene & Cost Optimization Bot (bootcamp Assignment 2) |
| **Stack** | Python, Boto3, AWS Lambda, EventBridge, DynamoDB, SNS, pytest + moto |
| **Files involved** | `src/storage/dynamodb_repository.py`, `src/lifecycle/grace_period.py` |

> **At a glance**
> *Symptom:* every rescan of the bot re-notified owners for resources that had already been notified, and restarted their 7-day grace period.
> *Root cause:* the tracking-layer upsert treated "not yet terminal" as "new" and replaced the DynamoDB record with a fresh `DISCOVERED` item on every scan.
> *Fix:* split insert vs. metadata-only refresh, added an explicit state-transition table with conditional writes, added regression tests.
> *Prevention:* duplicate-notification metric + alarm, state-transition-rejected metric + alarm, scan-idempotency contract test in CI.

---

## 1. Scenario — the symptom and who was affected

The Cloud Hygiene Bot runs on a daily EventBridge schedule. Each run discovers orphaned/idle resources (unattached EBS volumes, idle RDS instances, stale S3 buckets), notifies the owner once via SNS, and then tracks the resource through a **7-day grace period** (`DISCOVERED → NOTIFIED → PENDING_APPROVAL → APPROVED → CLEANED_UP`) with reminders on day 3 and day 6.

During the integration-test hardening pass, two regression tests failed:

```
FAILED tests/test_lifecycle.py::test_no_duplicate_notification_on_rescan
E       AssertionError: assert 2 == 1

FAILED tests/test_lifecycle.py::test_terminal_state_not_overwritten
E       AssertionError: assert 'DISCOVERED' == 'APPROVED'
```

In production terms: **every rescan — the normal daily schedule, and any Lambda retry — treated an already-tracked resource as if it had just been discovered.**

**Who was affected**

- **Resource owners** subscribed to the SNS topic. The owner of the unattached EBS volume in the demo account (`owner=team-payments`) received the same "Action required" notification again on the second scan. The notification's `expires_at` moved forward each time, so the 7-day clock restarted daily: the owner could never reach the approval deadline, and the day-3 / day-6 reminders would repeat on the same cadence.
- **The operator / on-call engineer.** The audit trail showed a new `DISCOVERED` entry per resource on every scan, and the scan report re-listed resources as newly discovered — both observability surfaces were distorted.

**What was *not* affected (checked before escalating anything)**

- No resource was deleted or skipped protection. The failure moved state **backwards** (`NOTIFIED → DISCOVERED`), never forwards, and records in `APPROVED` / `CLEANED_UP` were already guarded.
- Dry-run, approval gating, and the protected-tag / production checks all held.

So the blast radius was **notification noise + broken grace-period semantics**, not data loss. Severity: medium (lifecycle correctness and owner trust).

---

## 2. Customer-side steps (outside-in)

What the notification recipient / operator observes and reproduces *without reading source code*, and the checks I ran before going inside:

1. **Reproduced the report.** Ran two consecutive scans against the mocked AWS environment (moto, no credentials required) with a single unattached volume in `dev`. First pass: one notification. Second pass: the same notification again, same volume ID.
2. **Scoped it.** Every eligible resource was re-notified on the second pass — not isolated to one resource. Because Lambda + EventBridge rescan daily (and retry on failure), this meant every tracked resource would be re-notified every day.
3. **Compared the two notification payloads.** Identical `resource_id`, `region`, `owner`, `reason`, `estimated_monthly_cost_usd` — but `expires_at` had moved forward. Evidence that the grace window had **restarted** rather than continued.
4. **Checked the safety nets first.** Dry-run still on, no delete calls in the logs, protected tagging still honored, audit table still append-only. Confirmed the problem was confined to notifications and state tracking.
5. **Checked the operator-visible state.** The tracking record in DynamoDB said `DISCOVERED` — even though the owner had already been notified (the notification carried a `notified_at` timestamp from the earlier run). That contradicted the owner-facing symptom, so the problem was in the tracking/state layer → escalated to inside-out investigation.

---

## 3. System-side steps (inside-out)

Working from the data store outward to the code path.

**Step 1 — Inspect the DynamoDB tracking item before and after the second scan.**

| Field | After scan #1 | After scan #2 |
|---|---|---|
| `state` | `NOTIFIED` | `DISCOVERED` |
| `notified_at` | set | `null` |
| `reminders_sent` | `[]` | `[]` |
| `version` | `1` | `2` |

The state went backwards, and the lifecycle fields were wiped. The only code that writes an item in `DISCOVERED` state is `DynamoDbRepository.upsert_discovered()` in `src/storage/dynamodb_repository.py`.

**Step 2 — Trace the call chain.**

`scan_handler.lambda_handler` → `Services.run_scan()` → `GracePeriodManager.register_and_notify(resource)` → `repo.upsert_discovered(resource)` → `if item["state"] != "DISCOVERED": return` → `notifier.notify()`.

**Step 3 — Read `upsert_discovered()`.** It had only a *terminal-state* guard:

```python
# BEFORE (buggy)
if existing and existing.get("state") in ("APPROVED", "CLEANED_UP", "REJECTED"):
    return existing
item = {..., "state": "DISCOVERED", "notified_at": None,
        "reminders_sent": [], "version": 1}
self.table.put_item(Item=item)   # replaces the WHOLE item
```

Any active state (`NOTIFIED`, `PENDING_APPROVAL`) fell past the guard and was overwritten by a brand-new `DISCOVERED` record. `put_item` replaces the whole item, wiping `notified_at`, `reminders_sent`, `grace_period_days` and resetting `version`.

**Step 4 — Confirm the downstream effect was correct-by-design.** `GracePeriodManager.register_and_notify()` saw `state == DISCOVERED` and, exactly as intended, sent the initial notification again and moved the item to `NOTIFIED` again. Every layer behaved correctly given the data it was handed — the corruption was in the write.

**Step 5 — Found a second, related gap during the same audit.** State changes were not validated at all: `update_state()` accepted any state name, and there was no canonical transition table. That is why the reset was completely silent — nothing rejected `NOTIFIED → DISCOVERED`. Adding the transition table then exposed one more defect: the service layer allowed an owner to approve early from `NOTIFIED`, but the table I first wrote did not — an SNS approval reply during the grace period returned HTTP 409. Fixed by making `NOTIFIED → APPROVED` legal and adding a handler-level test.

**Step 6 — Reproduce deterministically as failing unit tests** (the two at the top) before touching code, then verify the fix against them.

---

## 4. Root cause and how I mitigated / fixed it

**Root cause (one sentence):** `upsert_discovered()` conflated two operations — inserting a newly discovered resource and refreshing metadata of an already-tracked one — and treated *not terminal* as *new*, so every rescan replaced the lifecycle record with a fresh `DISCOVERED` document.

The repository had no knowledge of the lifecycle state machine, so it had no way to know that resetting to `DISCOVERED` was illegal.

**Fix — three changes in `src/storage/dynamodb_repository.py`:**

**1 · Split the upsert into three explicit cases** — terminal (untouched), existing non-terminal (metadata-only `update_item`), or genuinely new (`put_item` + audit):

```python
# AFTER (fixed)
if existing and existing.get("state") in ("APPROVED", "CLEANED_UP", "REJECTED"):
    return existing
if existing:
    refresh = {owner, environment, protected, size_gb, extra, reason,
               evidence, estimated_monthly_cost, last_seen_at, version+1}
    self.table.update_item(
        Key={...},
        UpdateExpression="SET " + ...,
        ConditionExpression="attribute_exists(resource_id)")
    return {**existing, **refresh}
# only a brand-new resource reaches here:
item = {..., "state": "DISCOVERED", ...}
self.table.put_item(Item=item)
```

The update expression lists **only metadata fields**. `state`, `notified_at`, and `reminders_sent` never appear in it, so the lifecycle state cannot be reset even by accident.

**2 · Added an explicit transition table and enforced it with conditional writes:**

```python
VALID_TRANSITIONS = {
    "DISCOVERED":       {"NOTIFIED", "CANCELLED"},
    "NOTIFIED":         {"PENDING_APPROVAL", "APPROVED", "REJECTED", "CANCELLED"},
    "PENDING_APPROVAL": {"APPROVED", "REJECTED", "CANCELLED"},
    "APPROVED":         {"CLEANED_UP", "CANCELLED"},
    "REJECTED": set(), "CLEANED_UP": set(), "CANCELLED": set(),
}
```

`update_state()` now refuses anything not in the table (logs `Illegal transition X -> Y for <id>`, returns `False`) and writes with `ConditionExpression="attribute_exists(resource_id) AND #state = :expected"`, so concurrent invocations can't double-advance.

**3 · Related fix from the same audit:** `APPROVED` is now an allowed target from `NOTIFIED`, so an owner replying "approve" during the grace period works instead of returning 409.

**Regression tests added** (`tests/test_lifecycle.py`):

- `test_no_duplicate_notification_on_rescan` — notifier called once across two scans
- `test_terminal_state_not_overwritten` — a state walked to terminal survives rediscovery
- `test_upsert_is_idempotent` — version bumps, state and timestamps preserved
- handler test — SNS approve reply during `NOTIFIED` → `APPROVED`

**Verification:** full suite 60/60 pass; the end-to-end demo shows each resource notified once, the day-3 reminder firing once, the day-7 transition to `PENDING_APPROVAL` once, then dry-run and executed cleanup.

---

## 5. What I learned — and what I'd automate or alarm on next time

**Lessons**

- **One writer per lifecycle field.** The scanner finds, the grace-period manager decides, the repository persists. The bug happened precisely where the persistence layer tried to be clever about lifecycle.
- **"Not terminal" is not "new".** Metadata freshness and lifecycle state are two different write paths. DynamoDB update expressions make the safe path structural: if a field isn't in `SET`, it can't be clobbered.
- **Make illegal states loud, not silent.** The transition table + conditional writes turned a silent overwrite into a rejected no-op plus a log line.
- **Test side effects, not just end states.** Asserting `notify.call_count == 1` across a rescan is what caught the duplicate spam; an end-state check alone would have missed it.
- **Outside-in comparison paid off.** The `expires_at` moving forward in the second email told me "re-discovered" before I read a single line of storage code.

**What I'd automate or alarm on next time**

1. **Duplicate-notification alarm** — count `NotificationSent` per `resource_id`; alarm if more than one *initial* notification fires for a resource inside one grace window.
2. **State-regression alarm** — emit a `StateTransitionRejected` metric whenever `VALID_TRANSITIONS` blocks a move (the reset bug would have tripped this instantly); alarm on `> 0` in 5 minutes. The SAM template already alarms on the bot's `Errors` metric in the same namespace; add this one alongside it.
3. **Scan-idempotency contract test in CI** — "N consecutive scans never change lifecycle state and send at most one initial notification per resource": loop scan → rescan → rescan and assert zero state deltas and `notify.call_count == 1`.
4. **Alarm on approval-API 4xx responses** — the early-approval 409 was only caught because I added a new handler test; a metric + alarm would have surfaced it without depending on test coverage.
