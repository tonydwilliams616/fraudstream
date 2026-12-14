# Disaster recovery (Phase 7)

> **What this is:** how fraudstream keeps scoring card transactions if the
> primary region (us-east-1) is lost, how fast it recovers (RTO) and how much
> data it can lose (RPO), the runbook, and the measured results of the drill.
> **Status:** DRAFT - targets and runbook written; the "Drill results" section
> is filled in after the drill.

## Scope

- **Covered:** loss of us-east-1 - the endpoint, MSK, ECS, the registry and the
  primary S3 buckets are unreachable. Scoring is restored in **us-west-2**
  from replicated data, with the last known-good model.
- **Not covered:** failback to us-east-1 (outline at the end), retraining in
  the DR region, account-level loss (one account holds both regions).

## Targets

| | Target | How it is measured |
| --- | --- | --- |
| **RTO** (time to recover) | **< 45 min** from "disaster declared" to the first transaction scored in us-west-2 | T0 = the moment the drill is declared; the end = the first new archive file written by the DR consumer |
| **RPO** (data that can be lost) | **A few minutes** of scored events | Archive files are written once a minute; S3 replication usually copies them within about a minute (seen on 10 Dec: PENDING to COMPLETED in ~1 min). No SLA: Replication Time Control is not enabled |

What dominates the RTO: creating MSK (usually 20-40 min; once 1 h 45 min) and
the endpoint (~6-10 min). Everything else is minutes.

## Design: pilot light in us-west-2

The same Terraform stacks run in both regions - one instance per region, with
the region as a parameter (`scripts/tf-region.sh`). Each region keeps its own
Terraform state, and a DR stack never reads state from us-east-1.

| Always present in us-west-2 (persistent, ~$0/hour) | Built only for a drill or a real disaster (hourly) |
| --- | --- |
| Replica buckets: `fs-{datasets,artefacts,scored}-<account>-us-west-2` | `15-nat` - NAT gateways |
| ECR replicas of `fs/simulator`, `fs/consumer`, `fs/pipeline` (same digests) | `30-streaming` - MSK, ECS cluster |
| Terraform state bucket `fs-tfstate-<account>-us-west-2` | `35-apps` - simulator, consumer, drift and retrain checks |
| `10-network` - VPC 10.41.0.0/16, usw2-az1/2/3 | `40-serving` - SageMaker endpoint |
| `19-ml` - roles (suffix `-us-west-2`), model package group, champion parameter | |
| Registry: `fs-fraud-detection/1` = us-east-1 version 9 (run 3of8k0a200sb), Approved | |

## What is replicated, and how

| Data | Mechanism | Notes |
| --- | --- | --- |
| Datasets, model artefacts, scored archive (incl. chargebacks) | S3 Cross-Region Replication, one rule per bucket | SSE-KMS objects (all SageMaker outputs) are included and re-encrypted with `aws/s3` in us-west-2 - KMS keys are regional. **Delete markers are not replicated**, so a mistaken delete in us-east-1 doesn't remove the DR copy. STANDARD storage class (archive files are ~50 KB; IA bills 128 KB minimum). |
| Objects that existed before replication | S3 Batch Replication, `scripts/ops/backfill_replication.sh start` | Filter NONE/FAILED, safe to re-run. **Check with `verify`** (object counts) - a job reporting "0 failed" only covers the objects it considered eligible (see lesson 1). |
| Container images | ECR registry replication of `fs/*` + a creation template in us-west-2 | Immutable tags, keep-5 lifecycle in the replica repositories. |
| The model | Re-registered from replicated artefacts: `scripts/dr/register_dr_model.py` | A model package belongs to one region; uses only replicated files and the us-west-2 XGBoost image. Pinned in `terraform/stacks/40-serving/us-west-2.tfvars`. |
| In-flight Kafka messages | **Not replicated** | MSK is lost with its region. The archive is the system of record; `scripts/dr/run_replay.sh` plays a window of it into the DR cluster. |

## Runbook

Prerequisites: AWS credentials for the fraudstream account
(`source ./aws-login.sh`), the repository on an up-to-date `main`.

1. **Declare the disaster.** Note the time as **T0** (UTC).
2. **Check the data in us-west-2** - the newest archive file is the RPO:
   ```
   aws s3api list-objects-v2 --region us-west-2 --bucket fs-scored-831547420318-us-west-2 --prefix "scored/dt=$(date -u +%F)/" --query 'sort_by(Contents,&LastModified)[-1].[Key,LastModified]'
   ```
3. **Check the DR model** is registered and Approved (re-run if needed - it's idempotent):
   ```
   python scripts/dr/register_dr_model.py 3of8k0a200sb --approve --source "us-east-1 fs-fraud-detection/9"
   ```
   If a newer model was serving in us-east-1, register its run and change
   `40-serving/us-west-2.tfvars` in a PR first.
4. **Build the hourly stacks in us-west-2** (one workflow run; approve the
   production deployment):
   ```
   gh workflow run terraform-deploy.yml -f stack=all -f region=us-west-2
   ```
   The run applies 10-network and 19-ml (no changes), then 15-nat,
   30-streaming, 35-apps and 40-serving, checks the model is Approved, and
   verifies the endpoint serves it (`promotion verify`).
   *From a laptop instead:* `scripts/tf-region.sh us-west-2 <stack> apply`
   for each stack in that order.
5. **Confirm scoring.** The consumer's logs (`/fs/apps/consumer` in
   us-west-2) show batches scored; the first new file under
   `scored/dt=<today>/` in the replica bucket after T0 marks the **end of the
   RTO**.
6. **Replay the last hour before the disaster** into the DR cluster:
   ```
   scripts/dr/run_replay.sh us-west-2 <FROM_HOUR> <TO_HOUR>
   ```
   Hours are scoring hours in UTC (`YYYY-MM-DDTHH`, TO exclusive). The
   simulator's log group shows the replay's counts (files, records,
   duplicates dropped, sent/delivered/failed).
7. **Check the replayed transactions were scored** (same IDs, new offsets -
   the archive is de-duplicated on `transaction_id` by every reader).
8. **Tear down** both regions and confirm nothing billable is left:
   ```
   gh workflow run terraform-destroy.yml -f confirm=destroy
   python scripts/ops/check_teardown.py --region us-east-1
   python scripts/ops/check_teardown.py --region us-west-2
   ```

## Accepted gaps in the DR region (cost and scope choices)

| Gap | Why accepted | What a bank would do |
| --- | --- | --- |
| No Prometheus/Grafana dashboards | Managed Prometheus/Grafana are regional and Grafana sign-in uses IAM Identity Center in us-east-1 | Region-independent monitoring, or a second stack in the DR region |
| CloudWatch alarms change state but notify nobody | The alert topic (KMS key, email subscription) lives in us-east-1 | A paging tool (PagerDuty, Opsgenie) reachable from any region |
| No endpoint data capture | Nothing in DR reads it; the capture bucket isn't replicated | Capture in both regions |
| No automatic promotion PRs; no retraining | The approval-to-PR rule runs in the primary region only; no training pipeline in DR | Pipelines deployable in both regions |
| No last-known-good model behind the DR endpoint | A us-east-1 model package can't be used in us-west-2 | Registries kept in sync in both regions |
| RPO "typically minutes", no SLA | Replication Time Control costs extra | RTC (99.99% within 15 min) and alarms on replication lag |
| AWS-managed `aws/s3` keys | Free, rotated by AWS | Customer-managed multi-region KMS keys |
| Same AWS account for both regions | Cost and simplicity | A separate, locked-down DR account |

## What a real bank would add

| | fraudstream | A real bank |
| --- | --- | --- |
| Strategy | Pilot light, RTO < 45 min | Card authorisation often active-active; fraud scoring warm standby or active-active |
| During failover | Scoring pauses; transactions are replayed | Falls back to rules so cards keep working; the model catches up |
| Streams | Archive replay from S3 | MSK Replicator / MirrorMaker between regions |
| Testing | A drill with measured results (below) | Regular game days that fail over for real, reviewed against impact tolerances set by regulators |

## Lessons from building it

1. **"Complete, 0 failed" is not proof.** The first backfill reported success
   but copied only 26 of 112 artefacts: replication skips SSE-KMS objects
   unless the rule includes them, and every SageMaker output is SSE-KMS.
   Found by counting objects on both sides (`backfill_replication.sh verify`).
2. **A per-day idempotency token would have hidden a re-run.** S3 Batch
   returns the existing job for the same token; the token is now per minute.
3. **Changing a shared module or the deploy workflow selects every stack.**
   DR changes were kept inside individual stacks; workflow changes are merged
   with their all-stacks deploy rejected.
4. **`configure-aws-credentials` overwrites `AWS_REGION`.** Region
   comparisons in the deploy workflow use a fixed `PRIMARY_REGION`.

## Failback (outline, not drilled)

Rebuild us-east-1 with the normal deploy; replicate any data written in
us-west-2 during the outage back (it is not replicated by the current rules);
promote the model through the normal PR; then tear down the DR stacks.

## Drill results

*To be filled in after the drill.*

| | Result |
| --- | --- |
| Date | |
| T0 (disaster declared) | |
| Newest archive file in us-west-2 at T0 (RPO) | |
| Hourly stacks built | |
| Endpoint InService | |
| First transaction scored in DR (RTO) | |
| Replay window, records, duplicates, delivered | |
| Teardown, check_teardown both regions | |
