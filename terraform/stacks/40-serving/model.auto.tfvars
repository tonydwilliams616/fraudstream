# -----------------------------------------------------------------------------
# 40-serving/model.auto.tfvars - THE model in production.
#
# Promoting a model = a PR that changes this file, made with
#   python -m fraudstream.promotion promote --version <N>
# which refuses any version that isn't Approved in the registry. The PR's
# plan shows exactly what changes; merging + approving the deploy rolls it
# out (blue/green). Rolling back = reverting the commit. The nightly rebuild
# always restores this version.
# previous_model_package_arn is the last-known-good version: it stays
# deployed (model + endpoint config, no instances) so that a canary which
# rolls back has a config to return to. promote moves the served version
# here; the one before that is deleted.
#
# Version 9: 3of8k0a200sb: test PR-AUC 0.6975, recall 0.7374 at 111.2 alerts/day
# Run 3of8k0a200sb, commit b2bed649c6dd, dataset live/v2, XGBoost 3.0.5.
# Status Approved (06 Dec 2026): live/v2 retrain after amount_inflation drift: PR-AUC 0.698 vs 0.605, recall 0.737 vs 0.616 at about 111 alerts/day; gate passed
# -----------------------------------------------------------------------------
model_package_arn          = "arn:aws:sagemaker:us-east-1:831547420318:model-package/fs-fraud-detection/9"
previous_model_package_arn = "arn:aws:sagemaker:us-east-1:831547420318:model-package/fs-fraud-detection/2"
