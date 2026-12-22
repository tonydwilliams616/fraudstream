"""fraudstream.explain.reasons - SHAP values, reason codes and global importance.

What:
  contributions(booster, features) -> one SHAP value per feature per row, plus
      the base value, from XGBoost's built-in TreeSHAP. Raises
      FaithfulnessError unless every row adds up to the model's own output.
  group(contribs)    -> the same values added up into REASON_GROUPS
  reason_codes(...)  -> for one row, the top reasons that pushed it TOWARDS
      fraud, each with its push and the feature values behind it
  global_importance(grouped) -> mean |SHAP| per reason over many rows

Concepts:
  - SHAP VALUE: a feature's fair share of how far this row's score moved away
      from the model's average (the base value). Shares come from Shapley
      values in game theory - fair credit among the players of a team.
  - ADDITIVE: base value + all SHAP values = the model's raw output, exactly.
      That's what makes an explanation faithful, and it's checked on every
      call - an explanation that doesn't add up is never reported.
  - LOG-ODDS: XGBoost's trees add up a raw "margin"; the sigmoid at the end
      turns it into the 0-1 score. SHAP values are in log-odds, so they add
      up before the sigmoid, not after it.
  - TREESHAP: exact Shapley values for tree models by walking each tree once,
      instead of trying every combination of features (2^14 here). Built into
      XGBoost as predict(pred_contribs=True): milliseconds, no extra library.
  - The base value is NOT the fraud rate: training counts each fraud row about
      199 times (scale_pos_weight), so the model's "average transaction" sits
      in a re-weighted world. Our scores rank transactions against a chosen
      threshold; they are not calibrated probabilities.
  - MISSING VALUES carry information: XGBoost sends them down a learned default
      branch, so "no history yet" can push a score up. Reason codes show them
      as missing rather than hiding them.

Why groups: correlated features (amount and log_amount say the same thing)
  share credit in ways that look arbitrary, and analysts want reasons, not
  column names. Because SHAP is additive, a group's value is simply the sum of
  its members' values - grouping loses nothing.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from fraudstream.features import FEATURE_COLUMNS

BASE_VALUE = "base_value"  # the column holding each row's starting point (bias)
ADDITIVITY_TOLERANCE = 1e-3  # log-odds; TreeSHAP sums in float32

# Reason -> the features it adds up. Every feature belongs to exactly one reason.
REASON_GROUPS: dict[str, tuple[str, ...]] = {
    "amount": ("amount", "log_amount"),  # the same price, squeezed or not
    "spend_vs_usual": ("amount_vs_card_mean",),
    "burst_of_purchases": ("txn_count_10m", "txn_count_1h", "secs_since_last_txn"),
    "shop_type": ("category_code", "merchant_risk"),  # risk is set per kind of shop
    "time_of_day": ("hour_of_day", "is_night"),
    "online": ("is_online",),
    "distance_from_home": ("distance_from_home_km",),
    "new_shop": ("is_new_merchant",),
    "card_history": ("card_txn_count",),
}


class FaithfulnessError(Exception):
    """The SHAP values don't add up to the model's output - never report them."""


def contributions(booster, features: pd.DataFrame) -> pd.DataFrame:
    """SHAP values (log-odds) for each row: one column per feature, plus base_value.

    booster:  a trained xgboost.Booster (e.g. loaded from a run's model.json)
    features: a table with the FEATURE_COLUMNS (other columns are ignored);
              missing values as NaN
    """
    import xgboost as xgb  # training extra only: the app images don't carry it

    matrix = xgb.DMatrix(features[FEATURE_COLUMNS].astype(float), missing=np.nan)
    values = booster.predict(matrix, pred_contribs=True)  # n x (features + bias)
    margin = booster.predict(matrix, output_margin=True)
    check_additive(values, margin)
    return pd.DataFrame(values, columns=[*FEATURE_COLUMNS, BASE_VALUE], index=features.index)


def check_additive(values: np.ndarray, margin: np.ndarray) -> None:
    """Raise FaithfulnessError unless every row's values add up to its margin."""
    gap = np.abs(values.sum(axis=1) - margin)
    if gap.size and gap.max() > ADDITIVITY_TOLERANCE:
        worst = int(gap.argmax())
        raise FaithfulnessError(
            f"row {worst}: SHAP values sum to {values[worst].sum():.4f} "
            f"but the model's output is {margin[worst]:.4f}"
        )


def group(contribs: pd.DataFrame) -> pd.DataFrame:
    """Add each row's SHAP values up into REASON_GROUPS (base_value kept as it is)."""
    grouped = pd.DataFrame(
        {reason: contribs[list(cols)].sum(axis=1) for reason, cols in REASON_GROUPS.items()},
        index=contribs.index,
    )
    grouped[BASE_VALUE] = contribs[BASE_VALUE]
    return grouped


def reason_codes(grouped_row: pd.Series, features_row: pd.Series, top_k: int = 3) -> list[dict]:
    """The top_k reasons that pushed this row TOWARDS fraud, biggest push first.

    Only positive pushes count: a decline is explained by what counted against
    the transaction, not by what counted for it. Each reason carries its push
    (log-odds) and the feature values behind it (None where missing).
    """
    pushes = grouped_row.drop(BASE_VALUE)
    top = pushes[pushes > 0].sort_values(ascending=False).head(top_k)
    return [
        {
            "reason": reason,
            "push": round(float(push), 3),
            "evidence": {f: _plain(features_row[f]) for f in REASON_GROUPS[reason]},
        }
        for reason, push in top.items()
    ]


def global_importance(grouped: pd.DataFrame) -> pd.DataFrame:
    """Mean |SHAP| per reason over the rows given, biggest first, with each one's share.

    Absolute values, because pushes up and down would otherwise cancel out and
    a reason that matters a lot in both directions would look unimportant.
    """
    mean_abs = grouped.drop(columns=BASE_VALUE).abs().mean()
    total = mean_abs.sum() or 1.0
    table = pd.DataFrame({"mean_abs_shap": mean_abs, "share": mean_abs / total})
    return table.sort_values("mean_abs_shap", ascending=False)


def _plain(value):
    """A feature value as plain JSON: None for missing, int for whole numbers."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    value = float(value)
    return int(value) if value.is_integer() else round(value, 3)
