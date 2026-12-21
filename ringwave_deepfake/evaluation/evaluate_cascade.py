"""CLI to evaluate a RingWave cascade prediction CSV.

Expected CSV columns:
  y_true (0=genuine, 1=fake), stage1_score, stage2_score
Optional disaggregation columns:
  language, condition, generator
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from ringwave_deepfake.evaluation.metrics import evaluate_disaggregated


def load_predictions_csv(csv_path: str | Path) -> list[dict]:
    rows = []
    with open(csv_path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(
                {
                    "y_true": int(row["y_true"]),
                    "stage1_score": float(row["stage1_score"]),
                    "stage2_score": float(row["stage2_score"]),
                    "language": row.get("language", "unknown"),
                    "condition": row.get("condition", "unknown"),
                    "generator": row.get("generator", "unknown"),
                }
            )
    return rows


def main():
    parser = argparse.ArgumentParser(description="Evaluate RingWave two-stage cascade")
    parser.add_argument("--csv", required=True, help="Path to predictions CSV")
    parser.add_argument("--tau1", type=float, default=0.05, help="Stage 1 routing threshold")
    parser.add_argument("--tau2", type=float, default=0.50, help="Stage 2 verdict threshold")
    parser.add_argument("--out", default=None, help="Optional path to write JSON report")
    args = parser.parse_args()

    records = load_predictions_csv(args.csv)
    report = evaluate_disaggregated(records, tau1=args.tau1, tau2=args.tau2)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
