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
): Promise<{ start: (send: (jpeg: string, wav?: string, thumb?: string) => Promise<void>) => void; stop: () => void; hasAudio: boolean }> {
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
  const audioTrack = audio ? stream.getAudioTracks()[0] : undefined;
  const hasAudio = audioTrack !== undefined;
  let closed = false;
  let busy = false;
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

  const cleanup = (notify: boolean): void => {
    if (closed) return;
    closed = true;
    if (timer !== null) {
      window.clearInterval(timer);
      timer = null;
    }
    if (procNode) procNode.onaudioprocess = null;
    srcNode?.disconnect();
    procNode?.disconnect();
    muteNode?.disconnect();
    void audioCtx?.close().catch(() => {});
    video.srcObject = null;
    for (const t of stream.getTracks()) t.stop();
    if (notify) ended();
  };

  try {
    videoTrack.addEventListener("ended", () => cleanup(true), { once: true });
    if (audioTrack) {
      try { audioCtx = new AudioContext({ sampleRate: RATE }); } catch { audioCtx = new AudioContext(); }
      const ctx = audioCtx;
      srcNode = ctx.createMediaStreamSource(new MediaStream([audioTrack]));
      procNode = ctx.createScriptProcessor(4096, 1, 1);
      procNode.channelCount = 1;
      procNode.channelCountMode = "explicit";
      muteNode = ctx.createGain();
      muteNode.gain.value = 0;
      procNode.onaudioprocess = (ev: AudioProcessingEvent): void => {
        if (closed) return;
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
      srcNode.connect(procNode);
      procNode.connect(muteNode);
      muteNode.connect(ctx.destination);
    }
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
    start(send) {
      if (closed || timer !== null) return;
      void video.play().catch(() => {});
      void audioCtx?.resume().catch(() => {});
      timer = window.setInterval(() => {
        if (closed || busy) return;
        busy = true;
        void (async () => {
          try {
            const wav = hasAudio ? readWav() : undefined;
            const frame = await readJpeg();
            if (!closed && frame !== null) await send(frame.jpeg, wav, frame.thumb);
          } catch {
            cleanup(true);
          } finally {
            busy = false;
          }
        })();
      }, 3000);
    },
    stop() { cleanup(false); },
  };
}
