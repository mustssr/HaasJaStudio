[简体中文](README.md) | English

# Haas Subtitle Studio / HaasJaStudio

Windows local Japanese subtitle / lyrics generator (v1.0): based on **third-intelligence/Haas-ja-v1.5** (GGUF: **sakasegawa/Haas-ja-v1.5-GGUF**) and a modified **TransWithAI/Whisper-Vad-EncDec-ASMR-onnx**, outputs SRT / LRC / VTT / JSON (Japanese only). For Japanese ASMR, JAV, anime, speech and songs.

**This project's code and documentation were written entirely by AI (flash 4.1 1214).**

**Runtime backends: speech recognition uses Vulkan; voice activity detection (VAD) uses DirectML — not CUDA, and no ROCm required.**

**GPU compatibility**: 64-bit Windows 10 (1903+) / Windows 11; any Intel / AMD / NVIDIA integrated or discrete GPU supporting Vulkan (ASR) and DX12 / DirectML (VAD) can use GPU acceleration; unsupported drivers fall back to CPU automatically.

## Features

- Supports common audio / video formats, automatically corrects timeline offset caused by abnormal sample-rate metadata
- Speaker Focus: multiple reference clips map to multiple characters; outputs can be merged or split per character
- Binaural split: detects independent left / right channels, recognizes them separately and merges the output

See [使用说明.md](使用说明.md) for details (Chinese).

## Screenshot

![Haas Subtitle Studio screenshot](docs/screenshot.png)

## Open-source projects used

- [third-intelligence/Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) — main Japanese ASR model
- [sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF) — Q8_0 quantized model
- [TransWithAI/Whisper-Vad-EncDec-ASMR-onnx](https://huggingface.co/TransWithAI/Whisper-Vad-EncDec-ASMR-onnx) — voice activity detection (VAD)

## Modifications to Whisper-Vad-EncDec-ASMR-onnx

- Model: removed the `allowzero=1` attribute from 76 `Reshape` nodes for DirectML compatibility; weights, structure and inputs/outputs are unchanged
- Inference: `vad_whisper.py` rewrites log-Mel feature extraction in NumPy, without PyTorch / Transformers; prefers DirectML and falls back to CPU, with dual-threshold post-processing and chunked progress

## Quick start

Download the archive from [Releases](https://github.com/mustssr/HaasJaStudio/releases), extract it, and run `Haas-ja\HaasSubtitleStudio.exe` (models and runtime are included).

Alternatively prepare these yourself (not tracked in the repo): `speech-0.20.0/`, models under `models/`, and `ffmpeg.exe` under `tools/ffmpeg/`.

- Packaged build: double-click `HaasSubtitleStudio.exe`
- From source: `pip install numpy onnxruntime-directml`, then run `python haas_tk.py`
- Build package: `pip install pyinstaller pillow`, then run `python tools\build_package.py`

## License

- Project code is licensed under [MIT License](LICENSE)
- Upstream projects: Haas-ja-v1.5 / Haas-ja-v1.5-GGUF are Apache-2.0; Whisper-Vad-EncDec-ASMR-onnx is MIT