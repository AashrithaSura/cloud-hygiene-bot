# Deploying the Cloud Hygiene Bot to a real AWS account — step by step

This walkthrough takes you from zero to the bot running on real AWS: two Lambda
functions, two EventBridge schedules, two DynamoDB tables, an SNS topic, and a
CloudWatch alarm — all created as one CloudFormation stack.

**Safety during this walkthrough:** the stack sets `CLEANUP_EXECUTE='false'` and
the shipped `config/config.yaml` has `cleanup.dry_run: true`. Until you
deliberately flip *both* (Part J), the bot cannot delete anything — it only
discovers, notifies, and records dry-run cleanup results.

**Time:** ~20 minutes. **Cost while deployed:** roughly $0.08/month for a
1 GiB gp3 test volume; everything else is pay-per-use / free tier. Part K
removes everything.

Use a personal/sandbox AWS account — not a work production account.

---

## Part A — Create a deployment user (AWS console)

1. Sign in to the AWS Management Console and open the **IAM** service.
2. Left navigation: **Users** → **Create user**.
3. **User name:** `hygiene-deployer`. Do **not** tick "Provide user access to
   the AWS Management Console". Click **Next**.
4. **Permissions options:** choose **Attach policies directly**.
   - For a personal sandbox account, the simplest choice is the
     **AdministratorAccess** policy (the stack creates IAM roles, so the
     deployer needs broad rights).
   - Click **Next**, then **Create user**.
5. Open the new user → **Security credentials** tab → **Create access key**.
6. Select **Command Line Interface (CLI)** → tick the confirmation box → **Next**
   → **Create access key**.
7. Copy the **Access key ID** and **Secret access key** now (the secret is
   shown once). You'll paste them in Part C.

## Part B — Install the AWS CLI and the SAM CLI (PowerShell)

Open **PowerShell** and run:

```powershell
winget install --id Amazon.AWSCLI -e
winget install --id Amazon.SAM-CLI -e
```

Close and reopen PowerShell, then verify:

```powershell
aws --version
sam --version
```

If `winget` is unavailable, install from the MSIs instead: AWS CLI v2
(`https://awscli.amazonaws.com/AWSCLIV2.msi`) and SAM CLI (the Windows x86_64
installer on the `aws/aws-sam-cli` GitHub releases page).

## Part C — Point the CLIs at your account

```powershell
aws configure
```

Answer the four prompts:

| Prompt | Value |
|---|---|
| AWS Access Key ID | from Part A |
| AWS Secret Access Key | from Part A |
| Default region name | `us-east-1` (or your preferred region) |
| Default output format | `json` |

Verify the credentials work:

```powershell
aws sts get-caller-identity
```

You should see your **Account** number and the `hygiene-deployer` **Arn**.

## Part D — Optional: let the smoke test see a brand-new volume

`config/config.yaml` has `ebs.min_available_hours: 24` — a guard so the bot
never flags a volume that is merely waiting for an Auto Scaling group to
attach it. A volume you create in Part G is seconds old, so for the demo:

1. Open `config/config.yaml`.
2. Under `ebs:`, change `min_available_hours: 24` to `min_available_hours: 0`.
3. Save. (Set it back to `24` and run `sam deploy` again after the demo.)

Skip this step if you don't mind waiting 24 hours before the smoke test
discovers your test volume.

## Part E — Build and deploy the stack

From the project folder:

```powershell
cd C:\Users\suraa\Downloads\cloud-hygiene-bot
sam build --template-file infrastructure/template.yaml
sam deploy --guided
```

Answer the guided prompts as follows:

| Prompt | Answer |
|---|---|
| Stack Name | `cloud-hygiene-bot` |
| AWS Region | `us-east-1` (the region you configured in Part C) |
| Parameter ScanSchedule [rate(1 day)] | press Enter |
| Parameter CleanupSchedule [rate(1 day)] | press Enter |
| Parameter ScanRegions [us-east-1] | press Enter (or comma-separated, e.g. `us-east-1,eu-west-1`) |
| Parameter ArchiveBucketName [] | press Enter (leave empty for now) |
| Parameter SlackEnabled [false] | press Enter |
| Confirm changes before deploy [Y/n] | `Y` |
| Allow SAM CLI IAM role creation [Y/n] | `Y` |
| Disable rollback [N/y] | `N` |
| "... may not have authorization defined, Is this okay?" [y/N] *(only if asked)* | `y` — it's the EventBridge schedule; no HTTP auth is involved |
| Save arguments to configuration file [Y/n] | `Y` |
| SAM configuration file [samconfig.toml] | press Enter |
| SAM configuration environment [default] | press Enter |
| Deploy this changeset? [y/N] | `y` |

When it finishes you'll see `Successfully created/updated stack - cloud-hygiene-bot`
and the outputs `ScanFunctionArn`, `CleanupFunctionArn`, `NotificationTopicArn`,
`ResourceTableName`, `AuditTableName`.

**Check it in the console:** CloudFormation → **Stacks** → `cloud-hygiene-bot`
→ **Resources** tab. Expect: `cloud-hygiene-scan` and `cloud-hygiene-cleanup`
(AWS::Lambda::Function), `cloud-hygiene-resources` and `cloud-hygiene-audit`
(AWS::DynamoDB::Table), `cloud-hygiene-notifications` (AWS::SNS::Topic),
`cloud-hygiene-scan-errors` (AWS::CloudWatch::Alarm), and two EventBridge rules.

## Part F — Subscribe your email to notifications

1. Open the **SNS** console → left navigation **Topics** → click
   **cloud-hygiene-notifications**.
2. **Create subscription** tab:
   - **Protocol:** Email
   - **Endpoint:** your email address
   - Click **Create subscription**.
3. Open your inbox for the **"AWS Notification - Subscription Confirmation"**
   email and click **Confirm subscription**. The SNS console should show the
   subscription status as **Confirmed**.
4. (Optional) repeat steps 2–3 for a second address.

## Part G — Smoke test: discover → notify

1. **Create a test orphan.** Open the **EC2** console → left navigation
   **Volumes** → **Create volume**:
   - **Volume type:** gp3
   - **Size:** 1 GiB
   - **Availability Zone:** `us-east-1a`
   - Leave everything else default → **Create volume**.
   - Note the new volume ID (`vol-...`).
2. **Tag it.** Select the volume → **Tags** tab → **Manage tags** → add
   `environment` = `dev` and `owner` = `<your name>` → **Save**.
3. **Invoke the scanner manually.** Lambda console → **Functions** →
   `cloud-hygiene-scan` → **Test** tab → **Create new event**:
   - **Event name:** `manual-scan`
   - **Event JSON:** `{}`
   - **Save** → **Test**.
4. **Read the response.** Expect `statusCode: 200`, `discovered: 1`,
   `errors: 0`, and an `estimated_monthly_savings_usd` around `0.08`.
5. **Check your inbox.** Within seconds the SNS email should arrive with the
   resource ID, type, region, owner, reason, estimated cost, suggested action,
   and the 7-day expiry (all fields from `src/notifications/notifier.py`).
6. **Check the tracking table.** DynamoDB console → **Tables** →
   `cloud-hygiene-resources` → **Explore items**: the row for your `vol-...`
   should show `state: NOTIFIED`, `notified_at` set, `grace_period_days: 7`.
   In `cloud-hygiene-audit` (also **Explore items**) you should see two rows
   for that volume: `DISCOVERED` and `STATE->NOTIFIED`.
7. **Rescan to prove idempotency.** Click **Test** again on
   `cloud-hygiene-scan`. Expect `discovered: 1` again, **no second email**, and
   the state still `NOTIFIED` — this exercises the duplicate-notification fix
   from the troubleshooting write-up.

## Part H — Smoke test: dry-run cleanup (nothing is deleted)

1. Lambda console → **Functions** → `cloud-hygiene-cleanup` → **Test** tab →
   create/save an event with JSON `{}` → **Test**.
2. The response shows `dry_run: true`. Unless the resource has been approved
   and 7 days passed it reports zero candidates; nothing is deleted either way —
   the Lambda has `CLEANUP_EXECUTE='false'` and `config.yaml` has
   `cleanup.dry_run: true`.
3. The EC2 **Volumes** page still lists your volume as **Available**.

## Part I — Approvals on real AWS (optional)

Email replies go to `no-reply@amazon.com` — they are **not** read by the bot.
Approvals arrive as API invocations instead. In the Lambda console →
`cloud-hygiene-cleanup` → **Test** tab → create an event with:

```json
{"action": "approve", "resource_id": "vol-...", "region": "us-east-1", "actor": "your-name"}
```

**Test** returns `statusCode: 200` and the DynamoDB item moves to `APPROVED`
(`reject` works the same way and moves it to `REJECTED`). Cleanup still won't
execute until Part J, because execution is double-gated.

## Part J — Enabling real execution (only if you truly want to test deletion)

Read this twice. Real deletion requires **both** switches flipped:

1. `config/config.yaml`: set `cleanup.dry_run: false`, then `sam build` +
   `sam deploy` (no `--guided` needed now — answers are saved in
   `samconfig.toml`).
2. Lambda console → `cloud-hygiene-cleanup` → **Configuration** →
   **Environment variables** → **Edit** → set `CLEANUP_EXECUTE` to `true` →
   **Save**.

For S3 buckets, also create an archive bucket (S3 console → **Create bucket**,
globally unique name) and set `ArchiveBucketName` during deploy; the bot
refuses to delete a bucket without an archive destination.

Do **not** enable this until you've tested the full approval flow with the
1 GiB test volume — and revert both switches afterwards.

## Part K — Tear down (do this when you're done)

1. **Delete the test volume:** EC2 console → **Volumes** → select the volume →
   **Actions** → **Delete volume**.
2. **Delete the stack** (removes both Lambdas, the schedules, both DynamoDB
   tables, the SNS topic, the alarm, and the IAM roles):

   ```powershell
   sam delete --stack-name cloud-hygiene-bot --region us-east-1
   ```

   (or CloudFormation console → **Stacks** → `cloud-hygiene-bot` → **Delete**).
3. **Delete the deploy user:** IAM console → **Users** → `hygiene-deployer` →
   **Security credentials** → delete the access key → **Delete user**.
   Optionally remove the local profile: delete the `hygiene-deployer` section
   from `C:\Users\<you>\.aws\credentials`.
4. If you created an archive bucket in Part J: S3 console → open the bucket →
   **Empty** → **Delete**.

After this, nothing from the bot remains in your account and there is nothing
left to bill.

---

## What the smoke test proves — and what it doesn't

- **Proven after Part G:** real AWS wiring works end to end — EventBridge/Lambda
  execution, IAM policies, DynamoDB writes, SNS email delivery, the scanner's
  AWS API calls, and the idempotency fix on rescan.
- **Still mock-verified only until you do it:** Slack webhook delivery (set
  `SLACK_WEBHOOK_URL` and `SlackEnabled=true`), RDS idle detection and S3
  archival with real resources (the demo covers both on moto), and — unless you
  do Part J — real deletion. The README's "Notes and limitations" says the
  same; this walkthrough is the script to change that.
