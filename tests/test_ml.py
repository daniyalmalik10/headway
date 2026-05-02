from headway.ml.dataset import build_dataset
from headway.ml.model import DelayModel, backtest

from .conftest import sim_events


def test_dataset_has_no_lookahead_and_model_beats_baselines(tmp_path):
    events = sim_events(days=4, interval=30)
    df, stats = build_dataset(iter(events), sample_every_s=120)
    assert stats.samples_labelled > 1000
    # The label time (scheduled + delay) is always after the moment of prediction.
    assert (df["horizon_s"] >= 300).all() and (df["horizon_s"] <= 1800).all()
    model, card = backtest(df, "synthetic", rounds=80)
    o = card["overall"]
    assert o["mae_model_s"] < o["mae_persistence_s"]
    assert o["mae_model_s"] < o["mae_vbb_s"]
    assert 0.5 < o["coverage_p10_p90"] <= 1.0
    assert set(card["test_dates"]).isdisjoint(card["train_dates"])
    model.save(tmp_path)
    again = DelayModel.load(tmp_path)
    assert (again.predict(df.head(50)) == model.predict(df.head(50))).all()
