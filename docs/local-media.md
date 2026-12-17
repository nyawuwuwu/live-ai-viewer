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
