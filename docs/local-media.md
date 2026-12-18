# Local-only audiovisual checks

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
`--vision` additionally permits fresh bounded JPEGs. Neither mode sends WAVs,
credentials, or platform actions. Use a server you control: it may log or relay
what it receives. Input is capped at 64 MiB, 60 decoded seconds and eight speech
requests. Media processing fails closed on its time budget, checked between
synchronous native calls; individual HTTP requests have a 15-second deadline.
Inspect local suggestions with `--show-proposals`, or keep an audit with
`--audit-dir` pointing to an existing private directory. Only completed runs are
kept; this check does not establish real-room access or text quality.
