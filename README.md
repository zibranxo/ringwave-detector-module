<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11+"/>
  <img src="https://img.shields.io/badge/PyTorch-2.x-EE4C2C?style=for-the-badge&logo=pytorch&logoColor=white" alt="PyTorch"/>
  <img src="https://img.shields.io/badge/HuggingFace-Transformers-FFD21E?style=for-the-badge&logo=huggingface&logoColor=black" alt="Transformers"/>
  <img src="https://img.shields.io/badge/WebRTC-VAD-333333?style=for-the-badge&logo=webrtc&logoColor=white" alt="WebRTC"/>
  <img src="https://img.shields.io/badge/License-Proprietary-red?style=for-the-badge" alt="License"/>
</p>

<h1 align="center">🔊 RingWave — Deepfake Detection Module</h1>

<p align="center">
  <strong>Real-time, two-stage cascade audio deepfake detector for live voice calls.</strong><br/>
  Built for the <a href="#">RingWave</a> internet audio calling platform — protecting users against AI voice cloning, impersonation fraud, and synthetic speech attacks during live conversations.
</p>

<p align="center">
  <a href="#-architecture-overview">Architecture</a> •
  <a href="#-two-stage-cascade">Cascade Design</a> •
  <a href="#-project-structure">Structure</a> •
  <a href="#-getting-started">Getting Started</a> •
  <a href="#-training">Training</a> •
  <a href="#-evaluation">Evaluation</a> •
  <a href="#-roadmap">Roadmap</a>
</p>

---

## 🎯 What is RingWave?

**RingWave** is a next-generation internet audio calling platform (Android + Web) that combines real-time voice communication over WebRTC with an AI-powered voice authenticity layer. During every call, each participant's audio stream is continuously analyzed by a server-side deepfake detection engine that surfaces live authenticity scores — classified as **Likely Real**, **Suspicious**, or **Likely Synthetic** — directly in the call UI.

This repository contains the **Deepfake Detection Module** — the core AI engine that powers RingWave's voice verification. It is designed as a standalone, modular Python package that integrates into RingWave's backend infrastructure via a message queue (RabbitMQ/Redis).

### The Problem

Voice cloning technology is now widely accessible. An attacker can clone a target's voice from seconds of public audio, then impersonate that person in a live phone call with high fidelity. Common fraud vectors include:

- 📞 **Family emergency scams** using cloned relative voices
- 💰 **Executive impersonation** to authorize financial transactions
- 🎭 **Fake customer support** calls using cloned brand voices
- 🔓 **Identity theft** through synthesized speech in verification calls

**No mainstream calling application provides a mechanism to identify synthetic voices during a live call.** RingWave changes that.

---

## 🏗 Architecture Overview

The detection module runs **entirely server-side** within RingWave's infrastructure. Audio is tapped from the SFU media server, analyzed in real-time, and scores are pushed back to clients via Socket.io — the audio stream itself is never stored.

```mermaid
flowchart TB
    User[End User] --> Android[Android App]
    User --> Web[Web Dashboard - React]

    subgraph ClientLayer[Client Layer]
        Android
        Web
    end

    subgraph BackendLayer[Backend Layer - AWS ECS Fargate]
        SignalingAPI[Signaling and REST API\nNode.js + Express + Socket.io]
        SFU[SFU Media Server\nMediasoup]
        AIService[AI Inference Service\nPython + FastAPI]
        Queue[Message Queue\nRabbitMQ]
        Cache[Cache and Session\nRedis]
        TURN[TURN Server\nCoturn on EC2]
    end

    subgraph DataLayer[Data Layer]
        MongoDB[(MongoDB Atlas\nReplica Set)]
        S3[(AWS S3\nAvatars and static assets)]
    end

    Android -->|WSS Socket.io| SignalingAPI
    Web -->|WSS Socket.io| SignalingAPI

    Android -->|WebRTC DTLS-SRTP| SFU
    Web -->|WebRTC DTLS-SRTP| SFU

    SignalingAPI --> Cache
    SignalingAPI --> MongoDB
    SignalingAPI --> Queue

    SFU --> Queue
    Queue --> AIService
    AIService --> Queue
```

---

## ⚡ Two-Stage Cascade

The core innovation is a **cost-optimized two-stage cascade** that cuts GPU compute by ~90%. A lightweight CPU filter screens 100% of audio, routing only the ~5–10% of suspicious windows to a heavyweight GPU verifier.

```mermaid
flowchart TD
    A[Incoming call audio stream] --> B[VAD: WebRTC VAD, 30ms frames]
    B -->|silence/hold music| Z[Discard — no compute spent]
    B -->|active speech| C[Sliding window: 4s, 2s hop]
    C --> D["Stage 1 — LFCC-LCNN (CPU)\np_fake per window"]
    D -->|p < τ₁ · ~90-95% of windows| E[Verdict: clear]
    D -->|p ≥ τ₁ · ~5-10% of windows| F[Queue: Redis/Kafka]
    F --> G["Stage 2 — Prompt-Tuned XLSR-53 + AASIST (GPU)\np_fake per window"]
    G -->|p < τ₂| H[Verdict: verified-genuine]
    G -->|p ≥ τ₂| I[Verdict: verified-fake]
    E --> J[Call Session Aggregator]
    H --> J
    I --> J
    J --> K[Forensic log — every window, never debounced]
    J --> L["Live alert policy (debounced)"]
    L -->|threshold met| M[Surface in-call warning]
```

### Stage 0 — Preprocessing & Windowing

| Component | Detail |
|---|---|
| **VAD** | WebRTC VAD, 30 ms frames, aggressiveness 2 |
| **Windowing** | 4.0 s sliding windows, 2.0 s hop (50% overlap) |
| **Minimum window** | 1.5 s (shorter tails are dropped, never zero-padded) |
| **Normalization** | DC offset removed, peak-normalized to 0.95, resampled to 16 kHz mono |

### Stage 1 — High-Recall CPU Filter (LFCC-LCNN)

The **gatekeeper**. Runs on every window of every call on CPU. Its only job: almost never miss a fake.

| Property | Value |
|---|---|
| **Features** | 60-dim LFCC + Δ + ΔΔ (3 channels, like RGB) |
| **Model** | LCNN with Max-Feature-Map (MFM) activation |
| **Parameters** | ~0.2–0.6M |
| **Inference** | < 5–15 ms per 4s window (CPU) |
| **Threshold** | τ₁ = 0.05 (runtime-configurable, targets ~7–10% flag rate) |
| **Loss** | BCEWithLogitsLoss with pos_weight class balancing |

### Stage 2 — High-Precision GPU Verifier (XLSR-53 + AASIST)

The **expert**. Only sees the ~5–10% of windows that Stage 1 flags as suspicious.

| Property | Value |
|---|---|
| **Encoder** | Frozen Wav2Vec2-XLSR-53 (300M params) with Deep Prompt Tuning |
| **Ablation Target** | AI4Bharat IndicWav2Vec (40 Indian languages, MIT-licensed) |
| **Prompt Tuning** | 10 learnable prompts injected at every transformer layer (VPT-deep pattern) |
| **Backend** | AASIST graph-attention network (GAT + HtrgGAT + readout pooling) |
| **Adapter** | Linear(1024 → 64) per-frame projection |
| **AASIST Feed** | Full frame-level sequence `(B, 64, T)` — **not** a pooled vector |
| **Spectral Branch** | L2-normalized channel-correlation Gram matrix (Phase 1 validated fix) |
| **Inference** | ~30–100 ms per window (GPU, fp16) |
| **Trainable params** | Prompts + adapter + AASIST head only (~458× fewer than full fine-tuning) |

> **Critical architectural fix (Phase 1):** The AASIST backend receives the full frame-level hidden-state sequence from the SSL encoder, not a single pooled vector. This preserves the temporal graph structure that AASIST's dual spectro-temporal attention was designed to exploit. The spectral branch uses an L2-normalized Gram matrix instead of a CNN front-end, providing permutation-invariant channel-correlation features. Both decisions were validated with gradient-isolation tests confirming zero gradient leakage into padded regions.

---

## 🔔 Call Session Aggregation & Alerting

The detection module doesn't just classify windows — it manages the full lifecycle of a live call's authenticity assessment.

```python
# Two separate policies, deliberately not the same logic:

# 1. FORENSIC RECORD (never debounced)
#    Every window verdict is logged. This is the data that
#    hard-negative mining and post-call review depend on.

# 2. LIVE IN-CALL ALERT (debounced)
#    Requires ≥2 verified-fake windows within a rolling 10s span
#    OR a single window with p_fake > 0.9
#    before surfacing a warning to the user.
```

| Policy | Behavior |
|---|---|
| **Forensic log** | Append-only. Every window, every verdict, every score. Never debounced. |
| **Live alert** | ≥ 2 `verified-fake` windows in rolling 10 s **OR** single score > 0.9 |
| **Call-level verdict** | Any single `verified-fake` window → entire call flagged (no averaging) |
| **Shadow sampling** | 1% of `clear` windows randomly routed to Stage 2 for FN monitoring |

---

## 📂 Project Structure

```
ringwave_deepfake/
├── audio/
│   ├── vad.py                  # WebRTC VAD wrapper — 30ms frame speech detection
│   ├── windowing.py            # 4s sliding window with 2s hop + peak normalization
│   └── features.py             # LFCCFrontend — 60-dim LFCC + delta + delta-delta
│
├── models/
│   ├── mfm.py                  # Max-Feature-Map activation (channel-wise competitive max)
│   ├── stage1_lcnn.py          # Stage1LCNN — LFCC-fed LCNN classifier
│   ├── stage2_encoder.py       # PromptedEncoder — frozen XLSR-53 with deep prompt tuning
│   ├── stage2_verifier.py      # Stage2Verifier — encoder + adapter + AASIST, with mask handling
│   ├── aasist_backend.py       # Full AASIST backend — GAT, HtrgGAT, Pool layers (vendored)
│   └── aasist_backend_impl.py  # AASIST graph layer implementations
│
├── training/
│   ├── train_stage2.py         # Stage 2 training loop with encoder ablation support
│   ├── datasets.py             # PyTorch Dataset/DataLoader with variable-length collation
│   └── losses.py               # BCE loss (OC-Softmax reserved for Phase 2b)
│
├── inference/
│   ├── pipeline.py             # End-to-end: waveform → VAD → window → Stage 1 → Stage 2
│   └── session.py              # CallSession aggregator — forensic log + debounced alerts
│
└── configs/
    └── stage2.yaml             # Encoder choice, prompt count, training hyperparameters
```

---

## 🚀 Getting Started

### Prerequisites

- Python 3.11+
- PyTorch 2.x with CUDA support (for Stage 2 GPU inference)
- `transformers` (HuggingFace, for Wav2Vec2 / IndicWav2Vec)
- `torchaudio`
- `webrtcvad-wheels`
- `pyyaml`

### Installation

```bash
git clone https://github.com/your-org/ringwave.git
cd ringwave

# Create a virtual environment
python -m venv .venv
.venv\Scripts\activate  # Windows
# source .venv/bin/activate  # Linux/macOS

# Install dependencies
pip install torch torchaudio transformers webrtcvad-wheels pyyaml tqdm
```

### Quick Smoke Test

```python
import torch
from ringwave_deepfake.models.stage1_lcnn import Stage1LCNN
from ringwave_deepfake.audio.features import LFCCFrontend

# Stage 1: LFCC → LCNN
frontend = LFCCFrontend()
model = Stage1LCNN()

waveform = torch.randn(1, 64000)  # 4 seconds @ 16kHz
features = frontend(waveform)      # (1, 3, ~398, 60)
logit = model(features)            # (1,) raw logit
print(f"Stage 1 logit: {logit.item():.4f}")
print(f"Stage 1 params: {sum(p.numel() for p in model.parameters()):,}")
```

---

## 🏋️ Training

### Stage 2 Training (Encoder Ablation)

The training script supports swapping encoders for the XLSR-53 vs. IndicWav2Vec ablation by editing `configs/stage2.yaml`:

```yaml
model:
  encoder: "facebook/wav2vec2-large-xlsr-53"  # or "AI4Bharat/IndicWav2Vec"
  n_prompts: 10
  use_wavelet_prompts: false
  hidden_size: 1024
  aasist_channels: 64
  use_cnn_frontend: false

training:
  batch_size: 8
  learning_rate: 0.001
  epochs: 50
  patience: 15
  weight_decay: 1e-5
```

```bash
# Run training (requires data in data/ directory)
python -m ringwave_deepfake.training.train_stage2
```

### Data Pipeline

Place your datasets in the following structure:

```
data/
├── genuine/
│   ├── kathbath/       # AI4Bharat Kathbath
│   ├── indicvoice/     # AI4Bharat IndicVoices
│   ├── shrutilipi/     # AI4Bharat Shrutilipi
│   └── m-ailabs/       # M-AILABS Hindi
└── synthetic/
    └── mlaad/          # MLAAD Hindi slice
```

> **Note:** The genuine corpora (AI4Bharat Kathbath, IndicVoices, Shrutilipi) and synthetic corpus (MLAAD) are gated datasets on HuggingFace and require manual access requests. See the [data pipeline documentation](md/mine/ringwave_02_Technical_Specification_Document.md) for details.

---

## 📊 Evaluation

### Metrics

The evaluation protocol reports metrics **disaggregated** — never a single blended number:

| Dimension | Breakdown |
|---|---|
| **Language** | Hindi · English · Hinglish (code-switch) |
| **Condition** | Clean · Telephony-degraded (codec + noise + bandpass) |
| **Generator** | Per TTS/voice-cloning system |

**Primary metric:** Equal Error Rate (EER) per language × condition × generator.

**Generalization test:** The held-out test set contains fakes from at least one generator **not used during training** — this is what measures generalization rather than memorization.

### Performance Targets

| Metric | Target |
|---|---|
| Stage 1 inference (CPU) | < 5–15 ms / 4s window |
| Stage 2 inference (GPU, fp16) | ~30–100 ms / window |
| Total latency, flagged window | ~50–140 ms |
| Total latency, non-flagged window | ~10–25 ms |
| First authenticity score | < 5 s from speech start |
| Score update frequency | Every 1–2 s |
| Stage 1 flag rate | ~7–10% of windows → Stage 2 |
| GPU compute reduction | ~90% vs. single-stage GPU |

---

## 🔐 Security & Privacy

- **Zero audio storage.** Call audio is analyzed in-memory and never written to disk. Only score metadata and timestamps are persisted in detection logs.
- **DTLS-SRTP** encrypted media transport (WebRTC standard).
- **WSS/HTTPS** for all signaling and API traffic.
- **Indian DPDP Act 2023** compliance — explicit user consent for voice stream analysis at registration.
- **Shadow sampling** (1% random `clear` windows → Stage 2) for continuous false-negative monitoring without storing audio.

---

## 🔌 Integration with RingWave Platform

The detection module plugs into the broader RingWave architecture through a message queue interface:

```mermaid
flowchart LR
    subgraph SFU[SFU Media Server]
        Producer[Audio Producer\nper participant]
        PlainT[PlainTransport\naudio tap]
        Chunker[Chunker\n1.5 s / 0.5 s hop]
    end

    subgraph MQ[RabbitMQ]
        AudioQ[(detection.audio\n.sessionId\n.participantId)]
        ScoreQ[(detection.scores\n.sessionId\n.participantId)]
    end

    subgraph AIService[Python AI Inference Service]
        Consumer[Queue Consumer]
        Preprocess[Preprocess\n16 kHz PCM → LFCC]
        Model[AASIST Model\nONNX Runtime INT8]
        EMA[EMA Smoother\nα = 0.3]
        Classify[Threshold Classifier]
        Publisher[Score Publisher]
    end

    subgraph Backend[Signaling Server]
        ScoreConsumer[Score Consumer]
        Emitter[Socket.io Emitter\ndetection:score]
        AlertLogic[Alert Logic\n2 consecutive ≥ suspicious]
        LogWriter[Log Writer\non call end]
    end

    Producer --> PlainT --> Chunker --> AudioQ
    AudioQ --> Consumer --> Preprocess --> Model --> EMA --> Classify --> Publisher --> ScoreQ
    ScoreQ --> ScoreConsumer
    ScoreConsumer --> Emitter
    ScoreConsumer --> AlertLogic
    ScoreConsumer --> LogWriter
```

### Client-Side Detection UI

During active calls, the detection state is surfaced through:

| State | Badge | Color | Behavior |
|---|---|---|---|
| Analyzing... | `● Analyzing...` | Gray | Initial state, first 5 seconds |
| Likely Real | `● Likely real` | Green | Score < 0.35 |
| Suspicious | `⚠ Suspicious` | Amber | Score 0.35 – 0.65 |
| Likely Synthetic | `✕ Likely synthetic` | Red | Score > 0.65 |
| Alert Banner | Non-disruptive overlay | Red | 2 consecutive suspicious+ updates |

Post-call, users can review a **score timeline chart** showing the full detection history with threshold lines, peak/average scores, and a "Was this detection accurate?" feedback action for model improvement.

---

## 🗺 Roadmap

### Phase 1 — MVP ✅
> *Stage 0 + Stage 1 + Stage 2 + CallSession aggregation*

- [x] WebRTC VAD wrapper and sliding window preprocessing
- [x] LFCC frontend with delta + delta-delta features
- [x] Stage 1 LCNN with Max-Feature-Map activation
- [x] Frozen XLSR-53 encoder with deep prompt tuning (VPT-deep)
- [x] AASIST graph-attention backend (vendored from clovaai/aasist)
- [x] Gradient-verified padding mask (zero leak to padded samples)
- [x] L2-normalized Gram matrix spectral branch (replacing CNN front-end)
- [x] CallSession forensic logging + debounced live alert policy
- [x] End-to-end inference pipeline

### Phase 2a — Hindi/Indic Data & Encoder Ablation 🔄
> *Data pipeline + XLSR-53 vs. IndicWav2Vec comparison*

- [x] Training loop with encoder ablation support
- [x] Dataset scaffolding and variable-length collation
- [x] `stage2.yaml` configuration for encoder swap
- [ ] AI4Bharat corpora acquisition (Kathbath, IndicVoices, Shrutilipi)
- [ ] MLAAD Hindi slice integration
- [ ] Synthetic fake generation (XTTS-v2, Indic Parler-TTS, AI4Bharat TTS)
- [ ] Telephony augmentation pipeline (codec, noise, bandpass, RIR)
- [ ] Speaker-disjoint + generator-disjoint dataset splits
- [ ] Dual training run: XLSR-53 vs. IndicWav2Vec
- [ ] Per-language, per-condition EER comparison table

### Phase 2b — Advanced Features (Planned)
- [ ] Wavelet prompts (`use_wavelet_prompts=True`)
- [ ] OC-Softmax loss for asymmetric class distribution
- [ ] Stage 1 heterogeneous ensemble (LCNN + RawNetLite OR-logic)

### Phase 3 — Research Frontiers (Planned)
- [ ] WaveSP-Net / bidirectional Mamba backend swap
- [ ] TRACE-based sub-window splice localization
- [ ] Resolution-aware cross-scale-attention CNN evaluation
- [ ] Adversarial red-teaming for Stage 1

---

## 📖 Documentation

| Document | Description |
|---|---|
| [`ringwave-deepfake-architecture.md`](ringwave-deepfake-architecture.md) | Full architecture specification — the single source of truth |
| [`md/mine/ringwave_01_PRD_*.md`](md/mine/ringwave_01_PRD_Product_Requirements_Document.md) | Product Requirements Document |
| [`md/mine/ringwave_02_Technical_*.md`](md/mine/ringwave_02_Technical_Specification_Document.md) | Technical Specification |
| [`md/mine/ringwave_03_UI_UX_*.md`](md/mine/ringwave_03_UI_UX_Design_Document.md) | UI/UX Design Document |
| [`md/mine/ringwave_04_Project_Plan_*.md`](md/mine/ringwave_04_Project_Plan_Roadmap.md) | Project Plan & Roadmap |
| [`md/mine/ringwave_05_Diagrams.md`](md/mine/ringwave_05_Diagrams.md) | System architecture & flow diagrams |

### Research Inputs

The architecture was synthesized from four independent research reports, each independently verified:

| Source | Contribution |
|---|---|
| **ChatGPT deep research** | Broad landscape survey (LCNN, AASIST, SSL fine-tuning consensus) |
| **Gemini deep research** | Surfaced WPT-XLSR-AASIST, TRACE, resolution-aware CNN |
| **Claude report** | Strategic framing — cascade as cost-control, Stage 1 as security weak point |
| **DeepSeek draft architecture** | Initial system design (corrected in architecture spec §3.1) |

---

## ⚠️ Known Deviations & Open Questions

### Architectural Deviations from Spec

| Deviation | Rationale | Status |
|---|---|---|
| AASIST CNN front-end replaced by Gram matrix | Linear adapter output has no frequency-ordered structure; CNN's local-neighborhood prior is wrong for arbitrary channel ordering | Validated, Phase 1 |
| Prompt query mask copies audio query mask | Prevents prompt tokens from attending to padded audio keys (gradient leak fix) | Validated, Phase 1 |
| Output masking via `adaptive_avg_pool1d` | Prevents max-pooling from selecting non-zero padded outputs (positional embedding leak) | Validated, Phase 1 |

### Open Empirical Questions

These are genuine unknowns that require data to resolve:

1. **XLSR-53 vs. IndicWav2Vec** for Hindi/Indic anti-spoofing — no paper answers this
2. **Wavelet prompts** vs. plain prompt tuning on speech-only telephony data
3. **Real fake-call prevalence** in RingWave traffic — currently unknown
4. **159K-param resolution-aware CNN** reproducibility outside original evaluation

---

## 🛠 Tech Stack

| Layer | Technology |
|---|---|
| **AI Framework** | PyTorch 2.x, torchaudio |
| **SSL Encoder** | HuggingFace Transformers (Wav2Vec2) |
| **Graph Attention** | AASIST (vendored from clovaai/aasist) |
| **VAD** | WebRTC VAD (`webrtcvad-wheels`) |
| **Serving** | FastAPI / gRPC (planned) |
| **Queue** | RabbitMQ / Redis Streams |
| **Database** | MongoDB Atlas |
| **Deployment** | AWS ECS Fargate, Docker |
| **Android** | Kotlin, Jetpack Compose, MVVM |
| **Web** | React.js, WebRTC |
| **Media Server** | Mediasoup 3.x (SFU) |

---

## 📜 References

- Jung et al., "AASIST: Audio Anti-Spoofing Using Integrated Spectro-Temporal Graph Attention Networks," [arXiv:2110.01200](https://arxiv.org/abs/2110.01200)
- Xuan et al., "Detect All-Type Deepfake Audio: Wavelet Prompt Tuning," [arXiv:2504.06753](https://arxiv.org/abs/2504.06753)
- Xuan et al., "WaveSP-Net: Learnable Wavelet-Domain Sparse Prompt Tuning," [arXiv:2510.05305](https://arxiv.org/abs/2510.05305)
- Di Pierno et al., "End-to-end Audio Deepfake Detection from RAW Waveforms," [arXiv:2504.20923](https://arxiv.org/abs/2504.20923)
- "TRACE: Training-Free Partial Audio Deepfake Detection," [arXiv:2604.01083](https://arxiv.org/abs/2604.01083)
- AI4Bharat, IndicWav2Vec — [github.com/AI4Bharat/IndicWav2Vec](https://github.com/AI4Bharat/IndicWav2Vec)
- Zhang, Yu, Yu, "One-Class Learning Towards Generalized Voice Spoofing Detection" (OC-Softmax)

---

<p align="center">
  <sub>Built with 🔬 rigor — every architectural decision in this codebase has a documented rationale and a gradient-level validation.</sub>
</p>
