"""Analytical parameter, FLOPs, and cascade cost model for RingWave.

All model counts for Stage 1, adapter, and AASIST are measured directly from
instantiated PyTorch modules. XLSR-53 backbone MACs and parameter counts are
computed analytically from the standard Wav2Vec2-Large architecture config
(no checkpoint download or GPU required).
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass

import torch
import torch.nn as nn

from ringwave_deepfake.models.aasist_backend import AASISTBackend
from ringwave_deepfake.models.stage1_lcnn import Stage1LCNN


# Standard facebook/wav2vec2-large-xlsr-53 architecture specs
XLSR53_HIDDEN = 1024
XLSR53_LAYERS = 24
XLSR53_INTERMEDIATE = 4096
XLSR53_CONV_DIM = 512
XLSR53_CONV_KERNELS = (10, 3, 3, 3, 3, 2, 2)
XLSR53_CONV_STRIDES = (5, 2, 2, 2, 2, 2, 2)
# Exact parameter count of standard Wav2Vec2Model(XLSR-53 config) backbone
XLSR53_BACKBONE_PARAMS = 315_438_720


@dataclass(frozen=True)
class ModuleProfile:
    name: str
    params: int
    macs: int

    @property
    def flops(self) -> int:
        # Standard convention: 1 MAC = 2 FLOPs (multiply + accumulate)
        return 2 * self.macs


def count_module_macs(module: nn.Module, sample_input: torch.Tensor) -> int:
    """Count Conv1d/Conv2d/Linear MACs for a single forward pass via hooks."""
    total_macs = 0
    handles = []

    def hook(mod: nn.Module, args, output):
        nonlocal total_macs
        if isinstance(mod, nn.Linear):
            in_features = mod.in_features
            out_features = mod.out_features
            batch_positions = output.numel() // out_features
            total_macs += batch_positions * in_features * out_features
        elif isinstance(mod, nn.Conv2d):
            out_b, out_c, out_h, out_w = output.shape
            k_h, k_w = mod.kernel_size
            in_c_per_group = mod.in_channels // mod.groups
            total_macs += out_b * out_c * out_h * out_w * in_c_per_group * k_h * k_w
        elif isinstance(mod, nn.Conv1d):
            out_b, out_c, out_l = output.shape
            k_l = mod.kernel_size[0]
            in_c_per_group = mod.in_channels // mod.groups
            total_macs += out_b * out_c * out_l * in_c_per_group * k_l

    for m in module.modules():
        if isinstance(m, (nn.Linear, nn.Conv1d, nn.Conv2d)):
            handles.append(m.register_forward_hook(hook))

    was_training = module.training
    module.eval()
    try:
        with torch.no_grad():
            module(sample_input)
    finally:
        for h in handles:
            h.remove()
        module.train(was_training)

    return int(total_macs)


def estimate_xlsr53_macs(
    num_samples: int = 64_000,
    n_prompts: int = 10,
    use_wavelet_prompts: bool = False,
) -> tuple[int, int]:
    """Return (macs, audio_seq_len) for frozen XLSR-53 + VPT-deep prompts.

    Accounts for the 7-layer CNN feature extractor and 24 transformer encoder
    layers (QKV + O projections, attention score/context matmuls, and FFN).
    """
    length = num_samples
    cnn_macs = 0
    in_ch = 1
    for k, s in zip(XLSR53_CONV_KERNELS, XLSR53_CONV_STRIDES):
        length = (length - k) // s + 1
        cnn_macs += length * XLSR53_CONV_DIM * in_ch * k
        in_ch = XLSR53_CONV_DIM

    # Feature projection 512 -> 1024
    cnn_macs += length * XLSR53_CONV_DIM * XLSR53_HIDDEN

    prompt_tokens = n_prompts * 2 if use_wavelet_prompts else n_prompts
    seq_len = length + prompt_tokens
    d = XLSR53_HIDDEN
    ff = XLSR53_INTERMEDIATE

    per_layer_macs = (
        4 * seq_len * d * d          # Q, K, V, O projections
        + 2 * seq_len * seq_len * d  # QK^T and attn @ V
        + 2 * seq_len * d * ff       # FFN up + down
    )
    total_macs = cnn_macs + XLSR53_LAYERS * per_layer_macs
    return int(total_macs), int(length)


def profile_architecture(
    window_seconds: float = 4.0,
    sample_rate: int = 16_000,
    n_prompts: int = 10,
    use_wavelet_prompts: bool = False,
    use_cnn_frontend: bool = False,
) -> dict[str, ModuleProfile]:
    """Compute exact/analytical parameter and MAC profiles for all stages."""
    num_samples = int(window_seconds * sample_rate)
    # 16kHz / 160-sample hop => T = num_samples // 160 + 1 LFCC frames
    lfcc_frames = num_samples // 160 + 1

    stage1 = Stage1LCNN()
    stage1_params = sum(p.numel() for p in stage1.parameters())
    stage1_macs = count_module_macs(stage1, torch.zeros(1, 3, lfcc_frames, 60))

    xlsr_macs, audio_seq_len = estimate_xlsr53_macs(
        num_samples=num_samples,
        n_prompts=n_prompts,
        use_wavelet_prompts=use_wavelet_prompts,
    )
    prompt_params = XLSR53_LAYERS * n_prompts * XLSR53_HIDDEN

    adapter = nn.Linear(XLSR53_HIDDEN, 64)
    adapter_params = sum(p.numel() for p in adapter.parameters())
    adapter_macs = count_module_macs(adapter, torch.zeros(1, audio_seq_len, XLSR53_HIDDEN))

    aasist = AASISTBackend(in_channels=64, use_cnn_frontend=use_cnn_frontend)
    aasist_params = sum(p.numel() for p in aasist.parameters())
    aasist_macs = count_module_macs(aasist, torch.zeros(1, 64, audio_seq_len))

    return {
        "stage1_lcnn": ModuleProfile("Stage1LCNN (CPU)", stage1_params, stage1_macs),
        "stage2_xlsr_frozen": ModuleProfile(
            "XLSR-53 Backbone (frozen)", XLSR53_BACKBONE_PARAMS, xlsr_macs
        ),
        "stage2_prompts": ModuleProfile(
            f"Deep Prompts ({XLSR53_LAYERS}x{n_prompts}x{XLSR53_HIDDEN})",
            prompt_params,
            0,  # Prompt compute overhead is already included in XLSR-53 seq_len
        ),
        "stage2_adapter": ModuleProfile("Linear Adapter (1024->64)", adapter_params, adapter_macs),
        "stage2_aasist": ModuleProfile(
            f"AASISTBackend ({'CNN' if use_cnn_frontend else 'Gram'})",
            aasist_params,
            aasist_macs,
        ),
    }


def flagged_fraction(
    prevalence: float,
    stage1_recall: float,
    stage1_fpr: float,
    shadow_sample_rate: float = 0.0,
) -> float:
    """Fraction of active-speech windows routed to Stage 2.

    Includes both Stage 1 flagged windows and the shadow-sampling lane
    drawn uniformly from windows that Stage 1 cleared.
    """
    if not (0.0 <= prevalence <= 1.0):
        raise ValueError("prevalence must be in [0, 1]")
    if not (0.0 <= stage1_recall <= 1.0):
        raise ValueError("stage1_recall must be in [0, 1]")
    if not (0.0 <= stage1_fpr <= 1.0):
        raise ValueError("stage1_fpr must be in [0, 1]")
    if not (0.0 <= shadow_sample_rate <= 1.0):
        raise ValueError("shadow_sample_rate must be in [0, 1]")

    flagged = prevalence * stage1_recall + (1.0 - prevalence) * stage1_fpr
    cleared = 1.0 - flagged
    return flagged + shadow_sample_rate * cleared


def cascade_cost_ratio(
    prevalence: float,
    stage1_recall: float,
    stage1_fpr: float,
    cost2_over_cost1: float,
    shadow_sample_rate: float = 0.0,
) -> float:
    """Total cascade cost as a multiple of running Stage 1 alone (1.0x)."""
    if cost2_over_cost1 < 0.0:
        raise ValueError("cost2_over_cost1 must be non-negative")
    ff = flagged_fraction(prevalence, stage1_recall, stage1_fpr, shadow_sample_rate)
    return 1.0 + ff * cost2_over_cost1


def compute_reduction_pct(
    prevalence: float,
    stage1_recall: float,
    stage1_fpr: float,
    cost2_over_cost1: float,
    shadow_sample_rate: float = 0.0,
) -> float:
    """Percent cost reduction vs. running Stage 2 on 100% of active windows."""
    always_stage2 = 1.0 + cost2_over_cost1
    cascade = cascade_cost_ratio(
        prevalence, stage1_recall, stage1_fpr, cost2_over_cost1, shadow_sample_rate
    )
    return 100.0 * (always_stage2 - cascade) / always_stage2


def cost_per_1000_minutes_usd(
    flagged_rate: float,
    windows_per_minute: float = 30.0,  # 4s window, 2s hop => 30 windows/min of speech
    stage1_ms: float = 10.0,
    stage2_ms: float = 65.0,
    cpu_usd_per_hour: float = 0.048,   # e.g. 1 vCPU Fargate/commodity node
    gpu_usd_per_hour: float = 0.526,   # e.g. 1x T4 on-demand GPU instance
) -> dict[str, float]:
    """Modeled compute cost per 1,000 active-speech minutes (autoscale-to-zero)."""
    total_windows = 1000.0 * windows_per_minute
    cpu_hours = (total_windows * stage1_ms / 1000.0) / 3600.0
    gpu_hours_always = (total_windows * stage2_ms / 1000.0) / 3600.0
    gpu_hours_cascade = gpu_hours_always * flagged_rate

    always_gpu_usd = gpu_hours_always * gpu_usd_per_hour
    cascade_usd = cpu_hours * cpu_usd_per_hour + gpu_hours_cascade * gpu_usd_per_hour
    savings_pct = 100.0 * (always_gpu_usd - cascade_usd) / always_gpu_usd if always_gpu_usd > 0 else 0.0
    return {
        "always_gpu_usd": always_gpu_usd,
        "cascade_usd": cascade_usd,
        "savings_pct": savings_pct,
        "gpu_hours_always": gpu_hours_always,
        "gpu_hours_cascade": gpu_hours_cascade,
    }


def build_report(
    prevalence: float = 0.015,
    stage1_recall: float = 0.99,
    stage1_fpr: float = 0.07,
    cost2_over_cost1: float = 50.0,
    shadow_sample_rate: float = 0.01,
) -> dict:
    profiles = profile_architecture()
    trainable_s2 = (
        profiles["stage2_prompts"].params
        + profiles["stage2_adapter"].params
        + profiles["stage2_aasist"].params
    )
    frozen_s2 = profiles["stage2_xlsr_frozen"].params
    s1_macs = profiles["stage1_lcnn"].macs
    s2_macs = (
        profiles["stage2_xlsr_frozen"].macs
        + profiles["stage2_adapter"].macs
        + profiles["stage2_aasist"].macs
    )

    sensitivity = []
    for fpr in (0.05, 0.07, 0.10, 0.13, 0.15, 0.20):
        ff = flagged_fraction(prevalence, stage1_recall, fpr, shadow_sample_rate)
        red = compute_reduction_pct(
            prevalence, stage1_recall, fpr, cost2_over_cost1, shadow_sample_rate
        )
        usd = cost_per_1000_minutes_usd(ff)
        sensitivity.append(
            {
                "stage1_fpr": fpr,
                "routed_to_stage2_pct": round(100.0 * ff, 2),
                "cost_reduction_pct": round(red, 2),
                "cascade_usd_per_1k_min": round(usd["cascade_usd"], 4),
                "always_gpu_usd_per_1k_min": round(usd["always_gpu_usd"], 4),
            }
        )

    return {
        "status": "ANALYTICAL_ESTIMATE_NOT_MEASURED_BENCHMARK",
        "profiles": {k: {**asdict(v), "flops": v.flops} for k, v in profiles.items()},
        "summary": {
            "stage1_params": profiles["stage1_lcnn"].params,
            "stage2_trainable_params": trainable_s2,
            "stage2_frozen_params": frozen_s2,
            "param_reduction_factor_vs_backbone": round(frozen_s2 / trainable_s2, 1),
            "stage2_over_stage1_macs_ratio": round(s2_macs / s1_macs, 1),
            "default_routed_pct": round(
                100.0
                * flagged_fraction(
                    prevalence, stage1_recall, stage1_fpr, shadow_sample_rate
                ),
                2,
            ),
            "default_cost_reduction_pct": round(
                compute_reduction_pct(
                    prevalence,
                    stage1_recall,
                    stage1_fpr,
                    cost2_over_cost1,
                    shadow_sample_rate,
                ),
                2,
            ),
            "default_cost_reduction_no_shadow_pct": round(
                compute_reduction_pct(
                    prevalence, stage1_recall, stage1_fpr, cost2_over_cost1, 0.0
                ),
                2,
            ),
        },
        "sensitivity": sensitivity,
    }


def _print_markdown(report: dict) -> None:
    s = report["summary"]
    print("# RingWave Analytical Cost & Complexity Report")
    print("> Note: Parameter/MAC counts for Stage 1, adapter, and AASIST are measured from code.")
    print("> XLSR-53 MACs and cascade savings are analytical projections (no trained checkpoint yet).\n")
    print("## Module Breakdown (4.0s window @ 16 kHz)")
    print("| Module | Params | MACs | FLOPs |")
    print("|---|---:|---:|---:|")
    for p in report["profiles"].values():
        print(f"| {p['name']} | {p['params']:,} | {p['macs']:,} | {p['flops']:,} |")
    print(
        f"\n- Stage 2 trainable / frozen XLSR-53: **{s['stage2_trainable_params']:,}** / "
        f"**{s['stage2_frozen_params']:,}** (**{s['param_reduction_factor_vs_backbone']}x** fewer)"
    )
    print(f"- Stage 2 / Stage 1 MACs ratio: **{s['stage2_over_stage1_macs_ratio']}x**")
    print(
        f"- Default modeled cost reduction (50x cost ratio, 7% FPR, 1% shadow): "
        f"**{s['default_cost_reduction_pct']}%** "
        f"({s['default_cost_reduction_no_shadow_pct']}% without shadow lane)"
    )
    print("\n## Sensitivity Sweep (prevalence=1.5%, recall=99%, cost2/cost1=50x, shadow=1%)")
    print("| Stage 1 FPR | Routed to Stage 2 | Modeled Cost Reduction | Cascade $/1k min | Always-GPU $/1k min |")
    print("|---:|---:|---:|---:|---:|")
    for row in report["sensitivity"]:
        print(
            f"| {row['stage1_fpr']*100:.0f}% | {row['routed_to_stage2_pct']:.2f}% | "
            f"{row['cost_reduction_pct']:.2f}% | ${row['cascade_usd_per_1k_min']:.4f} | "
            f"${row['always_gpu_usd_per_1k_min']:.4f} |"
        )


def main():
    parser = argparse.ArgumentParser(description="RingWave analytical cost & FLOPs profiler")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    args = parser.parse_args()
    report = build_report()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_markdown(report)


if __name__ == "__main__":
    main()
