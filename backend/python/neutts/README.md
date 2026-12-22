# NeuTTS backend

This backend serves the NeuTTS 2.0 model family through LocalAI's gRPC TTS
interface:

- **NeuTTS Mini 1** (`engine:mini`, default) — ~37M parameters, nine languages
  (en, fr, de, es, pt, it, ko, zh, ja), 22 built-in voices, voice cloning and
  streaming. Runs on the package's bundled CPU runtime; no PyTorch needed.
- **NeuTTS-2E** (`engine:2e`) — ~236M parameters, English, four speakers
  (`emily`, `paul`, `sophie`, `steven`) and seven emotions (`angry`,
  `disgusted`, `fearful`, `happy`, `neutral`, `sad`, `surprised`). Uses
  PyTorch (CPU, CUDA, ROCm, Intel XPU or MPS depending on the backend image).
- **NeuTTS-Air / NeuTTS-Nano** (`engine:legacy`) — the earlier models,
  still available in `neutts` 2.0 through the torch extra. Voice cloning
  uses a reference audio file plus its `ref_text`.

The model repositories on Hugging Face are gated. Accept the terms on the
model page and expose a read token to the LocalAI process, for example with
`HF_TOKEN=...` in its environment (the `hf_token` model option is also
accepted). The model files are downloaded and cached by `neutts` on first
load.

## Install without Docker

From a LocalAI source checkout:

```bash
make -C backend/python/neutts install
local-ai --external-grpc-backends "neutts:$(pwd)/backend/python/neutts/run.sh"
```

The install pulls `neutts[torch]==2.0.0` with the matching PyTorch wheels
for the selected build profile. Pick the profile with `BUILD_TYPE` before
installing (CPU is the default):

```bash
# CPU (also used for NeuTTS Mini 1 on any machine)
bash install.sh

# NVIDIA CUDA 12 / 13 (driver dependent)
BUILD_TYPE=cublas CUDA_MAJOR_VERSION=12 bash install.sh
BUILD_TYPE=cublas CUDA_MAJOR_VERSION=13 bash install.sh

# AMD ROCm (e.g. Radeon 890M with ROCm)
BUILD_TYPE=hipblas bash install.sh

# Intel XPU
BUILD_TYPE=intel bash install.sh

# macOS Metal
BUILD_TYPE=mps bash install.sh
```

There is no Vulkan profile: NeuTTS Mini 1 runs on its own CPU runtime, and
NeuTTS-2E / legacy models use PyTorch, which has no Vulkan backend. On a
Radeon 890M without ROCm, use the CPU profile for Mini 1; use the hipblas
profile for NeuTTS-2E if ROCm is available.

## Model configuration

NeuTTS Mini 1:

```yaml
name: neutts-mini-1
backend: neutts
parameters:
  model: ""
known_usecases:
  - tts
options:
  - engine:mini
  - model_id:neuphonic/neutts-mini-1
  - voice:amelia
  - language:en
```

NeuTTS-2E:

```yaml
name: neutts-2e
backend: neutts
parameters:
  model: ""
known_usecases:
  - tts
options:
  - engine:2e
  - model_id:neuphonic/neutts-2e
  - voice:emily
  - emotion:neutral
```

To use a local folder instead of a Hugging Face repository, omit `model_id`
and point `parameters.model` at the folder (absolute, or relative to
LocalAI's models directory). The backend selects `mini` when the model name
contains `neutts-mini`, `2e` when it contains `2e`, and `legacy` for
`neutts-air` / `neutts-nano`; set `engine` explicitly to override.

## Options

Common options: `engine` (`mini`, `2e`, `legacy`), `model_id` (Hugging Face
repo ID or local folder), `voice`/`speaker`, `language`, `seed`, `warmup`
(`true` to warm up after loading), `hf_token`.

Mini options: `n_threads`, `neural_engine` (`background`, `wait`, `off`),
`watermark` (`true` to add the Perth watermark), `telemetry` (off by default).

NeuTTS-2E and legacy options: `device` / `backbone_device` / `codec_device`,
`codec_repo` (default `neuphonic/neucodec`), `emotion`, `temperature`,
`top_k`. Legacy models also need `ref_text` (and `audio_path` or a reference
recording via `voice`).

Per-request `params` override the static options: `emotion`, `temperature`,
`top_k`, `ref_text` (transcript for voice cloning), `voice_language`.

## Voices and voice cloning

Mini 1 ships with 22 voices: `amelia`, `oscar` (en); `jonas`, `lena`, `felix`
(de); `lucia`, `carmen`, `diego` (es); `camille`, `chloe`, `louis` (fr);
`giulia`, `marco` (it); `haruka`, `kenji` (ja); `minji`, `junho` (ko);
`rafael`, `beatriz` (pt); `wei`, `mei`, `hao` (zh). Without `voice`, the
model picks the first voice of the request language.

For voice cloning on Mini, pass a 5–8 second mono recording as `voice`
(a path to a `.wav` file, or a previously saved `.mtv` voice) and put its
exact transcript in `params.ref_text` (or the `ref_text` option). The first
clone downloads the ~50 MB voice encoder. Japanese needs the ~107 MB
dictionary, which `neutts` downloads the first time `ja` is used.

## Streaming

Set `stream` to `true` on `/v1/audio/speech` to receive chunked mono PCM16
audio. Streaming is native for NeuTTS Mini 1; NeuTTS-2E streams with its
GGUF variant and legacy models stream with GGUF backbones.

```bash
curl -N http://localhost:8080/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"model":"neutts-mini-1","input":"Hello. How are you?","voice":"amelia","language":"en","stream":true}' \
  -o speech.wav
```

NeuTTS Mini 1 speaks at most 30 seconds per call; split longer text into
shorter calls. The backend image contains the runtime, not the model weights.
