import assert from 'node:assert/strict'
import test from 'node:test'
import {captureTab} from '../src/share.ts'

test('a delayed visual encode and a queued audio callback cannot cross a capture epoch', async t => {
  let tick: () => void = () => assert.fail('no capture timer')
  let prompts = 0
  let stopped = 0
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
    async close() {}
  }
  const videoTrack = {getSettings: () => ({displaySurface: 'browser'}),
    addEventListener() {}, stop() {stopped++}}
  const audioTrack = {stop() {stopped++}}
  const stream = {getVideoTracks: () => [videoTrack], getAudioTracks: () => [audioTrack],
    getTracks: () => [videoTrack, audioTrack]}
  const globals = {
    AudioContext: Context, MediaStream: class {},
    navigator: {mediaDevices: {async getDisplayMedia() {prompts++; return stream}}},
    window: {setInterval: (callback: () => void) => {tick = callback; return 1}, clearInterval() {}},
    document: {createElement: (kind: string) => kind === 'video'
      ? {videoWidth: 640, videoHeight: 480, async play() {}}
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
  assert.equal(prompts, 1)
  tab.stop()
  assert.equal(stopped, 2)
  assert.equal(ended, false)
})
