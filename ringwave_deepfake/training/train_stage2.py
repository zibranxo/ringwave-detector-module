import json
import os
import random

import numpy as np
import torch
import yaml
from torch.optim import AdamW
from torch.optim.lr_scheduler import ReduceLROnPlateau
from tqdm import tqdm

from ringwave_deepfake.evaluation.metrics import compute_binary_metrics
from ringwave_deepfake.models.stage2_encoder import PromptedEncoder
from ringwave_deepfake.models.stage2_verifier import Stage2Verifier
from ringwave_deepfake.training.datasets import get_dataloaders
from ringwave_deepfake.training.losses import get_stage2_loss_fn


def load_config(config_path: str = "configs/stage2.yaml") -> dict:
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def compute_pos_weight(dataset) -> float:
    """Compute num_genuine / num_fake for BCEWithLogitsLoss class balancing."""
    samples = getattr(dataset, "samples", [])
    if not samples:
        return 1.0
    labels = [int(lbl) for _, lbl in samples]
    n_fake = sum(1 for lbl in labels if lbl == 1)
    n_genuine = sum(1 for lbl in labels if lbl == 0)
    if n_fake == 0 or n_genuine == 0:
        return 1.0
    return float(n_genuine / n_fake)


def train_stage2(config_path: str = "configs/stage2.yaml") -> None:
    # 1. Load config & set deterministic seed
    config = load_config(config_path)
    model_cfg = config["model"]
    train_cfg = config["training"]
    set_seed(int(train_cfg.get("seed", 42)))

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Using device: {device}")
    print(f"Ablation target encoder: {model_cfg['encoder']}")

    # 2. Build model
    encoder = PromptedEncoder(
        model_name=model_cfg["encoder"],
        n_prompts=model_cfg["n_prompts"],
        use_wavelet_prompts=model_cfg["use_wavelet_prompts"],
        hidden=model_cfg.get("hidden_size"),
    )

    model = Stage2Verifier(
        encoder=encoder,
        aasist_channels=model_cfg["aasist_channels"],
        use_cnn_frontend=model_cfg.get("use_cnn_frontend", False),
    ).to(device)

    # Assert backbone stays strictly frozen
    assert all(
        not p.requires_grad for p in model.encoder.encoder.parameters()
    ), "SSL backbone parameters must remain frozen during prompt tuning"

    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    frozen_params = sum(p.numel() for p in model.encoder.encoder.parameters())
    print(
        f"Trainable params (prompts + adapter + AASIST): {trainable_params:,} "
        f"| Frozen backbone params: {frozen_params:,} "
        f"({frozen_params / trainable_params:.1f}x fewer)"
    )

    # 3. Dataloaders (deferred data path)
    data_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../data"))
    train_dl, val_dl, test_dl = get_dataloaders(
        data_root, batch_size=train_cfg["batch_size"]
    )

    if len(train_dl.dataset) == 0:
        print("\n[!] Deferred Data Pipeline Active.")
        print(f"[!] No data found in {data_root}.")
        print("[!] Please run the data acquisition and generation steps manually first.")
        print("[!] Training pipeline constructed but paused. Exiting.")
        return

    # 4. Optimizer & Loss
    optimizer = AdamW(
        filter(lambda p: p.requires_grad, model.parameters()),
        lr=float(train_cfg["learning_rate"]),
        weight_decay=float(train_cfg["weight_decay"]),
    )
    scheduler = ReduceLROnPlateau(optimizer, mode="min", factor=0.5, patience=5)

    pos_weight_val = compute_pos_weight(train_dl.dataset)
    print(f"Computed pos_weight (genuine/fake): {pos_weight_val:.3f}")
    criterion = get_stage2_loss_fn(pos_weight_val).to(device)

    # 5. Training Loop with EER/FAR/FRR validation tracking
    epochs = train_cfg["epochs"]
    patience = train_cfg["patience"]
    best_val_eer = float("inf")
    epochs_without_improvement = 0
    enc_tag = model_cfg["encoder"].replace("/", "_")
    ckpt_path = f"stage2_best_encoder_{enc_tag}.pt"
    metrics_path = f"stage2_best_encoder_{enc_tag}.metrics.json"

    for epoch in range(epochs):
        model.train()
        assert (
            not model.encoder.encoder.training
        ), "Frozen XLSR backbone unexpectedly entered train mode"
        train_loss = 0.0

        for wavs, mask, labels in tqdm(
            train_dl, desc=f"Epoch {epoch+1}/{epochs} [Train]"
        ):
            wavs, mask, labels = wavs.to(device), mask.to(device), labels.to(device)

            optimizer.zero_grad()
            logits = model(wavs, attention_mask=mask)
            loss = criterion(logits, labels)
            loss.backward()
            optimizer.step()

            train_loss += loss.item()

        train_loss /= len(train_dl)

        # Validation + anti-spoofing metrics (EER, FAR, FRR, AUC, min-DCF)
        model.eval()
        val_loss = 0.0
        val_labels = []
        val_scores = []
        with torch.no_grad():
            for wavs, mask, labels in tqdm(
                val_dl, desc=f"Epoch {epoch+1}/{epochs} [Val]"
            ):
                wavs, mask, labels = wavs.to(device), mask.to(device), labels.to(device)
                logits = model(wavs, attention_mask=mask)
                loss = criterion(logits, labels)
                val_loss += loss.item()
                probs = torch.sigmoid(logits).cpu().numpy()
                val_scores.append(probs)
                val_labels.append(labels.cpu().numpy())

        val_loss /= len(val_dl)
        y_true = np.concatenate(val_labels)
        y_score = np.concatenate(val_scores)
        val_metrics = compute_binary_metrics(y_true, y_score, threshold=0.5)
        scheduler.step(val_metrics.eer)

        print(
            f"Epoch {epoch+1} | Train Loss: {train_loss:.4f} | Val Loss: {val_loss:.4f} | "
            f"EER: {val_metrics.eer*100:.2f}% | FAR: {val_metrics.far_at_threshold*100:.2f}% | "
            f"FRR: {val_metrics.frr_at_threshold*100:.2f}% | AUC: {val_metrics.auc:.4f}"
        )

        if val_metrics.eer < best_val_eer:
            best_val_eer = val_metrics.eer
            epochs_without_improvement = 0
            torch.save(model.state_dict(), ckpt_path)
            payload = {
                "epoch": epoch + 1,
                "train_loss": train_loss,
                "val_loss": val_loss,
                "trainable_params": trainable_params,
                "frozen_params": frozen_params,
                "val_metrics": val_metrics.__dict__,
                "config": config,
            }
            with open(metrics_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        else:
            epochs_without_improvement += 1
            if epochs_without_improvement >= patience:
                print(f"Early stopping triggered after {epoch+1} epochs.")
                break


if __name__ == "__main__":
    train_stage2()
