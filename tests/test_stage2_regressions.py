import torch
import pytest
from transformers import Wav2Vec2Config, Wav2Vec2Model

from ringwave_deepfake.models.aasist_backend import AASISTBackend
from ringwave_deepfake.models.stage2_encoder import PromptedEncoder
from ringwave_deepfake.models.stage2_verifier import Stage2Verifier


def _make_tiny_encoder(
    n_prompts: int = 4, use_wavelet_prompts: bool = False
) -> PromptedEncoder:
    cfg = Wav2Vec2Config(
        hidden_size=32,
        num_hidden_layers=2,
        num_attention_heads=4,
        intermediate_size=64,
        conv_dim=(16, 16),
        conv_stride=(5, 2),
        conv_kernel=(10, 3),
        num_conv_pos_embeddings=8,
        num_conv_pos_embedding_groups=2,
        hidden_dropout=0.1,
        attention_dropout=0.1,
        feat_proj_dropout=0.1,
    )
    backbone = Wav2Vec2Model(cfg)
    return PromptedEncoder(
        n_prompts=n_prompts,
        use_wavelet_prompts=use_wavelet_prompts,
        encoder=backbone,
    )


def test_prompted_encoder_strips_prompts_and_stays_frozen():
    enc = _make_tiny_encoder(n_prompts=4, use_wavelet_prompts=False)
    enc.train(True)

    # Backbone must remain frozen and in eval mode even after enc.train(True)
    assert not enc.encoder.training
    assert all(not p.requires_grad for p in enc.encoder.parameters())
    assert enc.prompts.requires_grad

    wav = torch.randn(2, 1600)
    out_prompted = enc(wav)

    # Compare temporal length against unprompted backbone output
    with torch.no_grad():
        raw_out = enc.encoder(wav).last_hidden_state
    assert out_prompted.shape[1] == raw_out.shape[1]
    assert out_prompted.shape == (2, raw_out.shape[1], 32)


def test_prompted_encoder_wavelet_mode_and_validation():
    with pytest.raises(ValueError, match="even"):
        _make_tiny_encoder(n_prompts=3, use_wavelet_prompts=True)

    enc = _make_tiny_encoder(n_prompts=4, use_wavelet_prompts=True)
    assert enc._n_tokens_per_layer == 8  # 4 raw + 2 Haar low + 2 Haar high

    wav = torch.randn(2, 1600)
    out = enc(wav)
    assert out.shape[0] == 2 and out.shape[2] == 32


def test_stage2_verifier_mask_alignment_and_gradients():
    torch.manual_seed(0)
    enc = _make_tiny_encoder(n_prompts=4, use_wavelet_prompts=False)
    model = Stage2Verifier(enc, aasist_channels=16, use_cnn_frontend=False)
    model.train(True)

    # Backbone stays in eval mode after parent model.train(True)
    assert not model.encoder.encoder.training

    wav = torch.randn(2, 2000)
    mask = torch.ones(2, 2000, dtype=torch.long)
    mask[1, 1000:] = 0  # second item is half padding

    out = model(wav, attention_mask=mask)
    assert out.shape == (2,)

    out.sum().backward()
    assert model.encoder.prompts.grad is not None
    assert model.adapter.weight.grad is not None
    assert all(p.grad is None for p in model.encoder.encoder.parameters())


def test_stage2_verifier_padding_mask_not_shifted_by_prompts():
    torch.manual_seed(42)
    enc = _make_tiny_encoder(n_prompts=6, use_wavelet_prompts=False)
    model = Stage2Verifier(enc, aasist_channels=16, use_cnn_frontend=False)
    model.eval()

    captured = {}

    def capture_backend_input(module, args):
        captured["seq"] = args[0].detach().clone()

    handle = model.backend.register_forward_pre_hook(capture_backend_input)
    try:
        wav = torch.randn(2, 2400)
        mask = torch.ones(2, 2400, dtype=torch.long)
        mask[1, 1200:] = 0  # second half is strictly padded
        with torch.no_grad():
            model(wav, attention_mask=mask)
    finally:
        handle.remove()

    seq = captured["seq"]  # (B, C, T)
    t_len = seq.shape[2]
    # Because prompts were stripped, the right half of item 1 must be zeroed
    # and the left half must not be padded with an extra n_prompts=6 frames.
    assert torch.all(seq[1, :, t_len // 2 + 1 :] == 0)
    assert torch.any(seq[1, :, : t_len // 2] != 0)


def test_aasist_backend_both_frontends_batch_safe():
    torch.manual_seed(7)
    x = torch.randn(3, 64, 40)

    gram_backend = AASISTBackend(in_channels=64, use_cnn_frontend=False)
    cnn_backend = AASISTBackend(in_channels=64, use_cnn_frontend=True)

    out_gram = gram_backend(x)
    out_cnn = cnn_backend(x)

    assert out_gram.shape == (3,)
    assert out_cnn.shape == (3,)

    out_cnn.sum().backward()
    assert any(p.grad is not None for p in cnn_backend.parameters())
