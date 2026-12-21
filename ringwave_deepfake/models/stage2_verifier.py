import torch
import torch.nn as nn
from ringwave_deepfake.models.stage2_encoder import PromptedEncoder
from ringwave_deepfake.models.aasist_backend import AASISTBackend

class Stage2Verifier(nn.Module):
    def __init__(self, encoder: PromptedEncoder, aasist_channels=64, use_cnn_frontend=False):
        super().__init__()
        self.encoder = encoder
        in_dim = encoder.encoder.config.hidden_size
        self.adapter = nn.Linear(in_dim, aasist_channels)  # per-frame projection
        self.backend = AASISTBackend(in_channels=aasist_channels, use_cnn_frontend=use_cnn_frontend)

    def forward(self, waveform: torch.Tensor, attention_mask: torch.Tensor = None) -> torch.Tensor:
        seq = self.encoder(waveform, attention_mask=attention_mask)  # (B, T, hidden) -- prompts already stripped
        seq = self.adapter(seq)                                     # (B, T, aasist_channels)

        if attention_mask is not None:
            # PromptedEncoder's post-hooks already strip prompt tokens at every layer,
            # so seq.shape[1] contains audio frames only. Downsample the mask directly
            # to seq.shape[1] to zero out padded frames before AASIST pooling.
            audio_len = seq.shape[1]
            down_mask = torch.nn.functional.adaptive_avg_pool1d(
                attention_mask.float().unsqueeze(1), audio_len
            ).squeeze(1) > 0.5
            seq = seq * down_mask.unsqueeze(-1).to(seq.dtype)

        seq = seq.transpose(1, 2)  # (B, aasist_channels, T) -- AASIST's native layout
        return self.backend(seq)   # (B,) raw logit
