"""fraudstream.explain - says WHY the model gave a transaction its score.

What: reasons.py turns a model and a table of feature rows into SHAP values
      (each feature's share of the score), reason codes for each alert (the
      top reasons that pushed it towards fraud) and a global importance
      ranking (which reasons move scores most across many transactions).
Why:  a score on its own can't be checked, challenged or explained to a
      customer. Fraud analysts need reasons to work an alert quickly, and the
      importance ranking shows what the model relies on - and whether that
      changed after drift.
      run.py (and python -m fraudstream.explain) applies that to a batch: the
      test days of a dataset version or some hours of the scored archive.
Where it runs: offline, from a model file and saved features (the scored
      archive or a dataset version). Nothing here is on the live scoring path,
      so the images workflow ignores this folder.
"""

from fraudstream.explain.reasons import (
    REASON_GROUPS,
    FaithfulnessError,
    contributions,
    global_importance,
    group,
    reason_codes,
)

__all__ = [
    "REASON_GROUPS",
    "FaithfulnessError",
    "contributions",
    "global_importance",
    "group",
    "reason_codes",
]
