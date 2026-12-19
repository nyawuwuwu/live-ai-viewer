# 本地语音模型与校验说明（SenseVoiceSmall / Silero VAD）

本仓库内置了基于 ONNX Runtime 与 `sherpa-onnx` 的语音切片与识别基座（[asr_sensevoice.py](../src/live_ai_viewer/perception/asr_sensevoice.py)、[audio_slicer.py](../src/live_ai_viewer/perception/audio_slicer.py)），用于支撑 [Roadmap T1](../ROADMAP.md#1-本机-gpu-实时听声--副语言情绪与歌回感知p0--t1) 的**本机 GPU 零费用实时听声与副语言情绪/笑声/唱歌感知**。

本仓库不包含模型权重文件，程序也不会私自下载权重。请自行准备以下校验匹配的文件并放在项目目录外或 `.runtime/` 下（切勿提交到 Git）。

## 依赖安装与权重校验清单

安装可选媒体依赖：`python -m pip install -e ".[media]"`

| 资源文件 | 可信上游来源与协议 | SHA-256 校验值 |
| --- | --- | --- |
| Silero VAD v6.2.3 `silero_vad.onnx` | [Official Silero release](https://github.com/snakers4/silero-vad/releases/tag/v6.2.3)（commit `5cd7945676eb32225748052e2e6a0580e4686a08`，MIT License，官方 [PyPI wheel](https://pypi.org/project/silero-vad/6.2.3/) 中 `silero_vad/data/silero_vad.onnx` 同字节） | `1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3` |
| SenseVoiceSmall `model.int8.onnx` + `tokens.txt` | [k2-fsa exporter revision `2365bae`](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/tree/2365baeacb507f821a0c8120fcee3d484dba7a07)（需配对获取同修订版；权重受 [FunASR Model License v1.1](https://raw.githubusercontent.com/modelscope/FunASR/main/MODEL_LICENSE) 约束） | `model.int8.onnx`: `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51`<br/>`tokens.txt`: `f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc` |

使用 PowerShell 校验文件哈希：

```powershell
Get-FileHash -Algorithm SHA256 path\to\model.int8.onnx, path\to\tokens.txt
```

## 当前状态与说明

- [asr_sensevoice.py](../src/live_ai_viewer/perception/asr_sensevoice.py) 已内置上述 `model.int8.onnx` 与 `tokens.txt` 的强 SHA-256 校验与 16kHz 单声道 PCM16 WAV 格式检查，当前单测使用注入桩验证协议与校验边界；
- 下一步将通过 `LocalAudioTranscriber` 插件将其接入桌面工作台 `audio_mode="local"`，启用 CUDA 推理并保留 SenseVoice 原生情绪与声音事件标签（`[开心]`、`[大笑]`、`[哭腔]`、`[叹气]`、`[BGM]`）。
