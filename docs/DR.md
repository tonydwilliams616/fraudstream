# Disaster recovery (Phase 7)

> **What this is:** how fraudstream keeps scoring card transactions if the
> primary region (us-east-1) is lost, how fast it recovers (RTO) and how much
> data it can lose (RPO), the runbook, and the measured results of the drill.
> **Status:** drilled on 16 Dec 2026 - see "Drill results" at the end. RPO met
> (no archived data lost); RTO 46 min 56 s against a 45-minute target.

## Scope

- **Covered:** loss of us-east-1 - the endpoint, MSK, ECS, the registry and the
  primary S3 buckets are unreachable. Scoring is restored in **us-west-2**
  from replicated data, with the last known-good model.
- **Written but not yet drilled:** failback to us-east-1 (runbook below).
- **Not covered:** retraining in the DR region, account-level loss (one
  account holds both regions).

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
5. **The post-deploy check raced the autoscaler.** On drill day, the merge
   deploy's `promotion verify` found the primary endpoint `Updating` (scaling
   2 -> 3 instances at 12:07 under normal traffic) and refused - correctly, it
   can't vouch for an endpoint mid-change. A re-run passed. Backlog: wait and
   retry while an update is only a change of instance count.
6. **Prove a replay by IDs, not by counters.** The first check, run while the
   DR consumer was still working through the backlog, found 49,927 of 72,631
   transactions re-scored; a minute later all 72,631. Comparing transaction
   IDs between the original archive and the DR archive is what shows nothing
   was lost.

## Failback runbook (written, not yet drilled)

Returning to us-east-1 once it is healthy, without losing what was scored in
us-west-2 during the outage. Failback is a second risky change, so it is
planned, not rushed: the DR region keeps scoring until the primary is ready.

**What makes it more than "redeploy the primary":** replication runs one way
only (us-east-1 -> us-west-2). Everything the DR consumer archived (files
named `...ip-10-41-...`) and any chargebacks the DR simulator wrote exist
**only in us-west-2** until they are copied back (step 4).

1. **Rebuild us-east-1 and check it** (the normal deploy; `promotion verify`
   runs after 40-serving):
   ```
   gh workflow run terraform-deploy.yml -f stack=all
   ```
2. **Hold the primary apps** until the data is home - the rebuild starts them,
   so scale them to zero as soon as the apply is green:
   ```
   aws ecs update-service --region us-east-1 --cluster fs-apps --service fs-simulator --desired-count 0
   aws ecs update-service --region us-east-1 --cluster fs-apps --service fs-consumer --desired-count 0
   ```
3. **Stop new work in DR and let it drain** (start of the failback cut-over -
   note the time). Stop the DR simulator, then wait until the DR consumer
   writes no new archive file for two minutes (Kafka is empty):
   ```
   aws ecs update-service --region us-west-2 --cluster fs-apps --service fs-simulator --desired-count 0
   aws s3api list-objects-v2 --region us-west-2 --bucket fs-scored-831547420318-us-west-2 --prefix "scored/dt=$(date -u +%F)/" --query "sort_by(Contents[?contains(Key,'ip-10-41')],&LastModified)[-1].[Key,LastModified]"
   ```
   Then stop the DR consumer the same way (`fs-consumer`, desired count 0).
4. **Bring the DR data home.** Only the DR consumer's archive files, and the
   chargeback files (the ones replicated from us-east-1 already exist there
   with the same size, so `--size-only` skips them):
   ```
   aws s3 sync s3://fs-scored-831547420318-us-west-2/scored/ s3://fs-scored-831547420318/scored/ --exclude "*" --include "*ip-10-41*" --source-region us-west-2 --region us-east-1
   aws s3 sync s3://fs-scored-831547420318-us-west-2/labels/ s3://fs-scored-831547420318/labels/ --size-only --source-region us-west-2 --region us-east-1
   ```
   No replication loop: the copies are new objects in us-east-1 and are
   replicated to us-west-2 again (same keys, a new version), but the replica
   bucket has no rule of its own.
5. **Reconcile the model.** If a model was promoted in DR, register its run
   in the us-east-1 registry and promote it with the normal PR; otherwise
   us-east-1 keeps serving what `model.auto.tfvars` pins.
6. **Cut over: start the primary apps** (consumer first, then simulator) and
   check new `...ip-10-40-...` archive files appear. The time since step 3 is
   the failback outage. Transactions scored in both regions are absorbed by
   the transaction_id de-duplication every reader applies.
   ```
   aws ecs update-service --region us-east-1 --cluster fs-apps --service fs-consumer --desired-count 1
   aws ecs update-service --region us-east-1 --cluster fs-apps --service fs-simulator --desired-count 1
   ```
7. **Tear down only the DR hourly stacks** (the destroy workflow would take
   both regions down), then check:
   ```
   for s in 40-serving 35-apps 30-streaming 15-nat; do scripts/tf-region.sh us-west-2 "$s" destroy -auto-approve; done
   python scripts/ops/check_teardown.py --region us-west-2
   ```
   The pilot light (network, roles, replicas, DR registry) stays.

| | fraudstream | A real bank |
| --- | --- | --- |
| Switching traffic | Start/stop our own simulator | DNS or global load-balancer failover (e.g. Route 53 health checks), often automated |
| Data written in DR | Copied back by hand (step 4) | Two-way replication keeps both regions in step |
| When | Any time after the primary is healthy | A planned change window, with its own rollback plan |

## Drill results - 16 Dec 2026

The outage was simulated by stopping the primary simulator and consumer
(desired count 0) rather than tearing the primary down, so the DR deploy
didn't wait behind a teardown on the shared Terraform state lock. Both regions
were torn down together afterwards.

| | Result |
| --- | --- |
| Before T0 | us-east-1 rebuilt from main; PR #79 plans against the running stack: **No changes** for all four hourly stacks; scoring at ~20 transactions/s |
| **T0** (disaster declared) | **13:01:48 UTC** - primary simulator and consumer stopped |
| **RPO** | Newest us-east-1 archive file (13:02:21, the consumer's final flush on shutdown) was already in us-west-2: **no archived data lost**. Not measured: transactions produced to MSK but not yet scored at T0 - in a real outage those are lost with the region |
| DR deploy | One workflow run (`region=us-west-2`, `stack=all`), apply 44 min 53 s; MSK creation the largest part |
| Model | `fs-fraud-detection/1` in us-west-2 (= us-east-1 v9) Approved, `promotion verify` confirmed it serving, recorded as champion in us-west-2 at 13:47:56 |
| **RTO** | First archive file from the DR consumer (`ip-10-41-...`) at 13:48:44: **46 min 56 s** - the 45-minute target **missed by about 2 minutes** |
| Replay | Scoring hour 12:00 from the replica bucket: 60 files (one per minute, none missing), 72,631 transactions, 0 duplicates, ~100/s; **72,631 of 72,631 re-scored in us-west-2, 0 missing** (checked by transaction ID) |
| Teardown | One destroy run for both regions (16 min 32 s, green); `check_teardown.py` **PASS** in us-east-1 and in us-west-2 - nothing billed by the hour left in either region |

### What the drill showed

- **The data side works**: replication, the backfill and the KMS fix mean the
  DR region had every archived transaction, the model and the images before
  the outage started; nothing had to be copied after T0.
- **The RTO is an infrastructure-build time.** The stacks are applied one
  after another (network, NAT, ML, MSK, apps, endpoint) and MSK alone takes
  20-40 minutes. Ways to get under 45 minutes, cheapest first:
  - apply 15-nat and 30-streaming in parallel (both only need the network) -
    saves the NAT's few minutes;
  - start the DR deploy without waiting for an approval click during a
    declared disaster;
  - keep MSK running in us-west-2 (warm standby): ~$0.61/hour all the time,
    and the RTO drops to roughly the endpoint and apps (~15 minutes).
  A real bank would choose by the impact tolerance set for the service; for
  post-authorisation fraud monitoring, ~45 minutes is defensible.
