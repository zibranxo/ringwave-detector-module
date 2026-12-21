import torch
import torch.nn as nn
from transformers import Wav2Vec2Model

def build_haar_pair(n_prompts: int):
    """Fixed (non-trainable) Haar low/high-pass matrices, used only if
    use_wavelet_prompts=True. n_prompts must be even."""
    h = torch.zeros(n_prompts // 2, n_prompts)
    g = torch.zeros(n_prompts // 2, n_prompts)
    for i in range(n_prompts // 2):
        h[i, 2*i] = h[i, 2*i+1] = 2 ** -0.5
        g[i, 2*i], g[i, 2*i+1] = 2 ** -0.5, -2 ** -0.5
    return h, g

class PromptedEncoder(nn.Module):
    """Frozen SSL encoder (XLSR-53 or IndicWav2Vec) with VPT-deep prompt tuning.

    Fresh learnable prompt vectors are prepended at the input of every
    transformer encoder layer via a forward pre-hook and stripped back off by a
    forward post-hook so sequence length does not accumulate across layers and
    only frame-level audio hidden states leave the encoder.
    """

    def __init__(
        self,
        model_name: str = "facebook/wav2vec2-large-xlsr-53",
        n_prompts: int = 10,
        use_wavelet_prompts: bool = False,
        hidden: int | None = None,
        encoder: Wav2Vec2Model | None = None,
    ):
        super().__init__()
        self.encoder = (
            encoder if encoder is not None else Wav2Vec2Model.from_pretrained(model_name)
        )
        for p in self.encoder.parameters():
            p.requires_grad = False
        self.encoder.eval()

        n_layers = self.encoder.config.num_hidden_layers
        enc_hidden = self.encoder.config.hidden_size
        if hidden is not None and hidden != enc_hidden:
            raise ValueError(
                f"hidden={hidden} does not match encoder hidden_size={enc_hidden}"
            )
        hidden = enc_hidden

        if use_wavelet_prompts and n_prompts % 2 != 0:
            raise ValueError(
                f"n_prompts must be even when use_wavelet_prompts=True, got {n_prompts}"
            )

        self.n_prompts = n_prompts
        self.prompts = nn.Parameter(torch.randn(n_layers, n_prompts, hidden) * 0.02)
        self.use_wavelet_prompts = use_wavelet_prompts
        if use_wavelet_prompts:
            h, g = build_haar_pair(n_prompts)
            self.register_buffer("haar_low", h)
            self.register_buffer("haar_high", g)

        # Prompt tokens are injected per layer and stripped by the post-hook.
        self._n_tokens_per_layer = n_prompts * 2 if use_wavelet_prompts else n_prompts
        self._register_hooks()

    def train(self, mode: bool = True):
        super().train(mode)
        # Keep the frozen SSL backbone strictly in eval mode so dropout and
        # feature-norm behavior never drift during prompt tuning.
        self.encoder.eval()
        return self

    def _register_hooks(self):
        layers = self.encoder.encoder.layers

        def make_pre_hook(i):
            def pre_hook(module, args, kwargs):
                hidden_states = args[0]
                batch_size = hidden_states.size(0)
                prompt = self.prompts[i].unsqueeze(0).expand(batch_size, -1, -1)
                tokens = [prompt]
                if self.use_wavelet_prompts:
                    tokens.append(
                        (self.haar_low @ self.prompts[i])
                        .unsqueeze(0)
                        .expand(batch_size, -1, -1)
                    )
                    tokens.append(
                        (self.haar_high @ self.prompts[i])
                        .unsqueeze(0)
                        .expand(batch_size, -1, -1)
                    )
                full_prompt = torch.cat(tokens, dim=1)
                self._n_tokens_per_layer = full_prompt.size(1)

                new_hidden = torch.cat([full_prompt, hidden_states], dim=1)

                # Expand 4D attention mask (B, 1, d2, d3) to cover prepended prompt tokens.
                am = kwargs.get("attention_mask", None)
                if am is not None and am.dim() == 4:
                    b, head, d2, d3 = am.shape
                    new_am = am

                    if d3 > 1:
                        pad_value = True if am.dtype == torch.bool else 0.0
                        extra = torch.full(
                            (b, head, d2, self._n_tokens_per_layer),
                            pad_value,
                            dtype=am.dtype,
                            device=am.device,
                        )
                        new_am = torch.cat([extra, new_am], dim=3)

                    if d2 > 1:
                        # Prompt queries attend to the same valid keys as audio queries.
                        extra = new_am[:, :, 0:1, :].expand(
                            b, head, self._n_tokens_per_layer, new_am.size(3)
                        )
                        new_am = torch.cat([extra, new_am], dim=2)

                    kwargs["attention_mask"] = new_am

                return (new_hidden,) + args[1:], kwargs

            return pre_hook

        def make_post_hook():
            def post_hook(module, args, output):
                n_tok = self._n_tokens_per_layer
                if isinstance(output, tuple):
                    hidden_states = output[0]
                    return (hidden_states[:, n_tok:, :],) + output[1:]
                return output[:, n_tok:, :]

            return post_hook

        for i, layer in enumerate(layers):
            layer.register_forward_pre_hook(make_pre_hook(i), with_kwargs=True)
            layer.register_forward_hook(make_post_hook())

    def forward(
        self, waveform: torch.Tensor, attention_mask: torch.Tensor = None
    ) -> torch.Tensor:
        # waveform is raw audio (B, num_samples); returns audio frames (B, T, hidden).
        out = self.encoder(waveform, attention_mask=attention_mask)
        return out.last_hidden_state
