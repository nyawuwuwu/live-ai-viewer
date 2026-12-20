const RATE = 16000;
const CAP = RATE * 4;
const MAX_JPEG_BYTES = 300 * 1024;

function toBase64(bytes: Uint8Array): string {
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

function toJpeg(canvas: HTMLCanvasElement, q: number): Promise<Uint8Array | null> {
  return new Promise((r) => canvas.toBlob((b) => (b ? b.arrayBuffer().then((a) => r(new Uint8Array(a)), () => r(null)) : r(null)), "image/jpeg", q));
}

export async function captureTab(
  audio: boolean,
  ended: () => void,
): Promise<{
  setEpoch: (epoch: string) => void;
  setAudioEnabled: (enabled: boolean) => void;
  start: (send: (epoch: string, jpeg: string, wav: string | undefined, thumb: string | undefined, signal: AbortSignal) => Promise<void>) => void;
  suspend: () => void;
  stop: () => void;
  hasAudio: boolean;
}> {
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: { displaySurface: "browser" } as MediaTrackConstraints,
    audio,
    selfBrowserSurface: "exclude",
    surfaceSwitching: "exclude",
    monitorTypeSurfaces: "exclude",
  } as DisplayMediaStreamOptions);
  const videoTrack = stream.getVideoTracks()[0];
  const surface = (videoTrack?.getSettings() as (MediaTrackSettings & { displaySurface?: string }) | undefined)?.displaySurface;
  if (!videoTrack || surface !== "browser") {
    for (const t of stream.getTracks()) t.stop();
    throw new Error("Only browser tab capture is allowed");
  }
  const canvas = document.createElement("canvas");
  const ctx2d = canvas.getContext("2d");
  const thumbCanvas = document.createElement("canvas");
  thumbCanvas.width = 16;
  thumbCanvas.height = 16;
  const thumbCtx = thumbCanvas.getContext("2d");
  if (!ctx2d) {
    for (const t of stream.getTracks()) t.stop();
    throw new Error("2D canvas context unavailable");
  }
  const audioTracks = stream.getAudioTracks();
  const audioTrack = audio ? audioTracks[0] : undefined;
  for (const track of audioTracks) if (track !== audioTrack) track.stop();
  const hasAudio = audioTrack !== undefined;
  let audioEnabled = hasAudio;
  let audioGeneration = 0;
  let closed = false;
  let suspended = false;
  const uploads = new AbortController();
  let busy = false;
  let epoch = "";
  let timer: number | null = null;
  let audioCtx: AudioContext | null = null;
  let srcNode: MediaStreamAudioSourceNode | null = null;
  let procNode: ScriptProcessorNode | null = null;
  let muteNode: GainNode | null = null;
  const ring = new Float32Array(CAP);
  let writePos = 0;
  let unread = 0;
  const video = document.createElement("video");
  video.muted = true;
  video.playsInline = true;
  video.srcObject = stream;

  const disconnectProcessor = (): void => {
    if (!procNode) return;
    procNode.onaudioprocess = null;
    srcNode?.disconnect();
    procNode.disconnect();
    procNode = null;
  };

  function flushAudio(): void {
    ++audioGeneration;
    ring.fill(0);
    writePos = unread = 0;
    disconnectProcessor();
  }

  function releaseAudioContext(): void {
    srcNode?.disconnect();
    muteNode?.disconnect();
    void audioCtx?.close().catch(() => {});
    audioCtx = srcNode = muteNode = null;
  }

  function connectProcessor(): void {
    if (closed || !audioEnabled || !audioTrack || !epoch || procNode) return;
    const next = epoch;
    try {
      if (!audioCtx) {
        try { audioCtx = new AudioContext({ sampleRate: RATE }); } catch { audioCtx = new AudioContext(); }
        srcNode = audioCtx.createMediaStreamSource(new MediaStream([audioTrack]));
        muteNode = audioCtx.createGain();
        muteNode.gain.value = 0;
        muteNode.connect(audioCtx.destination);
        if (timer !== null) void audioCtx.resume().catch(() => {});
      }
      const ctx = audioCtx;
      if (!srcNode || !muteNode) return;
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      procNode = proc;
      proc.channelCount = 1;
      proc.channelCountMode = "explicit";
      proc.onaudioprocess = (ev: AudioProcessingEvent): void => {
        if (closed || !audioEnabled || proc !== procNode || next !== epoch) return;
        const input = ev.inputBuffer.getChannelData(0);
        const rate = ctx.sampleRate;
        const len = rate === RATE ? input.length : Math.floor((input.length * RATE) / rate);
        const ratio = rate / RATE;
        for (let i = 0; i < len; i++) {
          const p = i * ratio;
          const idx = Math.floor(p);
          const a = input[idx] ?? 0;
          ring[writePos] = rate === RATE ? input[i] ?? 0 : a + ((input[idx + 1] ?? a) - a) * (p - idx);
          writePos = (writePos + 1) % CAP;
          if (unread < CAP) unread++;
        }
      };
      srcNode.connect(proc);
      proc.connect(muteNode);
    } catch {
      // If a fresh audio tap cannot be installed, keep only the visual preview.
      flushAudio();
      releaseAudioContext();
    }
  }

  function setEpoch(next: string): void {
    if (closed || suspended || epoch === next) return;
    epoch = next;
    // A queued callback or encode must not retag PCM with a new destination.
    flushAudio();
    connectProcessor();
  }

  function setAudioEnabled(enabled: boolean): void {
    const next = enabled && hasAudio && !suspended;
    if (closed || next === audioEnabled) return;
    audioEnabled = next;
    if (audioTrack) audioTrack.enabled = next;
    flushAudio();
    if (next) connectProcessor();
    else releaseAudioContext();
  }

  function clearTimer(): void {
    if (timer !== null) {
      window.clearInterval(timer);
      timer = null;
    }
  }

  function suspend(): void {
    if (closed || suspended) return;
    suspended = true;
    clearTimer();
    uploads.abort();
    if (videoTrack) videoTrack.enabled = false;
    setAudioEnabled(false);
    video.pause();
    // Keep the selected stream and ended listener; only explicit stop may release it.
  }

  const cleanup = (notify: boolean): void => {
    if (closed) return;
    closed = true;
    clearTimer();
    uploads.abort();
    flushAudio();
    releaseAudioContext();
    video.srcObject = null;
    for (const t of stream.getTracks()) t.stop();
    if (notify) ended();
  };

  try {
    videoTrack.addEventListener("ended", () => cleanup(true), { once: true });
  } catch (err) {
    cleanup(false);
    throw err;
  }

  const readWav = (): string | undefined => {
    if (unread < 1600) return undefined;
    const count = unread;
    const start = (writePos - count + CAP) % CAP;
    const dataBytes = count * 2;
    const buf = new ArrayBuffer(44 + dataBytes);
    const v = new DataView(buf);
    const str = (o: number, s: string): void => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
    str(0, "RIFF"); v.setUint32(4, 36 + dataBytes, true); str(8, "WAVE"); str(12, "fmt ");
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, RATE, true); v.setUint32(28, RATE * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
    str(36, "data"); v.setUint32(40, dataBytes, true);
    for (let i = 0; i < count; i++) {
      const s = Math.max(-1, Math.min(1, ring[(start + i) % CAP] ?? 0));
      v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    unread = 0;
    return toBase64(new Uint8Array(buf));
  };

  const readThumb = (): string | undefined => {
    if (!thumbCtx || video.videoWidth === 0 || video.videoHeight === 0) return undefined;
    thumbCtx.drawImage(video, 0, 0, 16, 16);
    const rgba = thumbCtx.getImageData(0, 0, 16, 16).data;
    const rgb = new Uint8Array(16 * 16 * 3);
    for (let i = 0, j = 0; i < rgba.length; i += 4, j += 3) {
      rgb[j] = rgba[i] ?? 0;
      rgb[j + 1] = rgba[i + 1] ?? 0;
      rgb[j + 2] = rgba[i + 2] ?? 0;
    }
    return toBase64(rgb);
  };

  const readJpeg = async (): Promise<{ jpeg: string; thumb?: string } | null> => {
    const vw = video.videoWidth;
    const vh = video.videoHeight;
    if (vw === 0 || vh === 0) return null;
    const thumb = readThumb();
    const scale = Math.min(1, 1024 / vw, 900 / vh);
    for (const [s, q] of [[1, 0.72], [1, 0.52], [0.75, 0.45]] as const) {
      canvas.width = Math.max(1, Math.round(vw * scale * s));
      canvas.height = Math.max(1, Math.round(vh * scale * s));
      ctx2d.drawImage(video, 0, 0, canvas.width, canvas.height);
      const bytes = await toJpeg(canvas, q);
      if (!bytes) continue;
      const jpeg = toBase64(bytes);
      if (jpeg.length <= MAX_JPEG_BYTES) return { jpeg, thumb };
    }
    return null;
  };

  return {
    hasAudio,
    setEpoch,
    setAudioEnabled,
    suspend,
    start(send) {
      if (closed || suspended || timer !== null) return;
      void video.play().catch(() => {});
      void audioCtx?.resume().catch(() => {});
      timer = window.setInterval(() => {
        if (closed || suspended || busy || !epoch) return;
        // Bind the server-issued scope before reading audio or drawing pixels.
        const sampledEpoch = epoch;
        const sampledAudioGeneration = audioGeneration;
        busy = true;
        void (async () => {
          try {
            const wav = audioEnabled ? readWav() : undefined;
            const frame = await readJpeg();
            if (!closed && !suspended && sampledEpoch === epoch && frame !== null) {
              // The setting may switch off (and even back on) while JPEG encoding awaits.
              await send(sampledEpoch, frame.jpeg, audioEnabled && sampledAudioGeneration === audioGeneration ? wav : undefined, frame.thumb, uploads.signal);
            }
          } catch {
            if (!suspended) cleanup(true);
          } finally {
            busy = false;
          }
        })();
      }, 3000);
    },
    stop() { cleanup(false); },
  };
}
