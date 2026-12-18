# Local-only audiovisual checks

## Check a local sample before running perception

Use a trusted, existing **local regular file** with a stable path on local
storage. Devices, live streams, playlists, URLs, UNC shares and OS-mapped
remote mounts are out of scope:

```sh
live-ai-viewer media-check --input sample.mkv
live-ai-viewer media-check --input audio-only.wav --tracks audio
live-ai-viewer media-check --input video-only.mkv --tracks video
```

The default checks both audio and video from the same file. Each selected
track must yield an initial PCM or JPEG sample using the existing FFmpeg
pipe. Unselected tracks are reported as not requested, not missing. Files over
128 MiB are refused; startup decode has a 12-second deadline followed by bounded
child cleanup. JSON gives track statuses, a diagnostic and a short message;
exit 0 means the requested checks succeeded and exit 2 means they did not.
A successful prefix is **not** a check of the whole file, voice activity,
audio quality, camera/microphone readiness, live playback, or synchronization.

This command needs FFmpeg/ffprobe with the fd protocol. It does not need the
optional model libraries or model weights, run inference, or print or save
media contents. To separately configure trusted local models and run VAD/ASR,
use the explicit `perceive` diagnostic below.

Install the optional project media dependencies (`pip install -e '.[dev,media]'`) and FFmpeg/ffprobe with the `fd` input protocol. They are system dependencies and not shipped in this repository. Run `live-ai-viewer perceive --help` for the local file and model-path options. The command only outputs aggregate diagnostics. It never connects to a live room, captures a device, submits a platform action, or silently substitutes a fake recognizer. Use a local, consented or synthesized test file, not a URL, playlist or private third-party recording.

- **Text only:** no decoder and no audiovisual attachments. **ASR + vision:** VAD filters silence, a local recognizer transcribes approved speech windows, and a compatible model may receive bounded text and a filtered frame, **not** raw audio. **Omni:** only a VAD-selected speech clip and an eligible image are forwarded. Vision and audio support must be explicitly declared. A downgrade from omni to local ASR must be explicitly enabled; never silently switch to an outside speech API.
- A single long-running FFmpeg process emits 16 kHz mono PCM and small JPEGs; a bounded local ffprobe timing preflight for video preserves the source timeline. A delayed audio track stays silent until its actual onset. Frames before the start of a delayed video track are not invented. Not every observation becomes a model input: unchanged frames are filtered; a frame must not come from the future or another room. At most four spoken clips wait for lagging video; on overflow/EOF an utterance can legitimately have no frame.
- **Weights are not part of this MIT repo.** Silero's pinned ONNX artifact and the separate SenseVoiceSmall int8 conversion must be supplied locally. Follow each upstream license; do not rename or redistribute weights just because the application code is MIT. A missing dependency, corrupt model, or failed ASR run is not a successful transcription.
- Tests use a local artificially generated media clip covering silence, speech, visual scene changes and timestamp offsets. A genuine Silero inference on synthetic speech and silence is different from tests that inject an ASR fixture or a model network substitute. Never report ASR accuracy, model quality or live-service performance from the latter. Use the [separate evaluation protocol](text-model-evaluation.md) for real model response quality.

For a short, locally authorized diagnostic with **no** online API access:

```sh
live-ai-viewer perceive --input sample.mkv --silero-model /local/models/silero_vad.onnx --mode omni_direct --vision
live-ai-viewer perceive --input sample.mkv --silero-model /local/models/silero_vad.onnx --sensevoice-model /local/models/model.int8.onnx --sensevoice-tokens /local/models/tokens.txt --vision
```

The two commands print counts, not transcripts or image/audio bytes. Omni here counts selected payloads, **not** remote model calls. The example paths are placeholders for operator-controlled assets; the CLI will not download or silently replace them.


## Verify the SenseVoice model and vocabulary together

The supported CPU int8 conversion is the [2024-07-17 k2-fsa build](https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html).
Use **both unmodified files** from [the maintainer’s pinned revision `2365baeacb507f821a0c8120fcee3d484dba7a07`](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/tree/2365baeacb507f821a0c8120fcee3d484dba7a07).
The model SHA-256 is published in the upstream weight pointer; the token SHA-256 is computed over the raw file at that same revision.

| File | SHA-256 |
| --- | --- |
| `model.int8.onnx` | `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51` |
| `tokens.txt` (315,894 bytes) | `f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc` |

Download the vocabulary as bytes, not a copy of its web preview. Text editors can change its line endings.
The application checks both files before loading the native recognizer. Matching hashes identify the supported assets; they are not evidence of a successful speech test.

## Optional local-file inference smoke

`perceive` still calls no model. For a one-shot check of the playback → perception →
proposal path, use an approved short **local** file and an OpenAI-compatible model
server you control:

```sh
live-ai-viewer local-propose --allow-local-model --input synthetic.wav \
  --endpoint http://127.0.0.1:8097/v1 --model LOCAL_MODEL \
  --silero-model silero_vad.onnx --sensevoice-model model.int8.onnx --sensevoice-tokens tokens.txt
```

Only a literal IPv4/IPv6 loopback URL is accepted. This checks the approved bundled
小橘 template and refuses a missing or modified copy. ASR text alone is the default;
`--vision` additionally permits at most one bounded JPEG per request, selected
from the same local speech unit at or before a current ASR transcript ending.
A transcript's text must still contain a base letter or number after bounded
prompt projection. An unpaired, stale, or foreign-room frame cannot be sent;
`requests_with_image` counts completed requests that actually serialized a JPEG,
not the number of frames a decoder sampled. Neither mode sends WAVs, credentials,
or platform actions. Use a server you control: it may log or relay
what it receives. Input is capped at 64 MiB, 60 decoded seconds and eight speech
requests. Media processing fails closed on its time budget, checked between
synchronous native calls; individual HTTP requests have a 15-second deadline.
Inspect local suggestions with `--show-proposals`, or keep an audit with
`--audit-dir` pointing to an existing private directory. Only completed runs are
kept; this check does not establish real-room access or text quality.

## 本机模型预检（不读取媒体）

如果只想先核对端口、模型名和文本回复格式，不必配置 FFmpeg、语音模型或素材。启动你控制的本机模型服务后，替换以下端口与模型名：

```sh
live-ai-viewer local-model-check --allow-local-model --endpoint http://127.0.0.1:8097/v1 --model LOCAL_MODEL
```

仅接受 `http://127.0.0.1:端口/v1` 或 `http://[::1]:端口/v1`。明确同意后，向 [llama.cpp 文档中的 OpenAI-compatible Chat Completions 路由](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#post-v1chatcompletions-openai-compatible-chat-completions-api) 发一个固定的中性文本请求，最多请求 96 个生成 token，本机等待最多 10 秒。不会读取媒体、凭据、配置或数据库，不扫描端口，不使用代理或跟随重定向，不重试，只打印结果分类。超时关闭的是本机请求，不能保证服务端停止计算。只应选择你信任的服务：回环地址并不能保证该服务不会记录或转发请求。

- `validated_reply`（退出码 0）：服务回了指定的模型名和请求的简短 JSON 静默建议。这不验证实际权重、输出质量、运行稳定性或媒体能力。
- `decision_format_unconfirmed`：收到普通文本或其他输出，但未验证这次 JSON 建议格式。`model_unconfirmed`：响应未原样返回所选模型名；检查服务配置的报告名或别名。
- `unavailable` / `timeout`：连接失败或在限时内没有得到响应。`http_auth_rejected`：服务拒绝无凭据请求；本命令不提供密钥。`http_rejected`：其他 HTTP 拒绝，不能仅凭结果确定路由、模型名或加载状态。`protocol_invalid`：回复未符合有界文本协议，例如截断、非 JSON 类型、错误字段与成功结果并存或超限。`invalid_input`：参数不合法或未明确同意；没有发请求。以上均为退出码 2。

默认只测试 OpenAI-compatible 文本请求。如果你已经运行了 [支持 Anthropic-compatible Messages 的本机服务](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#post-v1messages-anthropic-compatible-messages-api)，可以显式切换协议：

```sh
live-ai-viewer local-model-check --allow-local-model --protocol anthropic_messages --endpoint http://127.0.0.1:8097/v1 --model LOCAL_MODEL
```

此模式只向同一个回环地址的 `/v1/messages` 发一次非流式纯文本请求，使用 [Anthropic 版本头](https://platform.claude.com/docs/en/api/versioning) `2026-10-21`；不会回退到 OpenAI 路由。协议只能选一次；同一回复同时带有两套协议的消息时，预检不通过。正常完成必须是一条 assistant 消息中的一段纯文本，不接受工具、思考块或截断输出。明确的同模型拒绝显示 `model_refused`（退出码 2），不重试、不切换模型，也不打印原因。命令不使用密钥，也不支持托管 Anthropic；需要密钥的服务不能通过此命令，不建议为预检关闭认证。支持情况因本机服务构建而异。这不会配置实际模型流程，也不验证 Gemini、图像或音频。

### 用本机 Anthropic-compatible 服务审阅录音文字

如果你的本机服务支持 `/v1/messages`，可显式切换已有的单文件流程；不选协议仍默认 OpenAI-compatible。

```sh
live-ai-viewer local-propose --allow-local-model --protocol anthropic_messages \
  --input synthetic.wav --endpoint http://127.0.0.1:8097/v1 --model LOCAL_MODEL \
  --silero-model silero_vad.onnx --sensevoice-model model.int8.onnx --sensevoice-tokens tokens.txt
```

这条路线只发送本地识别得到的有界文字，以及既有的小橘人设和提案规则。不会发送录音、画面、文件路径或凭据；不能加 `--vision`。只接受明确批准的本机文件和受你控制的回环服务。服务本身可能记录或转发文本，命令不会调用托管 API，也不要求为此关闭认证。

静音不会发请求。语音最多八段，每次模型请求最多等待 15 秒、这一批模型请求合计最多 60 秒。拒绝、模型名不匹配、传输错误或建议格式无效时，整批不保存审计，不重试或换协议。如需查看或保存已完成的本机建议，使用原有 `--show-proposals` 或 `--audit-dir`。即使成功也只是 `PROPOSAL_ONLY`，不会发弹幕或送礼。
