[English](README.en.md) | 简体中文

# Haas Subtitle Studio / HaasJaStudio

Windows 本地日语字幕 / 歌词生成器（v1.0）：基于 **third-intelligence/Haas-ja-v1.5**（GGUF：**sakasegawa/Haas-ja-v1.5-GGUF**）和修改版 **TransWithAI/Whisper-Vad-EncDec-ASMR-onnx**，输出 SRT / LRC / VTT / JSON（固定日语）。适用于日语 ASMR、JAV、动画、语音与歌曲等音视频。

**本项目代码与文档全程由 AI 编写（flash 4.1 1214）。**

**运行后端：语音识别使用 Vulkan，语音切分（VAD）使用 DirectML；不是 CUDA，也不需要 ROCm。**

**显卡兼容性**：64 位 Win10 1903+ / Win11；任何支持 Vulkan（识别）和 DX12/DirectML（VAD）的 Intel / AMD / NVIDIA 核显或独显均可 GPU 加速，不支持时自动回退 CPU。

## 功能

- 支持常见音频 / 视频格式，自动校正采样率异常导致的时间轴偏移
- 说话人 Focus：多参考音频对应多角色，可合并或分轨输出
- 双耳分轨：检测独立左右声道，分别识别后合并输出

详细说明见 [使用说明.md](使用说明.md)。

## 界面截图

![Haas Subtitle Studio 界面截图](docs/screenshot.png)

## 使用的开源项目

- [third-intelligence/Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) — 日语语音识别主模型
- [sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF) — Q8_0 量化模型
- [TransWithAI/Whisper-Vad-EncDec-ASMR-onnx](https://huggingface.co/TransWithAI/Whisper-Vad-EncDec-ASMR-onnx) — 语音活动检测（VAD）

## 对 Whisper-Vad-EncDec-ASMR-onnx 的修改

- 模型：删除 76 个 `Reshape` 节点的 `allowzero=1` 属性以兼容 DirectML；未改权重、结构和输入输出
- 推理：`vad_whisper.py` 用 NumPy 重写 log-Mel 特征提取，无需 PyTorch / Transformers；优先 DirectML、失败回退 CPU，并实现双阈值后处理和分块进度

## 快速使用

直接到 [Releases](https://github.com/mustssr/HaasJaStudio/releases) 下载压缩包，解压后运行 `Haas-ja\HaasSubtitleStudio.exe` 即可使用（已包含模型与运行时）。

也可以自行准备（不入库）：`speech-0.20.0/`、`models/` 下的模型、`tools/ffmpeg/` 下的 `ffmpeg.exe`。

- 打包版：双击 `HaasSubtitleStudio.exe`
- 源码：`pip install numpy onnxruntime-directml` 后运行 `python haas_tk.py`
- 打包：`pip install pyinstaller pillow` 后运行 `python tools\build_package.py`

## 开源协议

- 本项目代码采用 [MIT License](LICENSE)
- 上游项目：Haas-ja-v1.5 / Haas-ja-v1.5-GGUF 为 Apache-2.0，Whisper-Vad-EncDec-ASMR-onnx 为 MIT