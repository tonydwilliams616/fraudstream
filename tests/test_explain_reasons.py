"""tests/test_explain_reasons.py - checks the SHAP reasons engine.

What: every feature belongs to exactly one reason; grouping keeps each row's
      total; reason codes list only pushes towards fraud, biggest first, with
      missing values shown as None; global importance uses absolute values;
      values that don't add up are refused. With a real (tiny) XGBoost model:
      the SHAP values add up to the model's output, the sigmoid of that output
      is the model's score, and the clue the data was built around comes out
      as the most important reason.
Why:  an explanation is only worth showing if it is faithful to the model and
      points at the right clue. A reason code that names the wrong feature
      sends an analyst - or a customer complaint - in the wrong direction.
"""

import numpy as np
import pandas as pd
import pytest

from fraudstream.explain.reasons import (
    BASE_VALUE,
    REASON_GROUPS,
    FaithfulnessError,
    check_additive,
    contributions,
    global_importance,
    group,
    reason_codes,
)
from fraudstream.features import FEATURE_COLUMNS


def contribs_row(**values):
    """One row of SHAP values: 0 for every feature unless given, base value -1."""
    row = {f: 0.0 for f in FEATURE_COLUMNS} | values
    row[BASE_VALUE] = -1.0
    return pd.DataFrame([row])


def features_row(**values):
    row = {f: 1.0 for f in FEATURE_COLUMNS} | values
    return pd.Series(row)


def test_every_feature_is_in_exactly_one_reason():
    members = [f for cols in REASON_GROUPS.values() for f in cols]
    assert sorted(members) == sorted(FEATURE_COLUMNS)
    assert len(members) == len(set(members))


def test_grouping_adds_members_and_keeps_the_row_total():
    c = contribs_row(amount=0.4, log_amount=0.6, txn_count_10m=2.0, hour_of_day=-0.3)
    g = group(c)
    assert g.loc[0, "amount"] == pytest.approx(1.0)
    assert g.loc[0, "burst_of_purchases"] == pytest.approx(2.0)
    assert g.loc[0, "time_of_day"] == pytest.approx(-0.3)
    assert g.sum(axis=1)[0] == pytest.approx(c.sum(axis=1)[0])  # nothing lost


def test_reason_codes_are_positive_pushes_biggest_first():
    c = contribs_row(
        txn_count_10m=2.6, amount_vs_card_mean=3.1, is_new_merchant=1.4, hour_of_day=-0.35
    )
    reasons = reason_codes(group(c).iloc[0], features_row(amount_vs_card_mean=8.1), top_k=3)
    assert [r["reason"] for r in reasons] == ["spend_vs_usual", "burst_of_purchases", "new_shop"]
    assert reasons[0]["push"] == pytest.approx(3.1)
    assert reasons[0]["evidence"] == {"amount_vs_card_mean": 8.1}
    assert all(r["reason"] != "time_of_day" for r in reasons)  # pushed DOWN, so not a reason


def test_reason_codes_show_missing_values_as_none():
    c = contribs_row(amount_vs_card_mean=1.2)
    reasons = reason_codes(group(c).iloc[0], features_row(amount_vs_card_mean=np.nan))
    assert reasons == [
        {"reason": "spend_vs_usual", "push": 1.2, "evidence": {"amount_vs_card_mean": None}}
    ]


def test_a_row_with_no_push_towards_fraud_has_no_reasons():
    c = contribs_row(amount=-0.5, is_online=-0.2)
    assert reason_codes(group(c).iloc[0], features_row()) == []


def test_global_importance_uses_absolute_values():
    rows = pd.concat([contribs_row(is_online=2.0), contribs_row(is_online=-2.0, amount=1.0)])
    table = global_importance(group(rows.reset_index(drop=True)))
    assert table.index[0] == "online"  # +2 and -2 would cancel without abs
    assert table.loc["online", "mean_abs_shap"] == pytest.approx(2.0)
    assert table["share"].sum() == pytest.approx(1.0)


def test_values_that_dont_add_up_are_refused():
    values = np.array([[0.5, 0.5, -1.0], [1.0, 1.0, -1.0]])
    check_additive(values, np.array([0.0, 1.0]))  # both rows add up: fine
    with pytest.raises(FaithfulnessError, match="row 1"):
        check_additive(values, np.array([0.0, 3.0]))


# --- with a real XGBoost model -------------------------------------------------


@pytest.fixture(scope="module")
def tiny_model():
    """A small model on made-up rows where fraud depends almost only on txn_count_10m."""
    xgb = pytest.importorskip("xgboost")  # installed with the train extra (CI, your Mac)
    rng = np.random.default_rng(7)
    n = 3000
    x = pd.DataFrame({f: rng.normal(size=n) for f in FEATURE_COLUMNS})
    x.loc[rng.random(n) < 0.2, "amount_vs_card_mean"] = np.nan  # some cards have no history
    y = (x["txn_count_10m"] + 0.1 * rng.normal(size=n) > 1.5).astype(int)
    booster = xgb.train(
        {"objective": "binary:logistic", "max_depth": 3, "eta": 0.3, "seed": 7},
        xgb.DMatrix(x, label=y, missing=np.nan),
        num_boost_round=30,
    )
    return booster, x, xgb


def test_shap_values_add_up_to_the_model_score(tiny_model):
    booster, x, xgb = tiny_model
    c = contributions(booster, x.head(200))
    assert list(c.columns) == [*FEATURE_COLUMNS, BASE_VALUE]
    margin = c.sum(axis=1).to_numpy()
    score = booster.predict(xgb.DMatrix(x.head(200), missing=np.nan))
    np.testing.assert_allclose(1 / (1 + np.exp(-margin)), score, atol=1e-4)  # sigmoid
    assert c[BASE_VALUE].nunique() == 1  # every row starts from the same place


def test_the_planted_clue_is_the_top_reason(tiny_model):
    booster, x, _ = tiny_model
    table = global_importance(group(contributions(booster, x)))
    assert table.index[0] == "burst_of_purchases"
    assert table.iloc[0]["share"] > 0.5
