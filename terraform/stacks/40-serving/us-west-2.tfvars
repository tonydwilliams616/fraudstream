# -----------------------------------------------------------------------------
# 40-serving/us-west-2.tfvars - the model the DR instance serves (Phase 7).
#
# A model package belongs to one region's registry, so the DR region can't use
# the us-east-1 ARNs in model.auto.tfvars. The last known-good model is
# re-registered in the us-west-2 registry from its replicated artefact
# (scripts/dr/register_dr_model.py), and pinned here - the same GitOps rule as
# the primary region: which model runs is a reviewed line in git.
# scripts/tf-region.sh loads this file (after model.auto.tfvars, so it wins)
# whenever 40-serving runs in us-west-2. No previous version: DR starts fresh.
#
# Version 1 in us-west-2 = version 9 in us-east-1 (run 3of8k0a200sb).
# -----------------------------------------------------------------------------
model_package_arn          = "arn:aws:sagemaker:us-west-2:831547420318:model-package/fs-fraud-detection/1"
previous_model_package_arn = ""
