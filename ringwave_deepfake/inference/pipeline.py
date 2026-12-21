from dataclasses import dataclass
import random
import time

import numpy as np
import torch

from ringwave_deepfake.audio.features import LFCCFrontend
from ringwave_deepfake.audio.vad import SAMPLE_RATE, VADGate
from ringwave_deepfake.audio.windowing import sliding_windows
from ringwave_deepfake.inference.session import CallSession, WindowVerdict
from ringwave_deepfake.models.stage1_lcnn import Stage1LCNN
from ringwave_deepfake.models.stage2_encoder import PromptedEncoder
from ringwave_deepfake.models.stage2_verifier import Stage2Verifier


@dataclass
class PipelineStats:
    """Per-call routing and latency telemetry for cascade monitoring."""

    windows_total: int = 0
    stage1_cleared: int = 0
    stage1_flagged: int = 0
    shadow_sampled: int = 0
    stage2_invoked: int = 0
    stage1_total_ms: float = 0.0
    stage2_total_ms: float = 0.0

    @property
    def stage2_routing_rate(self) -> float:
        return self.stage2_invoked / self.windows_total if self.windows_total else 0.0

    @property
    def avg_stage1_ms(self) -> float:
        return self.stage1_total_ms / self.windows_total if self.windows_total else 0.0

    @property
    def avg_stage2_ms(self) -> float:
        return self.stage2_total_ms / self.stage2_invoked if self.stage2_invoked else 0.0


class DeepfakePipeline:
    def __init__(
        self,
        tau1: float = 0.05,
        tau2: float = 0.5,
        shadow_sample_rate: float = 0.01,
        shadow_seed: int | None = None,
    ):
        if not (0.0 <= shadow_sample_rate <= 1.0):
            raise ValueError("shadow_sample_rate must be in [0, 1]")
        self.tau1 = tau1
        self.tau2 = tau2
        self.shadow_sample_rate = shadow_sample_rate
        self._rng = random.Random(shadow_seed)

        self.vad = VADGate()
        self.frontend = LFCCFrontend()
        self.stage1 = Stage1LCNN()

        encoder = PromptedEncoder(n_prompts=10, use_wavelet_prompts=False)
        self.stage2 = Stage2Verifier(encoder)

        self.stage1.eval()
        self.stage2.eval()
        self.last_stats: PipelineStats | None = None

    def process_call(self, call_id: str, waveform_i16_bytes: bytes) -> CallSession:
        """Process in-memory PCM int16 audio stream (never written to disk)."""
        session = CallSession(call_id=call_id)
        stats = PipelineStats()
        session.stats = stats
        self.last_stats = stats

        # 1. VAD Masking
        mask = self.vad.speech_mask(waveform_i16_bytes)
        frame_samples = self.vad.frame_samples

        # Convert bytes to tensor in-memory (DPDP / zero audio storage)
        waveform = (
            torch.from_numpy(np.frombuffer(waveform_i16_bytes, dtype=np.int16).copy()).float()
            / 32768.0
        )

        active_samples = []
        for i, is_speech in enumerate(mask):
            if is_speech:
                start = i * frame_samples
                end = start + frame_samples
                active_samples.append(waveform[start:end])

        if not active_samples:
            return session

        active_speech = torch.cat(active_samples).unsqueeze(0)

        # 2. Windowing
        windows = list(sliding_windows(active_speech))

        for win, start_sample, end_sample in windows:
            start_s = start_sample / SAMPLE_RATE
            end_s = end_sample / SAMPLE_RATE
            stats.windows_total += 1

            # 3. Stage 1 (LFCC + LCNN)
            t0 = time.perf_counter()
            with torch.no_grad():
                feat = self.frontend(win)
                logit1 = self.stage1(feat)
                p_fake1 = torch.sigmoid(logit1).item()
            stats.stage1_total_ms += (time.perf_counter() - t0) * 1000.0

            if p_fake1 < self.tau1:
                stats.stage1_cleared += 1
                session.record(WindowVerdict(start_s, end_s, 1, "clear", p_fake1))

                # Shadow-sampling lane: monitor Stage 1 false-negative rate in production
                if self.shadow_sample_rate > 0.0 and self._rng.random() < self.shadow_sample_rate:
                    t1 = time.perf_counter()
                    with torch.no_grad():
                        logit2 = self.stage2(win)
                        p_fake2 = torch.sigmoid(logit2).item()
                    stats.stage2_total_ms += (time.perf_counter() - t1) * 1000.0
                    stats.shadow_sampled += 1
                    stats.stage2_invoked += 1
                    shadow_label = "verified-fake" if p_fake2 >= self.tau2 else "verified-genuine"
                    session.record(
                        WindowVerdict(start_s, end_s, 2, shadow_label, p_fake2, shadow=True)
                    )
            else:
                stats.stage1_flagged += 1
                stats.stage2_invoked += 1
                # 4. Stage 2 (Prompted XLSR + AASIST)
                t1 = time.perf_counter()
                with torch.no_grad():
                    logit2 = self.stage2(win)
                    p_fake2 = torch.sigmoid(logit2).item()
                stats.stage2_total_ms += (time.perf_counter() - t1) * 1000.0

                if p_fake2 < self.tau2:
                    verdict = WindowVerdict(start_s, end_s, 2, "verified-genuine", p_fake2)
                else:
                    verdict = WindowVerdict(start_s, end_s, 2, "verified-fake", p_fake2)
                session.record(verdict)

        return session
