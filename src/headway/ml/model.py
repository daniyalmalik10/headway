"""Quantile LightGBM delay model, its training, and its backtest scorecard.

Three boosters predict the 10th, 50th and 90th percentile of the actual delay
at a stop 5 to 30 minutes ahead. The p50 is scored by MAE against two
opponents on exactly the same samples:

- vbb:          VBB's own published prediction at that moment
- persistence:  "the delay stays what it is now", the naive baseline

and the p10-p90 band is scored by coverage (ideal: 80%).

The split is by service date: the model never sees a day it is tested on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from headway.ml.features import CATEGORICAL_FEATURES, FEATURES, samples_for_trip

QUANTILES = (0.1, 0.5, 0.9)
HORIZON_BUCKETS = [(300, 600, "5-10 min"), (600, 1200, "10-20 min"), (1200, 1801, "20-30 min")]
PARAMS = {
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 50,
    "feature_fraction": 0.9,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "verbose": -1,
    "seed": 7,
    "deterministic": True,
    "num_threads": 2,
}


def _frame(df: pd.DataFrame, categories: dict[str, list[str]]) -> pd.DataFrame:
    X = df[FEATURES].copy()
    for c in CATEGORICAL_FEATURES:
        X[c] = pd.Categorical(X[c], categories=categories[c])
    for c in FEATURES:
        if c not in CATEGORICAL_FEATURES:
            X[c] = pd.to_numeric(X[c], errors="coerce").astype("float64")
    return X


@dataclass
class DelayModel:
    boosters: dict[float, lgb.Booster]
    categories: dict[str, list[str]]
    meta: dict[str, Any]

    # ------------------------------------------------------------ train/save
    @classmethod
    def train(cls, df: pd.DataFrame, rounds: int = 300) -> DelayModel:
        categories = {c: sorted(df[c].astype(str).unique().tolist()) for c in CATEGORICAL_FEATURES}
        X = _frame(df, categories)
        y = df["actual_delay"].astype(float)
        boosters = {}
        for q in QUANTILES:
            ds = lgb.Dataset(X, y, categorical_feature=CATEGORICAL_FEATURES, free_raw_data=False)
            boosters[q] = lgb.train({**PARAMS, "objective": "quantile", "alpha": q}, ds, rounds)
        meta = {
            "features": FEATURES,
            "quantiles": list(QUANTILES),
            "rows": len(df),
            "rounds": rounds,
        }
        return cls(boosters, categories, meta)

    def save(self, model_dir: Path) -> None:
        model_dir.mkdir(parents=True, exist_ok=True)
        for q, b in self.boosters.items():
            b.save_model(str(model_dir / f"q{int(q * 100):02d}.txt"))
        (model_dir / "meta.json").write_text(
            json.dumps({**self.meta, "categories": self.categories}, indent=2)
        )

    @classmethod
    def load(cls, model_dir: Path) -> DelayModel:
        meta = json.loads((model_dir / "meta.json").read_text())
        boosters = {
            q: lgb.Booster(model_file=str(model_dir / f"q{int(q * 100):02d}.txt"))
            for q in meta["quantiles"]
        }
        return cls(boosters, meta.pop("categories"), meta)

    # --------------------------------------------------------------- predict
    def predict(self, df: pd.DataFrame) -> np.ndarray:
        """Returns an (n, 3) array of p10, p50, p90, sorted to avoid crossing."""
        X = _frame(df, self.categories)
        preds = np.column_stack([self.boosters[q].predict(X) for q in QUANTILES])
        return np.sort(preds, axis=1)

    def predict_live(self, pipeline: Any, trips: set[tuple[str, str]]) -> list[tuple[Any, ...]]:
        now = pipeline.engine.watermark
        samples = [s for k in sorted(trips) for s in samples_for_trip(pipeline, k, now)]
        if not samples:
            return []
        df = pd.DataFrame([s.features for s in samples])
        p = self.predict(df)
        return [
            (
                s.trip_id,
                s.start_date,
                s.stop_sequence,
                s.stop_id,
                s.made_feed_ts,
                int(s.features["horizon_s"] or 0),
                s.features["vbb_delay"],
                round(p[i, 0]),
                round(p[i, 1]),
                round(p[i, 2]),
            )
            for i, s in enumerate(samples)
        ]


# ---------------------------------------------------------------- backtest


def split_by_date(
    df: pd.DataFrame, test_fraction: float = 0.25
) -> tuple[pd.DataFrame, pd.DataFrame]:
    dates = sorted(df["start_date"].unique())
    if len(dates) < 2:
        raise ValueError("need at least 2 service dates for a time-based split")
    n_test = max(1, round(len(dates) * test_fraction))
    test_dates = set(dates[-n_test:])
    return df[~df["start_date"].isin(test_dates)], df[df["start_date"].isin(test_dates)]


def _score(g: pd.DataFrame) -> dict[str, Any]:
    y = g["actual_delay"].to_numpy(float)
    mae_model = float(np.mean(np.abs(g["p50"] - y)))
    vbb = g["vbb_delay"].to_numpy(float)
    mae_vbb = float(np.mean(np.abs(vbb - y)))
    mae_persist = float(np.mean(np.abs(g["current_delay"].to_numpy(float) - y)))
    cover = float(np.mean((y >= g["p10"]) & (y <= g["p90"])))
    return {
        "n": len(g),
        "mae_model_s": round(mae_model, 1),
        "mae_vbb_s": round(mae_vbb, 1),
        "mae_persistence_s": round(mae_persist, 1),
        "skill_vs_vbb": round(1 - mae_model / mae_vbb, 3) if mae_vbb > 0 else None,
        "coverage_p10_p90": round(cover, 3),
    }


def backtest(
    df: pd.DataFrame, data_label: str, rounds: int = 300, test_fraction: float = 0.25
) -> tuple[DelayModel, dict[str, Any]]:
    df = df.dropna(subset=["vbb_delay", "current_delay", "actual_delay"]).reset_index(drop=True)
    train, test = split_by_date(df, test_fraction)
    model = DelayModel.train(train, rounds)
    p = model.predict(test)
    test = test.assign(p10=p[:, 0], p50=p[:, 1], p90=p[:, 2])
    test = test.assign(
        horizon=pd.cut(
            test["horizon_s"],
            bins=[b[0] for b in HORIZON_BUCKETS] + [HORIZON_BUCKETS[-1][1]],
            labels=[b[2] for b in HORIZON_BUCKETS],
            right=False,
        )
    )
    rows = []
    for (route, horizon), g in test.groupby(["route_id", "horizon"], observed=True):
        rows.append({"route_id": route, "horizon": str(horizon), **_score(g)})
    by_horizon = [
        {"horizon": str(h), **_score(g)} for h, g in test.groupby("horizon", observed=True)
    ]
    card = {
        "data_label": data_label,
        "train_dates": sorted(train["start_date"].unique().tolist()),
        "test_dates": sorted(test["start_date"].unique().tolist()),
        "overall": _score(test),
        "by_horizon": by_horizon,
        "by_route_horizon": rows,
        "method": (
            "Samples every 60 s of feed time for stops 5-30 min ahead; label = inferred actual "
            "delay; time split by service date; MAE of model p50 vs VBB's published prediction "
            "and persistence on identical samples; coverage of the p10-p90 band (target 0.80)."
        ),
    }
    model.meta["scorecard_overall"] = card["overall"]
    return model, card
