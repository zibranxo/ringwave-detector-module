import os
import torch
import torchaudio
from torch.utils.data import Dataset

# In Phase 2a MVP, this dataset stub is prepared for when the data is manually dropped.
# Real usage would expect a CSV or directory structure separating genuine/synthetic.
# Augmentation logic has been deliberately excluded as per the deferred steps.

class RingWaveDataset(Dataset):
    def __init__(self, data_root: str, split: str = 'train', target_sr: int = 16000, max_seconds: int = 4):
        """
        Args:
            data_root: Path to the data directory (e.g. c:/code/ringwave/data/)
            split: 'train', 'val', or 'test'
            target_sr: Target sample rate (16000)
            max_seconds: Max length of audio to return (4s)
        """
        super().__init__()
        self.data_root = data_root
        self.split = split
        self.target_sr = target_sr
        self.max_samples = max_seconds * target_sr
        
        # In a real implementation, this would parse a split-specific CSV 
        # (e.g., train_split.csv) that defines exactly the speaker-disjoint 
        # and generator-disjoint boundaries required by the spec.
        # For this stub, we simulate a list of (filepath, label)
        self.samples = [] 
        
        # Label convention: 0 for genuine, 1 for fake
        
    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx):
        filepath, label = self.samples[idx]
        
        try:
            waveform, sr = torchaudio.load(filepath)
            
            # Resample if necessary
            if sr != self.target_sr:
                waveform = torchaudio.functional.resample(waveform, sr, self.target_sr)
            
            # Convert to mono if stereo
            if waveform.shape[0] > 1:
                waveform = waveform.mean(dim=0, keepdim=True)
                
            # Crop or pad to max_samples
            n = waveform.shape[-1]
            if n > self.max_samples:
                # Random crop for training, center crop for eval
                if self.split == 'train':
                    start = torch.randint(0, n - self.max_samples + 1, (1,)).item()
                else:
                    start = (n - self.max_samples) // 2
                waveform = waveform[:, start:start + self.max_samples]
            
            # Note: We do NOT zero-pad short samples here. The Phase 1 architecture 
            # uses adaptive average pooling (Stage 1) and global max pooling (Stage 2)
            # which inherently handles variable length inputs without zero-padding artifacts.
            
            # Normalization (remove DC offset, peak normalize)
            waveform = waveform - waveform.mean()
            peak = waveform.abs().max().clamp(min=1e-6)
            waveform = waveform * (0.95 / peak)
            
            return waveform.squeeze(0), torch.tensor(label, dtype=torch.float32)
            
        except Exception as e:
            # Return a dummy tensor and 0 label on failure just to keep the pipeline alive
            # In a real setup, handle missing files more robustly.
            print(f"Failed to load {filepath}: {e}")
            return torch.zeros(self.max_samples), torch.tensor(label, dtype=torch.float32)

def get_dataloaders(data_root: str, batch_size: int = 8, num_workers: int = 0):
    """Returns train, val, and test dataloaders."""
    train_ds = RingWaveDataset(data_root, split='train')
    val_ds = RingWaveDataset(data_root, split='val')
    test_ds = RingWaveDataset(data_root, split='test')
    
    # Custom collate_fn to handle variable length waveforms by padding them to the batch max
    def collate_fn(batch):
        wavs, labels = zip(*batch)
        # Pad sequence just for batching purposes.
        # The Stage 2 encoder correctly handles attention_mask for these padded sequences.
        from torch.nn.utils.rnn import pad_sequence
        padded_wavs = pad_sequence(wavs, batch_first=True, padding_value=0.0)
        
        # Create attention mask (1/True for real data, 0/False for padding)
        lengths = torch.tensor([len(w) for w in wavs])
        max_len = padded_wavs.shape[1]
        mask = torch.arange(max_len).expand(len(lengths), max_len) < lengths.unsqueeze(1)
        
        labels = torch.stack(labels)
        return padded_wavs, mask, labels
        
    train_dl = torch.utils.data.DataLoader(train_ds, batch_size=batch_size, shuffle=True, num_workers=num_workers, collate_fn=collate_fn)
    val_dl = torch.utils.data.DataLoader(val_ds, batch_size=batch_size, shuffle=False, num_workers=num_workers, collate_fn=collate_fn)
    test_dl = torch.utils.data.DataLoader(test_ds, batch_size=batch_size, shuffle=False, num_workers=num_workers, collate_fn=collate_fn)
    
    return train_dl, val_dl, test_dl
