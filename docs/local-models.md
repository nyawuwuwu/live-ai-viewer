# Local model activation and verification

`live-ai-viewer perceive` is a bounded, aggregate-only diagnostic for a **local file**. It does not attach to a livestream, camera or microphone, and it does not upload data or use a platform sender. Model files are not included in this repository and are never downloaded by the program.

## Install and verify the assets

1. Install the optional dependencies: `python -m pip install -e ".[media]"`. Install FFmpeg and FFprobe on `PATH`. `ffmpeg -hide_banner -protocols` must list `fd`; only local, supported media formats are accepted. Native Windows has not been independently verified.
2. Put the following artifacts in a local folder **outside the checkout**. Do not add models, recordings, raw chat, transcripts or credentials to Git.

| Asset | Trusted source and license | Verification |
| --- | --- | --- |
| Silero VAD v6.2.3 `silero_vad.onnx` | [Official Silero release](https://github.com/snakers4/silero-vad/releases/tag/v6.2.3), commit `5cd7945676eb32225748052e2e6a0580e4686a08`. [Model author confirms MIT for this file](https://github.com/snakers4/silero-vad/discussions/817). The official [PyPI wheel](https://pypi.org/project/silero-vad/6.2.3/) contains the same bytes at `silero_vad/data/silero_vad.onnx`; the wheel can be inspected as a ZIP without installing Torch. | SHA-256 `1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3`. |
| SenseVoiceSmall `model.int8.onnx` + matching `tokens.txt` | [k2-fsa's exporter artifacts, pinned revision `2365bae`](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/tree/2365baeacb507f821a0c8120fcee3d484dba7a07). Obtain **both** from that revision. [Upstream FunASR Model Open Source License Agreement v1.1](https://raw.githubusercontent.com/modelscope/FunASR/main/MODEL_LICENSE) applies to the weights, not this project's source license; retain the source and model attribution. | ONNX SHA-256 `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51`. Use the paired `tokens.txt` from the same revision, without modification. |

Compare SHA-256 before using these files (`Get-FileHash -Algorithm SHA256` on PowerShell, `sha256sum` on Linux). The loader checks both ONNX binaries; substituting an unrelated model of the same filename is not supported. Place the files as `<model-folder>/silero_vad.onnx`, `<model-folder>/model.int8.onnx` and `<model-folder>/tokens.txt`. ONNX Runtime 1.32 ran actual Silero inference; `sherpa-onnx` 1.12.39 was verified against its pinned API and test stubs, not actual SenseVoice weights. No model is activated by selecting a mode alone.

## Run a local diagnostic

Use a short, non-sensitive synthetic WAV first. If the installed FFmpeg includes `flite`, this command generates one without opening a recording device:

```sh
ffmpeg -nostdin -f lavfi -i "flite=text='A short synthetic local diagnostic without a microphone. This is only a test.':voice=slt" -af apad=pad_dur=1 -ar 16000 -ac 1 fixture.wav
```

Test true Silero VAD and the local direct-audio route without ASR or any remote model call:

```sh
live-ai-viewer perceive --input fixture.wav --mode omni_direct --silero-model /your/model/folder/silero_vad.onnx --vad-min-clip-sec 0.25 --max-seconds 20
```

With both SenseVoice assets, add local speech recognition:

```sh
live-ai-viewer perceive --input fixture.wav --mode asr_plus_vision --silero-model /your/model/folder/silero_vad.onnx --sensevoice-model /your/model/folder/model.int8.onnx --sensevoice-tokens /your/model/folder/tokens.txt --vad-min-clip-sec 0.25 --max-seconds 20
```

`--vision` additionally requires a supported **local video** file; do not add it to a WAV-only diagnostic. `--max-seconds` is 1–120 and rejects longer decoded input instead of quietly claiming the whole file was verified. The CLI reports counts and timing, not WAV bytes, JPEG bytes, identities or transcript text. A missing model/token file produces an error; it does not trigger a download, choose a fake recognizer or contact a remote service.

## What the timing and counters mean

- FFmpeg emits 16 kHz mono PCM16 on a sample-derived media clock. The Silero classifier uses contiguous 512-sample frames. Clips obey the configured minimum/maximum at integer-sample boundaries, omit leading/trailing inactive audio, and drop a final undersized candidate. A timeline break requires resetting rather than concatenating separate audio streams.
- A perception session is for one explicitly scoped room/file. It can wait briefly for separately arriving video; it only pairs a clip with a non-future image from that session at most `min(30 seconds, 2 × frame_interval_sec)` behind the clip end. It emits speech alone if no eligible frame is available. EOF drains eligible pending speech with the best available image, then clears cached frames and VAD state. An explicit reset discards pending excerpts without emitting them.
- The proposal replay uses a separate room context (default 60-second recent window) and virtual clock. The default decision cooldown is 15 seconds, important pending triggers expire at 30 seconds, and expiry is exclusive. The 60-second message rate limit belongs to the safety gate; it is not the decision cooldown. An offline room transition resets the room's pending triggers and recent context. Local perception timing does not demonstrate Bilibili Open Live receive or reconnect.
- Verified locally: the pinned **real Silero** recognized 5.536 seconds in a 5.845-second synthetic flite speech fixture with edge silence; pure silence emitted zero clips. An independent CLI-sized synthetic WAV processed 6.565 seconds and yielded one direct-audio payload with zero external model calls or platform writes. **SenseVoice inference is pending a verified local model and token file**. The pinned Hugging Face listing and published checksum were accessible as documentation, but downloading the token file timed out in the test environment, so the large model file was not fetched through that path. The upstream GitHub release asset also timed out. ASR unit tests use an injected recognizer or stub and prove validation/routing, not transcription quality. Even a successful local SenseVoice smoke would not establish recognition accuracy on live-room audio.
- The text-decision scoring CLI (`python -m live_ai_viewer.evaluation labels.jsonl predictions.jsonl`) compares two locally prepared decision files. It never calls a model or measures audio quality. See [text-model evaluation](text-model-evaluation.md) for dataset scope, the two denominators and missing-prediction handling.
