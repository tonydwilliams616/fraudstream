# fraudstream

Real-time card-fraud scoring that keeps itself healthy. Transactions stream through
Kafka (Amazon MSK), are scored by an XGBoost model on a SageMaker real-time endpoint,
and data drift triggers a gated retrain and a blue/green promotion. Everything is
Terraform, delivered by GitHub Actions, and torn down nightly to control cost.

The focus is the **ML lifecycle** – data versioning, evaluation gates, safe deployment,
drift detection, retraining, DR – not model accuracy.

## Status

Phase 1 (foundations, data and baseline model) – complete. Phase 2 (streaming and serving) –
complete. Phase 3 (training pipeline and evaluation gate) – complete. Phase 4 (safe deployment
and scaling) – complete. Phase 5 (observability and SLOs) – complete. Phase 6 (drift detection,
automated retraining and promotion) – complete. Phase 7 (disaster recovery) – complete, drilled
16 Dec 2026. Add-on: explainability (SHAP) – complete. Next: Phase 8 (shadow testing).

### Phase 1 – data and baseline model

- **Data:** `transactions/v2` – 30 days, 10,000 cards, 506,357 transactions, 0.49% fraud in
  three styles (card testing, account takeover, online fraud). Rebuilt exactly from seed 42;
  table fingerprints are in its manifest. (v1 is kept unchanged; v2 fixed fraud tailing off at
  the end of the period.)
- **Features:** 8 per-transaction and 6 card-history features (schema v1), calculated by one
  `FeatureBuilder` for both training and live scoring. Tests guard against leakage and
  training-serving skew.
- **Baseline model:** XGBoost, split by time (days 1–21 train, 22–25 validation, 26–30 test),
  alert threshold chosen on validation for a 0.5% alert budget.
- **Test results** (XGBoost 3.0.5, 117 trees): PR-AUC 0.795 (95% range 0.760–0.830; random
  0.005), ~79 alerts/day, precision 0.77, recall 0.72. Recall by style: card testing 0.90,
  account takeover 0.52, online fraud 0.43.
- **Reproduce:** `python scripts/data/make_dataset.py --version v2 --seed 42`, then
  `python scripts/train/train_baseline.py` and `python scripts/train/package_model.py <run>`.

### Phase 2 – streaming and serving

```
simulator (Fargate) --transactions--> MSK --> consumer (Fargate) --CSV micro-batch--> SageMaker endpoint fs-fraud
                                               |                                       (model package v1, data capture)
                                               +--> scored / fraud.alerts topics
                                               +--> S3 archive scored/dt=/hour=/ (1 file a minute)
```

- **Streaming:** Amazon MSK, 3 brokers (kafka.m7g.large, one per AZ, KRaft), replication 3,
  `min.insync.replicas` 2, producers `acks=all` + idempotence, IAM auth over TLS only. Messages
  keyed by card, so each card's transactions stay in order on one partition.
- **Simulator:** streams new days for the training data's cardholders and shops at 10/s,
  with no labels on the wire (a bank learns about fraud later).
- **Model registry and serving:** the Phase 1 baseline registered as version 1 of
  `fs-fraud-detection` (container, weights, lineage, threshold and metrics recorded) and
  approved. The endpoint is built from the approved package; which version is served is one
  line in `terraform/stacks/40-serving/model.auto.tfvars`, so a promotion is a reviewed commit
  and a rollback is a revert. Data capture records every request and score for drift
  monitoring.
- **Consumer:** finds the deployed model through the registry (threshold and feature contract
  from the package; refuses an unapproved model or one expecting different features), builds
  features with the same `FeatureBuilder` as training, scores 50-transaction micro-batches in
  one endpoint call, and writes every scored record to Kafka and S3 with its model version,
  Kafka position and latency. Offsets are committed only after Kafka has confirmed the results
  and the S3 file is written (at-least-once); partition hand-overs checkpoint first.
- **Images:** ARM64, Debian 13 with OS patches, unprivileged user, read-only root filesystem,
  pinned by digest in the task definitions, Trivy-scanned in CI before push
  (`docs/security.md`).

**Measured (November 2026):**

| Check | Result |
|---|---|
| Endpoint vs local model (training-serving parity) | 3,421 test-day rows: max difference 3e-8 (float32 rounding), 0 alert decisions changed |
| End-to-end latency (produce → scored), steady state | p50 155 ms (waiting up to 200 ms for a micro-batch, plus one endpoint call) |
| Consumer killed mid-stream, then scaled 1 → 2 → 1 | 8,009 transactions over 14 minutes: 0 lost, 0 scored twice |
| Recovery | replacement task scoring again after ~100 s; hand-over between two running consumers 1.6 s |
| Full rebuild from nothing (one workflow run) | 43 minutes (mostly MSK and the endpoint) |
| Alert rate | 0.5–0.7% over a ~1-hour run (threshold set for a 0.5% budget); lower in short windows, as fraud arrives in bursts |

**Check it yourself** (platform up, `source ./aws-login.sh`):
`python scripts/serve/check_endpoint.py baseline-20261106T120445Z` (parity) and
`python scripts/ops/check_scoring.py --minutes 15` (no gaps, duplicates, latency).

### Phase 3 – training pipeline and evaluation gate

```
merge to main (model code) -> Container images -> Training pipeline workflow -> SageMaker Pipeline fs-fraud-training

  Prepare (fs/pipeline) -> Train (XGBoost 3.0-5, script mode) -> Evaluate (challenger vs champion, same days)
     -> GatePassed?  yes -> Register (PendingManualApproval)
                     no  -> GateRejected (the run fails, with the reason)
```

- **Pipeline:** the definition is built as plain data in `src/fraudstream/pipeline/definition.py`
  (no SageMaker SDK), unit-tested in CI, and upserted and started by
  `training-pipeline.yml` – after the images build for a merge that changed model code, or by
  hand with hyperparameter overrides. Nothing runs between runs; each run is four short jobs.
- **Training-serving parity by construction:** training runs in SageMaker's built-in XGBoost
  3.0-5 image, the same image the endpoint serves with. Prepare, evaluate and register run in
  our own `fs/pipeline` image, built from the same package.
- **Gate (champion vs challenger):** the champion is the newest *Approved* package, re-scored
  by the same code on the same days. The challenger needs PR-AUC ≥ 0.6, PR-AUC ≥ champion − 0.02
  and recall ≥ champion − 0.05. The rules are code, not run-time options: changing them needs a
  reviewed PR.
- **Approval stays separate:** a passing model is registered as `PendingManualApproval`. The
  pipeline's role cannot approve packages, and the endpoint still serves the version pinned in
  `model.auto.tfvars` – training, approval and deployment are three separate decisions.
- **Lineage:** one commit names everything in a run – the code checked out, the uploaded code
  bundle, the image tag and the package's `GitCommit` – and the package records the dataset
  version and fingerprint, run ID and full metrics.
- **Least privilege:** GitHub uses `fs-github-pipeline` (main only; can manage this one pipeline,
  pass its role to SageMaker and upload code). The jobs run as `fs-sagemaker-pipeline` (read
  datasets and models, write only under `models/fraud-pipeline/`, register but not approve).

**Measured (November 2026):**

| Run | Challenger (test days) | Champion v1, same days | Gate | Result |
|---|---|---|---|---|
| Normal settings | PR-AUC 0.810, recall 0.725, 77 alerts/day | PR-AUC 0.795, recall 0.715 | passed (needs ≥ 0.775 and ≥ 0.665) | v2 registered, `PendingManualApproval` |
| Deliberately weak (1 tree, depth 1) | PR-AUC 0.022, recall 0.955, 3,461 alerts/day | PR-AUC 0.795, recall 0.715 | failed: PR-AUC floor and vs champion | rejected, nothing registered |

A run takes ~14 minutes and costs ~$0.10. The weak model's *recall* was higher than the
champion's – it alerts on almost everything – which is why the gate leads with PR-AUC.

**Check it yourself:** `gh workflow run training-pipeline.yml --ref main -f n_estimators=1 -f max_depth=1 -f expect=rejected`
(the job passes only if the gate rejects the model).

### Phase 4 – safe deployment and scaling

```
promote --version N  ->  PR (approval check + plan guard)  ->  merge + approve deploy
   ->  approval checked again  ->  blue/green CANARY on fs-fraud  ->  verify live model == git
          green fleet takes 50% for 5 min while 3 alarms watch
          alarm  -> SageMaker returns all traffic to the last-known-good model by itself
          no alarm -> green takes 100%, blue kept 2 more minutes, then removed
```

- **Promotion is a reviewed commit.** `python -m fraudstream.promotion promote --version N`
  refuses any package that isn't Approved, then rewrites `model.auto.tfvars` with the new
  version, a comment recording its metrics, lineage and approval note, and the version it
  replaces as `previous_model_package_arn`. Approval is checked three times: on the PR's
  plan, right before 40-serving is applied, and by the consumer at run time.
- **Canary with automatic rollback.** Two instances (a canary may be at most half the new
  fleet; two also span two AZs). Alarms on 4xx errors (a model that fails on its input is
  reported as a 4xx `ModelError`), 5xx errors and p99 model latency above 500 ms. They catch
  a model that is broken or slow; a model that is quietly *wrong* is the evaluation gate's
  job before deployment and drift monitoring's after it.
- **Last-known-good stays deployed.** The served version and the previous one each keep a
  model and an endpoint config (`for_each`), so a rollback always has a config to return to.
  The oldest is deleted by the next promotion.
- **Verify the outcome, not the exit code.** After every 40-serving apply,
  `promotion verify` follows the live endpoint to the model package it really serves and
  fails the deploy unless it matches git - naming a rollback when that is what happened.
- **Plan guard.** Every plan is checked (`src/fraudstream/deploy_guard.py`): a plan that would
  replace or destroy the endpoint or the MSK cluster is refused (red on the PR, a hard stop on
  apply) unless a hand-started run sets `allow_replace`.
- **Auto scaling.** Target tracking keeps endpoint calls per instance near 100 a minute,
  between 2 and 4 instances; it scales out fast and in slowly. It scales in only below 90 per
  instance, so between 90 and 100 it holds steady. Normal traffic is ~280 calls a minute: a call
  can carry 50 transactions, but the consumer sends whatever arrived since its last poll -
  about 2 - so the endpoint settles at 3 instances (~94 each). Batching in the consumer would
  cut that roughly tenfold, for up to ~200 ms extra delay per transaction (backlog).

**Measured (November 2026):**

| Check | Result |
|---|---|
| v2 promoted (PR-AUC 0.810 vs v1 0.795 on the same days) | serving v2; `verify` confirms the live package matches git |
| Deliberately broken model v4 (13 features instead of 14), approved as a labelled test | canary started 17:13:18, `fs-fraud-errors-4xx` in ALARM 17:16:37, all traffic back on v2 by 17:17:09 - no human involved; deploy red: *"rollout of v4 was ROLLED BACK"* |
| Transactions during the broken canary | 17,874 scored in 30 minutes, 0 lost, 0 scored twice; the consumer stopped once when 4 retries in a row hit the broken fleet and resumed from its last commit (worst delay 218 s) |
| Load test, ~575 calls/min (real test-day rows) | normal traffic alone had already taken it from 2 to 3 (~141 calls per instance); the load test took it to the maximum of 4 within ~2 min; 0 errors; p99 latency 421 -> 280 -> 216 ms as instances arrived (p50 ~105 ms throughout); back to 3 at 18:12 once the load stopped, and held there |
| Training reproducibility | a second pipeline run on the same data, code and seed produced an identical model (PR-AUC 0.8103, recall 0.7245) |

**Check it yourself:** `python scripts/serve/register_broken_model.py`, approve it as a test,
`promote` it and watch it roll back; `python scripts/ops/load_test.py --per-minute 600 --minutes 15`
(use `caffeinate -i` on a Mac so it doesn't sleep mid-test).

#### Post-incident reviews

**13 Nov - endpoint replaced by a reviewed plan (~3.5 minutes without scoring).** Adding the
rollback block (`auto_rollback_configuration`) to the endpoint is a *forces replacement* change
in the AWS provider: Terraform deleted and recreated the endpoint. The PR's plan said so; review
missed it. Nothing was lost - transactions waited in Kafka (17,800, 0 lost, worst delay ~4.5 min).
*Fix:* the plan guard now refuses any plan that replaces the endpoint or MSK.

**14 Nov - v2 promotion, ~81 minutes without scoring, 0 transactions lost.**

| Time (UTC) | What happened |
|---|---|
| 12:39 | Deploy starts the v1 -> v2 blue/green update |
| 12:42 | SageMaker abandons it before the canary: the endpoint's role lacks `cloudwatch:DescribeAlarms` (SageMaker checks the rollback alarms as the endpoint's role). Customers stay on v1 |
| 12:43 | Terraform reports "Modifications complete" (it only waited for `InService`), the deploy goes green, then Terraform **deletes the v1 config and model the endpoint is still running on** |
| ~12:45 | The consumer's model lookup fails on the deleted config; it crash-loops (39 restarts). Scoring stops; transactions wait in Kafka. No alert fires |
| 13:30 | Deploy deadlock: the fix's merge rebuilt the app images, so 35-apps waited for a consumer that couldn't start until 40-serving - which runs after 35-apps - was fixed |
| 13:55 | The endpoint can't be updated at all: a blue/green update needs the current config, which no longer exists |
| 14:00 | Recovery: endpoint deleted and recreated on v2 (a create, which the guard allows); consumer drains the backlog |

Impact: ~81 minutes of delayed fraud checks; 64,699 transactions, 0 lost, 0 scored twice.

| Root cause | Fix |
|---|---|
| Endpoint role couldn't read the rollback alarms | `DescribeAlarms` added - on `"*"`: scoped to the alarm ARNs it is denied, because SageMaker's check is evaluated against `"*"` (found with the IAM policy simulator on 15 Nov) |
| Terraform reported an abandoned update as success, then deleted in-use objects | `promotion verify` after every apply; last-known-good model and config kept deployed |
| Consumer crash-loops when its model lookup fails | Backlog: keep the last known model and retry instead of exiting |
| Nobody was alerted for 80 minutes | Phase 5: MSK consumer-lag alarm (emails ~12 minutes into an outage) and SLO burn-rate alerts - both proven by stopping the consumer |
| A broken dependency blocked the deploy of its own fix | Single-stack deploy as the break-glass path |
| Stale state lock after a cancelled run | `terraform force-unlock`, only once the lock holder is confirmed dead |

Also seen: a 90-minute Terraform timeout while MSK was still creating (AWS took ~1h45m) tainted a
healthy cluster; it was checked in AWS and untainted rather than replaced.

### Phase 5 – observability and SLOs

```
consumer :8000/metrics --(ADOT collector sidecar, every 15 s, SigV4)--> Managed Prometheus
     rules: SLO recording rules + alerts --> Alertmanager --> SNS (KMS) --> email
Managed Grafana (SSO) <-- Prometheus + CloudWatch      MSK consumer lag --> CloudWatch alarm --> SNS
```

![Consumer overview dashboard](docs/images/consumer-overview.png)

- **The consumer publishes its own vital signs** on `:8000/metrics` (`prometheus_client`):
  transactions consumed and scored, alerts by model version, end-to-end latency (produced ->
  scored), every endpoint call's duration and failures, transactions per call, the score
  distribution, the live model and the time of the last offset commit. Labels are kept to
  `model_version` and `task` - every label value is a separate stored series.
- **A collector sidecar ships them.** An ADOT (AWS Distro for OpenTelemetry) collector in the
  consumer's task reads the page over `localhost` (no port opened), adds a `task` label so two
  tasks overlapping during a deploy don't collide, and remote-writes to Amazon Managed Service
  for Prometheus, signed with the task role (write access to that one workspace). It is
  non-essential: if it dies, scoring carries on.
- **Managed Grafana, as code.** IAM Identity Center sign-in; its own role reads Prometheus and
  CloudWatch. Data sources and dashboards (`terraform/stacks/25-dashboards/dashboards/*.json`) are
  applied by Terraform with a Grafana service-account token that rotates every 25 days.
- **SLO: 99% of transactions scored within 5 seconds of being produced.** Error budget 1% (~259,000
  transactions a month at 10/s). Multi-window burn-rate alerts: **fast** (14.4x the allowed rate
  over 1 hour AND 5 minutes -> page) and **slow** (6x over 6 hours AND 30 minutes -> ticket). Also:
  no offset commit for 5 minutes, metrics page down, endpoint errors over 5%, alert rate over 1%.
  The rules are unit-tested with `promtool` in CI.
- **"Consumer completely gone" is measured from outside it.** A dead consumer can't report that it's
  dead - and with no samples, Prometheus rules go quiet. A CloudWatch alarm on MSK's own count of
  unread messages (`SumOffsetLag` > 3,000, i.e. 5 minutes of traffic, for 2 x 5 minutes) covers it;
  it lives in the ephemeral apps stack, so the nightly teardown never trips it.
- **Alert delivery:** Alertmanager and CloudWatch publish to the ops-alerts SNS topic, encrypted
  with a customer-managed KMS key whose policy lets both services in (the AWS-managed SNS key's
  policy can't be changed). FIRING and RESOLVED messages both arrive by email.

![Endpoint dashboard during a load test](docs/images/endpoint-scaling.png)

*Endpoint dashboard (CloudWatch) during a load test: calls per instance jump to ~190 against the
scaling target of 100, and a 4th instance is added; model latency stays under 9 ms, 0 errors.*

**Measured (21 November 2026):**

| Check | Result |
|---|---|
| Normal operation | 10 transactions/s scored; end-to-end p99 ~0.2 s; endpoint call p50 ~13 ms, p99 ~25 ms; 0 errors; alert rate ~0.3–0.6% |
| Transactions per endpoint call | ~2.1 (each call can carry 50) - the case for micro-batching, now measured |
| SLO recording rule on live data | 0% of transactions slower than 5 s |
| Load test (575 calls/min) | 3 -> 4 instances, 0 errors |
| Outage test 1: consumer stopped | **Found a bug:** the alarm used `EstimatedMaxTimeLag`, which MSK works out from how fast the consumer reads - with nobody reading it fell to 0, so the alarm could never fire. Unread messages meanwhile grew ~3,000 every 5 minutes. Switched to `SumOffsetLag` the same evening |
| Outage test 2: consumer stopped 18:41 | **ALARM email at 18:53** (~12.5 minutes); restarted -> backlog drained in ~2 minutes -> fast-burn page 19:05 (the late transactions spending the budget) -> **OK** 19:07 -> fast burn resolved 19:10 |

![Lag panel during outage test 1](docs/images/lag-alarm-bug.png)

*The original lag metric during outage test 1: it drops to 0 when the consumer stops - exactly when
it should climb. Found by breaking the system on purpose, not by reading the docs.*

#### What the tests taught

- **Test alerts by causing the failure.** Rule unit tests prove the logic; only the outage test
  proved the *metric* was wrong.
- **No samples = "resolved", not "healthy".** The slow-burn alert resolved while the consumer was
  stopped, because its rule had no data. Keep one signal that doesn't depend on the failing
  component.
- **Lag alerts during, the SLO after.** A transaction's latency is known only when it's scored, so
  the burn-rate page arrives as the backlog is cleared - the damage report, not the smoke alarm.
- **Recovery compresses time.** Twenty minutes of transactions scored in two made a normal burst
  of fraud look like a spike (`AlertRateHigh` fired for 5 minutes).
- Along the way: Fargate only accepts set CPU/memory pairs (1.5 GB at 0.5 vCPU is rejected at
  apply, so a variable validation now catches it at plan); AWS's `ReadOnlyAccess` lacked
  `grafana:ListWorkspaceServiceAccounts` (added to the plan role); Managed Grafana's own AWS app
  still uses SigV4 on the core Prometheus data source, which Grafana marks deprecated (migration
  to the Amazon Managed Service for Prometheus plugin is on the backlog).

**Cost:** Managed Prometheus within the free tier; Managed Grafana $9 per active admin/editor per
month after a 90-day trial (plus $9 in months Terraform uses its service account); KMS key ~$1/month.
All persistent - and the Grafana workspace bills its minimum licence while it exists, so it is
destroyed when the project is finished. `python scripts/ops/check_teardown.py` proves nothing
hourly is left after a teardown.

### Phase 6 – drift detection, automated retraining and promotion

```
simulator --(drift switch: SSM /fs/simulator/drift)--> Kafka --> consumer --> scored archive (S3)
    \--(chargebacks, 1-3 simulated days later)--> S3 labels/chargebacks/
hourly drift check (ECS task) --PSI per feature, per model--> CloudWatch --> alarm fs-data-drift
alarm --> EventBridge --> SQS retrain request
retrain check (ECS task, every 15 min): request + matured post-drift days?
    --> build live/vN (archive + chargebacks) --> SageMaker pipeline --> gate --> registry (Pending)
person approves --> EventBridge --> GitHub repository_dispatch --> Promote model workflow --> PR
person merges --> 40-serving canary --> promotion verify --> /fs/model/champion (SSM)
```

![Alert rate during the drift test](docs/images/drift-alert-rate.png)

*Alerts by model during the first drift test: prices doubled at 16:11 and the daily alert burst
rose from ~11 to 27 a minute - the model's decisions changed before anyone retrained it.*

- **The world can be changed on demand.** The simulator reads a drift scenario from SSM every
  minute (`amount_inflation` doubles every amount) - no restart, fail-safe on a bad value, and
  reset by the nightly teardown.
- **Labels arrive late, as in a bank.** Kafka never carries `is_fraud`. For each fraud the
  simulator posts a chargeback 1-3 simulated days later (about 1 in 10 is never reported).
- **Drift is our own PSI job.** SageMaker Model Monitor is closed to new customers, so an hourly
  ECS task compares the previous clock hour of the scored archive with *the serving model's own*
  training baseline (written by the pipeline's Prepare step): one PSI per feature and model
  version. Only the 8 purchase features can raise the alarm (worst one over 0.25 in either of the
  last two hours); the 6 card-history features are reported only, because they always look
  different while a fresh stream warms up. Fewer than 20,000 rows gives no verdict, and a
  missing baseline is an error, never "no drift".
- **The alarm files a retrain request; it doesn't retrain.** Detection needs no labels;
  retraining does. The alarm's state change lands on an SQS queue, and a retrain check every 15
  minutes waits until enough days **after** the drift have matured (2 train + 1 validation +
  1 test, plus the 3-day chargeback window). Then it builds `live/vN` from the session
  (point-in-time cut-off, maturity, dedupe by transaction ID), starts the pipeline with
  `SkipDays` so features use the whole session but training uses only post-drift days, and
  deletes the request: one drift episode, one retrain.
- **The gate compares with production.** The champion is the version the last deploy verified
  as serving (`/fs/model/champion`), falling back to the newest Approved version.
- **Approval opens the promotion PR.** Approving a version in the registry emits an event;
  EventBridge calls GitHub's `repository_dispatch` (token in an EventBridge connection, set by
  hand, never in Terraform state), and the Promote model workflow rewrites `model.auto.tfvars`
  and opens a PR carrying the gate's evidence. A person merges; the Phase 4 canary deploys.

**Measured (28 Nov - 7 Dec 2026, simulator at 10 and 20 transactions/s):**

| Check | Result |
|---|---|
| Drift check, world unchanged | amount PSI 0.0004; full hour stable |
| Prices doubled | Partly-drifted hour 0.2495 (no alarm); first full hour **0.397 -> alarm + email** |
| Training-set builder (28 Nov session) | 114,334 transactions -> 64,028 matured rows, 314 frauds; letters after the cut-off ignored |
| Readiness arithmetic | Waited exactly until the session passed first post-drift day + 4 + 3 days |
| Retrain on post-drift days (live/v2) | PR-AUC **0.605 -> 0.698**, recall 62% -> 74% at the same ~111 alerts/day |
| Fully automatic run (7 Dec) | Alarm 13:06 -> retrain started 13:56 in the container -> v10 registered; v10 not better than v9 on the same days, so **v10 rejected, v9 promoted** by a person |
| Approval -> PR | Promotion PR opened ~1 minute after approval, no clicks |
| After promotion | Same doubled-price traffic: v2 amount PSI **0.392**, v9 **0.0003** |

#### What the tests taught

- **Retraining can't start when the alarm rings.** The new world's labels haven't arrived; an
  immediate retrain mostly relearns the old world. The gap is bridged by waiting, not by
  training on immature data.
- **"Approved" is not "in production".** The gate first compared v10 with v9 (approved, not yet
  deployed) while v2 was serving - hence the champion parameter written by the deploy.
- **Passing the gate isn't the same as being better.** v10 passed on tolerance; v9 was better
  on the same days and proven on a second session. That choice is why approval is human.
- **Failures only a live run finds:** a read-only container with no writable `/tmp`; a
  pipeline-only change that rebuilt every image and restarted (and replayed) the simulator
  mid-session - so "session progress" is now the latest time seen, never the newest file; an
  account quota for processing instances that dropped to 0; a nightly teardown that GitHub
  started 8 hours late and that destroyed a fresh rebuild - so a late scheduled run now stands
  down when a deploy has run since its slot.
- **A short window can look like drift.** A 41-minute window over-represented early hours of the
  day: `hour_of_day` scored 0.12 on unchanged data. Daily-cycle features need whole cycles.

**Cost:** the drift check and retrain check are seconds of Fargate an hour; each retrain ~$0.10;
SQS, EventBridge and the SSM parameters effectively free; the EventBridge connection's secret
~$0.40/month (persistent). Everything hourly is in 35-apps, destroyed nightly.

### Phase 7 – disaster recovery

```
us-east-1 (primary)                                 us-west-2 (DR, pilot light)
  S3 datasets / artefacts / scored ---- CRR ---->     replica buckets (SSE-KMS re-encrypted)
  ECR fs/* --------------------- replication ---->    replica repositories (same digests)
  Terraform state fs-tfstate-...                      fs-tfstate-...-us-west-2
  registry: fs-fraud-detection/9   -- re-register --> fs-fraud-detection/1 (from replicated files)
  network, roles (always)                             network 10.41.0.0/16, roles *-us-west-2 (always)
  NAT, MSK, apps, endpoint (hourly)                   NAT, MSK, apps, endpoint - built only in a disaster
                                                      archive replay -> DR Kafka -> DR consumer
```

- **Pilot light.** The cheap, persistent pieces exist in us-west-2 all the time (replicas,
  images, network, roles, the registry entry, a state bucket); the hourly ones are built only in
  a drill or a disaster, with one workflow run: `region=us-west-2`, `stack=all`.
- **One stack, two regions.** Every region-aware stack is the same code run per region
  (`scripts/tf-region.sh`): that region's own state bucket (`-backend-config`), per-region
  settings in variable maps, a region suffix on IAM role names outside the primary. A DR
  instance never reads state from us-east-1. The refactor was proven by "No changes" plans
  for every stack against the running primary.
- **Data across.** S3 Cross-Region Replication for datasets, artefacts and the scored archive -
  including SageMaker's SSE-KMS outputs, re-encrypted with the DR region's key; deletes are not
  replicated. Objects from before replication were backfilled with S3 Batch Replication and
  checked by counting both sides. ECR replication keeps image digests identical.
- **The model across.** A model package belongs to one region, so the last known-good run is
  re-registered in the us-west-2 registry from its replicated files only, and pinned in git
  (`40-serving/us-west-2.tfvars`).
- **Kafka is not replicated.** The archive is the system of record: a one-off ECS task replays
  a window of it into the DR cluster (producer replay - new offsets, de-duplicated downstream).
- Runbook, targets, accepted gaps and the failback runbook: [docs/DR.md](docs/DR.md).

**Drilled 16 Dec 2026** (primary apps stopped at T0 to simulate losing the region):

| Check | Result |
|---|---|
| Region-aware stacks vs running primary | **No changes** for all hourly stacks (twice) |
| RPO | Newest us-east-1 archive file (the consumer's final flush, 33 s after T0) already in us-west-2: **no archived data lost** |
| DR build | One workflow run, 44 min 53 s; DR model Approved, verified serving, recorded as champion |
| **RTO** (T0 to first transaction scored in DR) | **46 min 56 s** against a 45-minute target – MSK creation dominates |
| Replay of the last full hour | 60 files, 72,631 transactions, 0 duplicates → **72,631 / 72,631 re-scored** in us-west-2 (by transaction ID) |
| Teardown | Both regions in one run; nothing billed by the hour left in either |

#### What the tests taught

- **"Complete, 0 failed" is not proof.** The first backfill copied 26 of 112 artefacts: replication
  skips SSE-KMS objects unless the rule includes them, and every SageMaker output is SSE-KMS.
  Counting both sides found it.
- **Refactor the primary with zero changes.** The DR code was merged only after its plans showed
  "No changes" against the live primary – which needed the stack up, because a plan against
  nothing proves nothing.
- **Recovery mustn't depend on the failed region** – not its state bucket, not its STS endpoint,
  not its registry. And `configure-aws-credentials` silently overwrites `AWS_REGION`.
- **A check can race the autoscaler.** The post-deploy `verify` found the endpoint `Updating`
  (scaling 2 → 3) and refused; a re-run passed.
- **The RTO is a build time.** Missed by ~2 minutes; options with their costs are in DR.md
  (parallel applies, no approval click, a warm MSK standby at ~$0.61/hour).

**Cost:** persistent DR pieces well under $1/month (replica storage, image copies, an idle VPC);
a drill ~$5 for the DR region while it runs, torn down by the same nightly teardown, which now
covers both regions.

### Add-on – explainability (SHAP)

```
model file (local or S3) ---+
                            +--> TreeSHAP (XGBoost pred_contribs) --> additivity check
dataset test days  or       |       |
scored archive hours -------+       +--> 9 reasons --> top 3 per alert   (alerts.jsonl)
  (stored features, real decisions)             +--> mean |SHAP|, all rows vs alerts (importance.md)
```

- **Exact and checked.** SHAP values come from the TreeSHAP built into XGBoost
  (`pred_contribs`): no extra library, milliseconds per batch. Every row's values must add up to
  the model's own output or nothing is reported.
- **Reasons, not columns.** Correlated features are added up into 9 reasons (`amount` =
  amount + log_amount, `burst_of_purchases` = the three velocity counts, ...). SHAP is additive,
  so grouping loses nothing. Reason codes list only pushes **towards** fraud, with the feature
  values behind them; missing values are shown as missing, because "no history yet" is
  information to the model.
- **The right model, proven.** From the archive, every score is recomputed from the stored
  features and must match the score the endpoint returned (worst gap seen: 0.0000006). A window
  holding two model versions must be narrowed to one. `--rescore` asks a what-if instead: how
  another model would have decided on the same archived features.
- **Offline, $0.** Nothing runs on the live path; the images workflow ignores
  `src/fraudstream/explain/`, so changes to it don't rebuild images or start a pipeline run.

**What it showed on the real drift episodes** (prices doubled; same model v2 unless noted):

| Window | Alerts | Alerts citing `spend_vs_usual` | Reading |
|---|---|---|---|
| 28 Nov, hour before the switch | 0.65% of 24,168 | 8% | baseline |
| 28 Nov, hour of the switch | **0.99%** of 35,659 | 22% | short alert spike |
| 28 Nov, first full drifted hour | 0.72% of 36,269 | **39%** | rate back to normal, reasons not |
| 7 Dec, drifted hour (drift from the start) | 0.69% of 71,215 | – | no spike, no shift |
| 7 Dec, same hour, retrained v9 (`--rescore`) | 402 vs v2's 490 | – | fewer alerts, different reasons |

#### What the tests taught

- **Data drift is not the same as harm.** The input alarm (amount PSI 0.39) fired both times, but
  v2's decisions moved only briefly on 28 Nov and not at all on 7 Dec.
- **The same drift can matter or not, depending on the model's state.** On 28 Nov cards had an
  hour of old-price history, so doubled prices looked like customers spending far more than usual:
  alerts citing `spend_vs_usual` rose five-fold. On 7 Dec histories were built at doubled prices
  from the start, so the ratio stayed normal.
- **A recovered alert rate can hide a changed model.** The rate returned to normal within an hour
  while the reasons behind the alerts stayed shifted. Counting reason codes showed it; the average
  importance moved only 2 points.
- **SHAP found a skew inside a model.** The retrained v9, trained on one live session, leans
  three times more on `card_history` than v2 – partly how long the session had been running,
  not the customer. Training on longer history, or rebuilding card histories from the event
  log, removes it.
- **Gain is not importance for decisions.** For the Phase 1 baseline, training gain gives
  `shop_type` 44%; SHAP on its test-day alerts gives it about 20%, and gives `time_of_day` 20%
  against 4% of the gain.

**Cost:** $0 – local files, or a few S3 reads of the archive.

## Repository layout

```
terraform/
  bootstrap/           applied by hand once: state buckets (primary + DR region) + GitHub OIDC
                       roles (see its README)
  modules/
    cost-guardrails/   budgets, alerts, anomaly detection
    s3-bucket/         one data bucket with the baseline settings
    ecs-service/       one app on Fargate: digest-pinned image, read-only root, circuit breaker,
                       optional non-essential sidecars
  stacks/              one state file per stack, applied in numeric order
    00-account/        P  budgets + ops-alerts SNS topic (customer-managed KMS key)
    05-registry/       P  ECR repositories (simulator, consumer, pipeline), replicated to us-west-2
    10-network/        P  VPC over 3 AZs: public/app/data subnets, S3 endpoint, flow logs, security groups
    15-nat/            E  NAT gateway per AZ + default routes for the app subnets
    18-data/           P  S3: datasets, artefacts, scored archive, endpoint data capture;
                          DR replicas + cross-region replication (incl. SSE-KMS objects)
    19-ml/             P  IAM roles (endpoint, ECS tasks, pipeline, drift + retrain checks),
                          model registry group, approval -> GitHub promotion trigger,
                          /fs/model/champion
    20-observability/  P  Managed Prometheus + Managed Grafana workspaces, alert rules (prometheus/
                          rules.yml + promtool tests), Alertmanager -> SNS, Grafana service account
    25-dashboards/     P  Grafana data sources and dashboards (dashboards/*.json)
    30-streaming/      E  MSK (3 x m7g.large, KRaft, IAM auth, TLS) + ECS cluster
    35-apps/           E  simulator + consumer services, metrics collector sidecar,
                          MSK consumer-lag alarm, drift switch, hourly drift check + alarm,
                          retrain request queue + 15-minute retrain check
    40-serving/        E  endpoint fs-fraud: current + last-known-good model, canary deployment,
                          rollback alarms, auto scaling (2-4), data capture
.github/workflows/
  terraform-ci.yml       fmt, validate, tflint, Checkov, promtool rule tests -> single "ci-passed" check
  python-ci.yml          ruff + pytest -> single "python-ci-passed" check
  images.yml             build, smoke-test and Trivy-scan images (apps ARM64, pipeline x86); push to ECR on main
  training-pipeline.yml  upsert and run the SageMaker training pipeline; by hand with overrides
  terraform-deploy.yml   plan on PR (comment), approval-gated apply on main, one-click rebuild;
                         region input for a DR build (us-west-2: the DR-capable stacks)
  terraform-destroy.yml  nightly teardown of ephemeral stacks in both regions + SageMaker sweep + verify
                         (a late scheduled run stands down if a session is in progress)
  promote-model.yml      an approved model version -> promotion PR with the gate's evidence
docker/                container images (simulator, consumer, pipeline steps)
docs/security.md       image scanning policy, accepted risk, hardening backlog
docs/DR.md             disaster recovery: targets, runbook, accepted gaps, drill results, failback
docs/images/           dashboard screenshots used in this README
scripts/
  setup-github.sh      repo variables, secret, environments, branch protection
  tf-region.sh         run a stack in a region: that region's state bucket, settings and init folder
  dr/register_dr_model.py  register the last known-good model in the DR registry (replicated files only)
  dr/run_replay.sh     replay an archive window into the DR cluster (one-off ECS task)
  data/make_dataset.py generate a dataset version -> data/ and s3://fs-datasets-.../
  train/train_baseline.py  train + evaluate the baseline model -> models/<run-id>/
  train/package_model.py   model card + SageMaker model.tar.gz -> s3://fs-artefacts-.../
  serve/register_model.py  register a published run in the model registry
  serve/check_endpoint.py  endpoint vs local scores (training-serving parity)
  serve/register_broken_model.py  a deliberately broken model for the rollback test
  ops/check_scoring.py     scored archive: lost or duplicated transactions, latency
  ops/load_test.py         real test-day traffic at a fixed rate, to prove auto scaling
  ops/check_teardown.py    after a teardown: proves nothing billed by the hour is left (--region)
  ops/backfill_replication.sh  copy pre-existing objects to the DR region; verify by counting
src/fraudstream/       the Python package (pip install -e ".[dev,train,stream]")
  generator/           synthetic cardholders, shops, transactions and fraud, from one seed
  features/            FeatureBuilder: the one place features are calculated
  simulator/           streams synthetic transactions into Kafka (python -m fraudstream.simulator);
                       replay.py plays the scored archive back into Kafka (DR)
  consumer/            scores the stream with the deployed model (python -m fraudstream.consumer);
                       metrics.py = its Prometheus metrics
  msk.py               MSK connection settings (IAM auth) and topic set-up
  registry.py          model package requests for the SageMaker model registry
  endpoint.py          endpoint request/reply format (CSV) and parity comparison
  storage.py           immutable dataset versions: Parquet + manifest, local and S3
  training/            time split, XGBoost training, evaluation at an alert budget
  pipeline/            pipeline steps, gate, definition and launcher (python -m fraudstream.pipeline)
  monitoring/          drift baselines, PSI and the hourly check (python -m fraudstream.monitoring)
  feedback/            live session + chargebacks -> labelled dataset live/vN
                       (python -m fraudstream.feedback)
  retrain/             retrain requests -> readiness -> build + start the pipeline
                       (python -m fraudstream.retrain)
  explain/             SHAP reason codes and importance, offline from a dataset or the archive
                       (python -m fraudstream.explain)
  promotion.py         promote / check / verify / pr-body for a model version, records the champion
                       (python -m fraudstream.promotion)
  deploy_guard.py      refuses plans that would replace the endpoint or MSK
tests/                 pytest: generator, features, leakage, skew, reproducibility, registry,
                       endpoint format, consumer (scoring, checkpoint order, hand-overs), audit,
                       pipeline definition and gate, promotion, plan guard, consumer metrics,
                       teardown check, drift switch, chargebacks, PSI and drift check,
                       training-set builder, retrain readiness and replay, DR model registration,
                       archive replay
pyproject.toml         package definition, dependencies, pytest and ruff settings
```

**P** = persistent (kept by the nightly teardown). **E** = ephemeral: billed by the hour,
destroyed every night at 01:47 UTC and rebuilt with one run of Terraform Deploy (stack = all).
Ephemeral stacks are listed in `EPHEMERAL_STACKS` in `terraform-destroy.yml`.

## Account

Runs in its own AWS Organizations member account (`fraudstream-dev`, non-production OU),
so the account's bill *is* the project's cost and its blast radius is contained. Every
provider block sets `allowed_account_ids`, so Terraform refuses to run against any other
account.

## Getting started

First-time setup: `terraform/bootstrap/README.md`.
Day to day: `source ./aws-login.sh` (local, gitignored) for AWS access in your terminal.
