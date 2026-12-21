import pytest

from ringwave_deepfake.benchmarks.cost_model import (
    build_report,
    cascade_cost_ratio,
    compute_reduction_pct,
    cost_per_1000_minutes_usd,
    flagged_fraction,
)


def test_flagged_fraction_and_cost_ratio_match_spec():
    # Matches ringwave-deepfake-architecture.md Section 8 worked example
    ff = flagged_fraction(prevalence=0.015, stage1_recall=0.99, stage1_fpr=0.07)
    assert ff == pytest.approx(0.0838, abs=1e-4)

    ratio = cascade_cost_ratio(0.015, 0.99, 0.07, cost2_over_cost1=50.0)
    assert ratio == pytest.approx(5.19, abs=1e-2)

    reduction = compute_reduction_pct(0.015, 0.99, 0.07, cost2_over_cost1=50.0)
    assert 89.0 < reduction < 91.0


def test_shadow_sampling_increases_routed_fraction():
    base = flagged_fraction(0.015, 0.99, 0.07, shadow_sample_rate=0.0)
    with_shadow = flagged_fraction(0.015, 0.99, 0.07, shadow_sample_rate=0.01)
    assert with_shadow == pytest.approx(base + 0.01 * (1.0 - base), abs=1e-6)


def test_cost_model_validation():
    with pytest.raises(ValueError):
        flagged_fraction(-0.1, 0.99, 0.07)
    with pytest.raises(ValueError):
        cascade_cost_ratio(0.01, 0.99, 0.07, cost2_over_cost1=-1.0)


def test_cost_per_1000_minutes_savings():
    res = cost_per_1000_minutes_usd(flagged_rate=0.093)
    assert res["cascade_usd"] < res["always_gpu_usd"]
    assert res["savings_pct"] > 85.0


def test_build_report_structure():
    report = build_report()
    s = report["summary"]
    assert report["status"] == "ANALYTICAL_ESTIMATE_NOT_MEASURED_BENCHMARK"
    assert s["stage1_params"] == 243_313
    assert s["stage2_trainable_params"] == 400_615
    assert s["stage2_over_stage1_macs_ratio"] > 10.0
    assert len(report["sensitivity"]) == 6
