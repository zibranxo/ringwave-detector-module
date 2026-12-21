"""Anti-spoofing & cascade evaluation metrics (EER, FAR, FRR, min-DCF).

Implemented in pure NumPy so evaluation works identically in lightweight CI
environments and on GPU training machines without extra dependencies.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Iterable, Mapping

import numpy as np


@dataclass(frozen=True)
class EERResult:
    eer: float
    threshold: float
    far_at_eer: float
    frr_at_eer: float


@dataclass(frozen=True)
class BinaryMetrics:
    n_samples: int
    n_genuine: int
    n_fake: int
    eer: float
    eer_threshold: float
    auc: float
    min_dcf: float
    min_dcf_threshold: float
    far_at_threshold: float
    frr_at_threshold: float
    recall_at_threshold: float
    precision_at_threshold: float
    f1_at_threshold: float


@dataclass(frozen=True)
class CascadeMetrics:
    tau1: float
    tau2: float
    stage1_flag_rate: float
    stage1_recall: float
    stage1_fpr: float
    missed_by_stage1_rate: float
    stage1: BinaryMetrics
    stage2: BinaryMetrics
    cascade: BinaryMetrics
    cascade_minus_stage2_eer: float


def _validate_binary_inputs(y_true, y_score) -> tuple[np.ndarray, np.ndarray]:
    yt = np.asarray(y_true, dtype=np.int64).ravel()
    ys = np.asarray(y_score, dtype=np.float64).ravel()
    if yt.shape != ys.shape:
        raise ValueError(f"Shape mismatch: y_true {yt.shape} vs y_score {ys.shape}")
    if yt.size == 0:
        raise ValueError("Empty input arrays")
    if not np.all((yt == 0) | (yt == 1)):
        raise ValueError("y_true must contain binary labels {0=genuine, 1=fake}")
    return yt, ys


def _det_curve(yt: np.ndarray, ys: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (far, frr, thresholds) sorted by descending threshold.

    Label convention: 0 = genuine (negative), 1 = fake (positive).
    Predict fake when score >= threshold.
    """
    n_pos = int(np.sum(yt == 1))
    n_neg = int(np.sum(yt == 0))
    if n_pos == 0 or n_neg == 0:
        raise ValueError("Both genuine (0) and fake (1) classes are required")

    order = np.argsort(-ys, kind="mergesort")
    y_sorted = yt[order]
    s_sorted = ys[order]

    # Unique threshold change indices
    distinct = np.where(np.diff(s_sorted) != 0)[0]
    idxs = np.r_[distinct, y_sorted.size - 1]

    tps = np.cumsum(y_sorted == 1)[idxs]
    fps = np.cumsum(y_sorted == 0)[idxs]

    tpr = tps / n_pos
    far = fps / n_neg
    frr = 1.0 - tpr
    thresholds = s_sorted[idxs]

    # Prepend anchor point: predict nothing positive
    far = np.r_[0.0, far]
    frr = np.r_[1.0, frr]
    thresholds = np.r_[thresholds[0] + 1e-12, thresholds]
    return far, frr, thresholds


def compute_eer(y_true, y_score) -> EERResult:
    """Compute Equal Error Rate (where FAR == FRR) via linear interpolation."""
    yt, ys = _validate_binary_inputs(y_true, y_score)
    far, frr, thresholds = _det_curve(yt, ys)

    diff = far - frr
    cross = np.where(diff >= 0)[0]
    if cross.size == 0:
        idx = int(np.argmin(np.abs(diff)))
        return EERResult(float(0.5 * (far[idx] + frr[idx])), float(thresholds[idx]), float(far[idx]), float(frr[idx]))

    i = int(cross[0])
    if i == 0 or diff[i] == 0.0:
        return EERResult(float(0.5 * (far[i] + frr[i])), float(thresholds[i]), float(far[i]), float(frr[i]))

    # Linear interpolation between i-1 (diff < 0) and i (diff >= 0)
    d0, d1 = diff[i - 1], diff[i]
    w = (-d0) / (d1 - d0)
    far_eer = far[i - 1] + w * (far[i] - far[i - 1])
    frr_eer = frr[i - 1] + w * (frr[i] - frr[i - 1])
    thr = thresholds[i - 1] + w * (thresholds[i] - thresholds[i - 1])
    eer = 0.5 * (far_eer + frr_eer)
    return EERResult(float(eer), float(thr), float(far_eer), float(frr_eer))


def compute_far_frr(y_true, y_score, threshold: float) -> tuple[float, float]:
    """Return (FAR, FRR) at a given operating threshold (predict fake >= threshold)."""
    yt, ys = _validate_binary_inputs(y_true, y_score)
    preds = ys >= threshold
    n_neg = int(np.sum(yt == 0))
    n_pos = int(np.sum(yt == 1))
    if n_neg == 0 or n_pos == 0:
        raise ValueError("Both genuine (0) and fake (1) classes are required")
    far = float(np.sum(preds & (yt == 0)) / n_neg)
    frr = float(np.sum((~preds) & (yt == 1)) / n_pos)
    return far, frr


def compute_roc_auc(y_true, y_score) -> float:
    """Compute ROC-AUC using the trapezoidal rule over the DET/ROC curve."""
    yt, ys = _validate_binary_inputs(y_true, y_score)
    far, frr, _ = _det_curve(yt, ys)
    tpr = 1.0 - frr
    return float(np.trapz(tpr, far))


def compute_min_dcf(
    y_true,
    y_score,
    c_miss: float = 1.0,
    c_fa: float = 1.0,
    p_target: float = 0.05,
) -> tuple[float, float]:
    """Normalized minimum Detection Cost Function (anti-spoofing standard metric)."""
    yt, ys = _validate_binary_inputs(y_true, y_score)
    far, frr, thresholds = _det_curve(yt, ys)
    c_def = min(c_miss * p_target, c_fa * (1.0 - p_target))
    dcf = (c_miss * p_target * frr + c_fa * (1.0 - p_target) * far) / c_def
    idx = int(np.argmin(dcf))
    return float(dcf[idx]), float(thresholds[idx])


def compute_binary_metrics(y_true, y_score, threshold: float = 0.5) -> BinaryMetrics:
    yt, ys = _validate_binary_inputs(y_true, y_score)
    eer_res = compute_eer(yt, ys)
    auc = compute_roc_auc(yt, ys)
    min_dcf, min_dcf_thr = compute_min_dcf(yt, ys)
    far, frr = compute_far_frr(yt, ys, threshold)

    preds = ys >= threshold
    tp = int(np.sum(preds & (yt == 1)))
    fp = int(np.sum(preds & (yt == 0)))
    recall = 1.0 - frr
    precision = float(tp / (tp + fp)) if (tp + fp) > 0 else 0.0
    f1 = (
        float(2.0 * precision * recall / (precision + recall))
        if (precision + recall) > 0
        else 0.0
    )

    return BinaryMetrics(
        n_samples=int(yt.size),
        n_genuine=int(np.sum(yt == 0)),
        n_fake=int(np.sum(yt == 1)),
        eer=eer_res.eer,
        eer_threshold=eer_res.threshold,
        auc=auc,
        min_dcf=min_dcf,
        min_dcf_threshold=min_dcf_thr,
        far_at_threshold=far,
        frr_at_threshold=frr,
        recall_at_threshold=recall,
        precision_at_threshold=precision,
        f1_at_threshold=f1,
    )


def evaluate_cascade(
    y_true,
    stage1_scores,
    stage2_scores,
    tau1: float = 0.05,
    tau2: float = 0.5,
) -> CascadeMetrics:
    """Evaluate Stage 1, Stage 2, and end-to-end cascade side by side.

    Cascade routing rule:
    - If stage1_score < tau1: cleared at Stage 1 (effective score = stage1_score).
    - Else: routed to Stage 2 (effective score = stage2_score).
    """
    yt, s1 = _validate_binary_inputs(y_true, stage1_scores)
    _, s2 = _validate_binary_inputs(y_true, stage2_scores)

    flagged = s1 >= tau1
    stage1_flag_rate = float(np.mean(flagged))
    s1_far, s1_frr = compute_far_frr(yt, s1, tau1)
    stage1_recall = 1.0 - s1_frr
    missed_by_stage1_rate = s1_frr

    # Effective cascade score keeps Stage 1 cleared windows below Stage 2 verdict
    cascade_scores = np.where(flagged, s2, np.minimum(s1, tau2 - 1e-9))

    m1 = compute_binary_metrics(yt, s1, threshold=tau1)
    m2 = compute_binary_metrics(yt, s2, threshold=tau2)
    mc = compute_binary_metrics(yt, cascade_scores, threshold=tau2)

    return CascadeMetrics(
        tau1=tau1,
        tau2=tau2,
        stage1_flag_rate=stage1_flag_rate,
        stage1_recall=stage1_recall,
        stage1_fpr=s1_far,
        missed_by_stage1_rate=missed_by_stage1_rate,
        stage1=m1,
        stage2=m2,
        cascade=mc,
        cascade_minus_stage2_eer=mc.eer - m2.eer,
    )


def evaluate_disaggregated(
    records: Iterable[Mapping[str, object]],
    tau1: float = 0.05,
    tau2: float = 0.5,
    group_keys: tuple[str, ...] = ("language", "condition", "generator"),
) -> dict[str, dict]:
    """Evaluate overall and per-slice cascade metrics (language x condition x generator)."""
    rows = list(records)
    if not rows:
        raise ValueError("No evaluation records provided")

    def _run_slice(slice_rows: list[Mapping[str, object]]) -> dict:
        yt = [int(r["y_true"]) for r in slice_rows]
        s1 = [float(r["stage1_score"]) for r in slice_rows]
        s2 = [float(r["stage2_score"]) for r in slice_rows]
        return asdict(evaluate_cascade(yt, s1, s2, tau1=tau1, tau2=tau2))

    out: dict[str, dict] = {"overall": _run_slice(rows)}

    buckets: dict[str, list[Mapping[str, object]]] = {}
    for row in rows:
        key_parts = [f"{k}={row.get(k, 'unknown')}" for k in group_keys]
        bucket_key = "|".join(key_parts)
        buckets.setdefault(bucket_key, []).append(row)

    for bkey, brows in sorted(buckets.items()):
        labels = {int(r["y_true"]) for r in brows}
        if labels == {0, 1}:
            out[bkey] = _run_slice(brows)
        else:
            out[bkey] = {
                "skipped": True,
                "reason": "single_class_slice",
                "n_samples": len(brows),
            }
    return out
