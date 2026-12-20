import assert from 'node:assert/strict'
import test from 'node:test'
import {captureTab} from '../src/share.ts'

test('a delayed visual encode and a queued audio callback cannot cross a capture epoch', async t => {
  let tick: () => void = () => assert.fail('no capture timer')
  let prompts = 0
  let stopped = 0
  let contexts = 0
  let closedContexts = 0
  let pausedVideos = 0
  const requestedAudio: boolean[] = []
  let ended = false
  const encodes: ((blob: Blob) => void)[] = []
  const processors: {onaudioprocess?: (ev: unknown) => void}[] = []
  const uploads: [string, string, string | undefined][] = []
  const audioEvent = (value: number) => ({inputBuffer: {
    getChannelData: () => new Float32Array(4096).fill(value),
  }})

  class Node {
    connect() {}
    disconnect() {}
  }
  class Context {
    constructor() { contexts++ }
    sampleRate = 16000
    createMediaStreamSource() { return new Node() }
    createScriptProcessor() {
      const processor = new Node()
      processors.push(processor)
      return processor
    }
    createGain() { return Object.assign(new Node(), {gain: {value: 1}}) }
    destination = new Node()
    async resume() {}
    async close() {closedContexts++}
  }
  const videoTrack = {getSettings: () => ({displaySurface: 'browser'}),
    addEventListener() {}, stop() {stopped++}}
  const audioTrack = {stop() {stopped++}}
  const stream = {getVideoTracks: () => [videoTrack], getAudioTracks: () => [audioTrack],
    getTracks: () => [videoTrack, audioTrack]}
  const globals = {
    AudioContext: Context, MediaStream: class {},
    navigator: {mediaDevices: {async getDisplayMedia(options: {audio:boolean}) {requestedAudio.push(options.audio); prompts++; return stream}}},
    window: {setInterval: (callback: () => void) => {tick = callback; return 1}, clearInterval() {}},
    document: {createElement: (kind: string) => kind === 'video'
      ? {videoWidth: 640, videoHeight: 480, async play() {}, pause() {pausedVideos++}}
      : {getContext: () => ({drawImage() {}, getImageData: () => ({data: new Uint8Array(1024)})}),
        toBlob: (callback: (blob: Blob) => void) => encodes.push(callback)},
    },
  }
  for (const [name, value] of Object.entries(globals)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, {value, configurable: true})
    t.after(() => {
      if (old) Object.defineProperty(globalThis, name, old)
      else Reflect.deleteProperty(globalThis, name)
    })
  }

  const tab = await captureTab(true, () => {ended = true})
  t.after(() => tab.stop())
  tab.start(async (epoch, jpeg, wav) => {uploads.push([epoch, jpeg, wav])})
  tick()
  assert.equal(encodes.length, 0, 'no sample before the owner receives a server epoch')

  assert.equal(contexts, 0, 'do not create an audio graph while awaiting an authorized epoch')
  tab.setEpoch('issued-a')
  const staleCallback = processors[0]?.onaudioprocess
  assert.ok(staleCallback)
  staleCallback(audioEvent(.75))
  tick()
  assert.equal(encodes.length, 1)
  tab.setEpoch('issued-b')
  staleCallback(audioEvent(.75)) // a callback already queued by the old processor
  encodes.shift()?.(new Blob(['old capture']))
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(uploads, [])

  processors[1]?.onaudioprocess?.(audioEvent(.25))
  tick()
  assert.equal(encodes.length, 1)
  encodes.shift()?.(new Blob(['fresh capture']))
  await new Promise(resolve => setImmediate(resolve))
  const [[stamp, jpeg, wav]] = uploads
  assert.equal(uploads.length, 1)
  assert.equal(stamp, 'issued-b')
  assert.equal(Buffer.from(jpeg, 'base64').toString(), 'fresh capture')
  assert.ok(wav)
  const pcm = Buffer.from(wav, 'base64')
  assert.equal(pcm.length, 44 + 4096 * 2, 'only the new audio block survived')
  assert.equal(pcm.readInt16LE(44), 8191)

  const oldAudio = processors[1]!.onaudioprocess!
  oldAudio(audioEvent(.5))
  tick()                         // WAV is already read while JPEG encoding is pending
  oldAudio(audioEvent(.75))      // another block is still in the ring
  tab.setAudioEnabled(false)
  assert.equal(processors[1]!.onaudioprocess, null)
  assert.equal(closedContexts, 1)
  oldAudio(audioEvent(.75))
  tab.setEpoch('issued-b')       // same epoch, toggling off and on is sufficient to revoke stale PCM
  tab.setAudioEnabled(true)
  assert.equal(contexts, 2)
  oldAudio(audioEvent(.75))
  encodes.shift()?.(new Blob(['delayed video']))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(uploads.at(-1)![2], undefined, 'old encoded WAV does not accompany a delayed visual')
  tick()
  encodes.shift()?.(new Blob(['fresh video']))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(uploads.at(-1)![2], undefined, 'old ring and already queued callbacks were cleared')
  processors[2]!.onaudioprocess!(audioEvent(-.25))
  tick()
  encodes.shift()?.(new Blob(['fresh audio and video']))
  await new Promise(resolve => setImmediate(resolve))
  const fresh = Buffer.from(uploads.at(-1)![2]!, 'base64')
  assert.equal(fresh.length, 44 + 4096 * 2)
  assert.equal(fresh.readInt16LE(44), -8192)
  tab.setAudioEnabled(false)
  tab.setEpoch('issued-c')
  assert.equal(processors.length, 3, 'an epoch change while off cannot create a tap')
  assert.equal(prompts, 1)
  tab.stop()
  assert.equal(stopped, 2)
  assert.equal(ended, false)

  const muted = await captureTab(false, () => assert.fail('unexpected end'))
  muted.setEpoch('video-only')
  muted.setAudioEnabled(true) // cannot upgrade a tab originally shared without audio
  assert.deepEqual(requestedAudio, [true, false])
  assert.equal(muted.hasAudio, false)
  assert.equal(contexts, 2)
  muted.stop()

  const shared = await captureTab(true, () => assert.fail('suspended tab must not end'))
  const sent: AbortSignal[] = []
  shared.setEpoch('owner-watch')
  shared.start(async (_epoch, _jpeg, _wav, _thumb, signal) => {
    sent.push(signal)
    await new Promise<void>((_resolve, reject) => signal.addEventListener('abort', () => reject(Error('aborted'))))
  })
  tick()
  encodes.shift()?.(new Blob(['upload in progress']))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(sent.length, 1)
  const stopsBeforeLogout = stopped
  shared.suspend()
  assert.equal(sent[0]?.aborted, true)
  assert.equal(stopped, stopsBeforeLogout, 'suspend must retain both selected tracks')
  assert.equal(pausedVideos, 1)
  shared.setEpoch('stale-snapshot')
  shared.setAudioEnabled(true)
  shared.start(async () => assert.fail('suspension is not automatically reversible'))
  tick()
  assert.equal(encodes.length, 0)
  assert.equal(contexts, 3)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(stopped, stopsBeforeLogout, 'a late rejection must not release tracks')
  shared.stop()
  assert.equal(stopped, stopsBeforeLogout + 2)
})
