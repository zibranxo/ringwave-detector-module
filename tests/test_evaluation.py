import numpy as np
import pytest

from ringwave_deepfake.evaluation.metrics import (
    compute_eer,
    compute_far_frr,
    compute_min_dcf,
    compute_roc_auc,
    evaluate_cascade,
    evaluate_disaggregated,
)


def test_compute_eer_perfect_separation():
    y_true = [0, 0, 0, 1, 1, 1]
    y_score = [0.01, 0.05, 0.1, 0.9, 0.95, 0.99]
    res = compute_eer(y_true, y_score)
    assert res.eer == pytest.approx(0.0, abs=1e-6)
    assert compute_roc_auc(y_true, y_score) == pytest.approx(1.0, abs=1e-6)


def test_compute_eer_overlapping_distributions():
    rng = np.random.default_rng(0)
    genuine = rng.normal(loc=0.2, scale=0.2, size=2000)
    fake = rng.normal(loc=0.8, scale=0.2, size=2000)
    y_true = np.r_[np.zeros(2000), np.ones(2000)]
    y_score = np.r_[genuine, fake]

    res = compute_eer(y_true, y_score)
    # Theoretical overlap for N(0.2, 0.2) vs N(0.8, 0.2) is Phi(-1.5) ≈ 0.0668
    assert res.eer == pytest.approx(0.0668, abs=0.015)
    assert res.far_at_eer == pytest.approx(res.frr_at_eer, abs=0.01)

    far, frr = compute_far_frr(y_true, y_score, res.threshold)
    assert abs(far - frr) < 0.02

    min_dcf, _ = compute_min_dcf(y_true, y_score)
    assert 0.0 <= min_dcf <= 1.0


def test_evaluate_cascade_tracks_stage1_misses_and_routing():
    rng = np.random.default_rng(42)
    n_gen, n_fake = 900, 100
    y_true = np.r_[np.zeros(n_gen, dtype=int), np.ones(n_fake, dtype=int)]

    # Stage 1: high recall (almost all fakes >= 0.05), low FPR (~7%)
    s1_gen = rng.uniform(0.0, 0.053, size=n_gen)
    s1_fake = rng.uniform(0.04, 0.95, size=n_fake)
    s1 = np.r_[s1_gen, s1_fake]

    # Stage 2: strong verifier
    s2_gen = np.clip(rng.normal(0.1, 0.08, size=n_gen), 0.0, 1.0)
    s2_fake = np.clip(rng.normal(0.9, 0.08, size=n_fake), 0.0, 1.0)
    s2 = np.r_[s2_gen, s2_fake]

    report = evaluate_cascade(y_true, s1, s2, tau1=0.05, tau2=0.5)
    assert 0.05 < report.stage1_flag_rate < 0.25
    assert report.stage1_recall > 0.85
    assert report.missed_by_stage1_rate == pytest.approx(1.0 - report.stage1_recall)
    assert report.cascade.eer >= 0.0
    assert report.stage2.auc > 0.99


def test_evaluate_disaggregated_slices():
    records = [
        {"y_true": 0, "stage1_score": 0.01, "stage2_score": 0.02, "language": "hi", "condition": "telephony", "generator": "none"},
        {"y_true": 1, "stage1_score": 0.40, "stage2_score": 0.92, "language": "hi", "condition": "telephony", "generator": "xtts"},
        {"y_true": 0, "stage1_score": 0.02, "stage2_score": 0.05, "language": "en", "condition": "clean", "generator": "none"},
        {"y_true": 1, "stage1_score": 0.50, "stage2_score": 0.88, "language": "en", "condition": "clean", "generator": "parler"},
        {"y_true": 1, "stage1_score": 0.30, "stage2_score": 0.70, "language": "ta", "condition": "clean", "generator": "xtts"},
    ]
    out = evaluate_disaggregated(records, tau1=0.05, tau2=0.5)
    assert "overall" in out
    assert out["language=ta|condition=clean|generator=xtts"]["skipped"] is True
