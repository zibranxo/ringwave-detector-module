import os
import yaml
import torch
from torch.optim import AdamW
from torch.optim.lr_scheduler import ReduceLROnPlateau
from tqdm import tqdm

from ringwave_deepfake.models.stage2_encoder import PromptedEncoder
from ringwave_deepfake.models.stage2_verifier import Stage2Verifier
from ringwave_deepfake.training.datasets import get_dataloaders
from ringwave_deepfake.training.losses import get_stage2_loss_fn

def load_config(config_path="configs/stage2.yaml"):
    with open(config_path, 'r') as f:
        return yaml.safe_load(f)

def train_stage2():
    # 1. Load config
    config = load_config()
    model_cfg = config['model']
    train_cfg = config['training']
    
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    print(f"Using device: {device}")
    print(f"Ablation target encoder: {model_cfg['encoder']}")
    
    # 2. Build model
    encoder = PromptedEncoder(
        model_name=model_cfg['encoder'],
        n_prompts=model_cfg['n_prompts'],
        use_wavelet_prompts=model_cfg['use_wavelet_prompts'],
        hidden=model_cfg['hidden_size']
    )
    
    model = Stage2Verifier(
        encoder=encoder,
        aasist_channels=model_cfg['aasist_channels'],
        use_cnn_frontend=model_cfg.get('use_cnn_frontend', False)
    ).to(device)
    
    # Ensure backbone is frozen as required
    for p in model.encoder.encoder.parameters():
        p.requires_grad = False
        
    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    print(f"Trainable parameters (prompts + adapter + AASIST): {trainable_params}")

    # 3. Dataloaders (Deferred data path)
    data_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../data'))
    train_dl, val_dl, test_dl = get_dataloaders(data_root, batch_size=train_cfg['batch_size'])
    
    # Check if data exists; if not, we gracefully exit because of the Phase 2a deferred steps
    if len(train_dl.dataset) == 0:
        print("\n[!] Deferred Data Pipeline Active.")
        print(f"[!] No data found in {data_root}.")
        print("[!] Please run the data acquisition and generation steps manually first.")
        print("[!] Training pipeline constructed but paused. Exiting.")
        return

    # 4. Optimizer & Loss
    # We only pass the parameters that require gradients (prompts, adapter, backend)
    optimizer = AdamW(
        filter(lambda p: p.requires_grad, model.parameters()),
        lr=float(train_cfg['learning_rate']),
        weight_decay=float(train_cfg['weight_decay'])
    )
    
    # LR * 0.5 on a 5-epoch validation plateau
    scheduler = ReduceLROnPlateau(optimizer, mode='min', factor=0.5, patience=5)
    
    # We'd compute pos_weight from the dataset balance here. Defaulting to 1.0.
    pos_weight_val = 1.0 
    criterion = get_stage2_loss_fn(pos_weight_val).to(device)

    # 5. Training Loop
    epochs = train_cfg['epochs']
    patience = train_cfg['patience']
    best_val_loss = float('inf')
    epochs_without_improvement = 0
    
    for epoch in range(epochs):
        model.train()
        train_loss = 0.0
        
        for wavs, mask, labels in tqdm(train_dl, desc=f"Epoch {epoch+1}/{epochs} [Train]"):
            wavs, mask, labels = wavs.to(device), mask.to(device), labels.to(device)
            
            optimizer.zero_grad()
            logits = model(wavs, attention_mask=mask)
            
            loss = criterion(logits, labels)
            loss.backward()
            optimizer.step()
            
            train_loss += loss.item()
            
        train_loss /= len(train_dl)
        
        # Validation
        model.eval()
        val_loss = 0.0
        with torch.no_grad():
            for wavs, mask, labels in tqdm(val_dl, desc=f"Epoch {epoch+1}/{epochs} [Val]"):
                wavs, mask, labels = wavs.to(device), mask.to(device), labels.to(device)
                logits = model(wavs, attention_mask=mask)
                loss = criterion(logits, labels)
                val_loss += loss.item()
                
        val_loss /= len(val_dl)
        scheduler.step(val_loss)
        
        print(f"Epoch {epoch+1} | Train Loss: {train_loss:.4f} | Val Loss: {val_loss:.4f}")
        
        if val_loss < best_val_loss:
            best_val_loss = val_loss
            epochs_without_improvement = 0
            torch.save(model.state_dict(), f"stage2_best_encoder_{model_cfg['encoder'].replace('/', '_')}.pt")
        else:
            epochs_without_improvement += 1
            if epochs_without_improvement >= patience:
                print(f"Early stopping triggered after {epoch+1} epochs.")
                break

if __name__ == "__main__":
    train_stage2()
