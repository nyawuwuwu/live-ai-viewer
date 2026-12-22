import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ApiError } from '../src/api.ts'
import { createSandboxChat, readSandboxMedia, type SandboxInput, type SandboxResult } from '../src/watchSandboxChat.ts'

const first = {llm_api_ready:true,llm_api_model:'fixture-a',llm_config_version:'a'.repeat(32)}
const second = {llm_api_ready:true,llm_api_model:'fixture-b',llm_config_version:'b'.repeat(32)}
const result: SandboxResult = {
  ok:true, model:'fixture-a', provider:'openai_chat', user_summary:'合成输入',
  decision:{action:'reply',text:'合成回答',gift:null}, warnings:[], latency_ms:1,
}
const personaA = {name:'角色甲',instructions:'甲指令',revision:1,persona_version:'1'.repeat(32)}
const personaB = {name:'角色乙',instructions:'乙指令',revision:2,persona_version:'2'.repeat(32)}
const input: SandboxInput = {
  persona_source:'active', persona_version:personaA.persona_version,
  lines:['合成弹幕'], speech:[], note:'示例',
  auto_chat:true, auto_gift:false, max_batteries:0,
}
const chatPath = '/v1/watch/sandbox/chat'
const mediaPath = '/v1/watch/media'
const unexpected = () => assert.fail('unexpected model conflict')

function fixture() {
  const calls: Array<{method:'GET'|'POST',path:string,body?:unknown,signal?:AbortSignal}> = []
  const state = {
    get: async ():Promise<unknown> => second,
    post: async ():Promise<unknown> => result,
  }
  const api = {
    async get<T>(path:string, signal?:AbortSignal):Promise<T> {
      calls.push({method:'GET',path,signal})
      return await state.get() as T
    },
    async post<T>(path:string, body?:unknown, signal?:AbortSignal):Promise<T> {
      calls.push({method:'POST',path,body,signal})
      return await state.post() as T
    },
  }
  return {api,calls,state}
}
function deferred<T>() {
  let resolve!: (value:T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return {promise,resolve}
}
const rejected = async () => { throw new ApiError(409,'llm_config_changed') }

test('a configuration conflict discards the thread, refetches once, and does not resend it', async () => {
  const {api,calls,state} = fixture()
  const conversation = createSandboxChat()
  const original = conversation.begin(api,first,input,unexpected)!
  assert.deepEqual(await original.done,{kind:'result',result})
  original.finish()
  assert.deepEqual(calls[0]?.body,{...input,llm_config_version:first.llm_config_version,history:[]})

  state.post = rejected
  const reload = deferred<typeof second>()
  const configChanged = deferred<boolean>()
  state.get = () => reload.promise
  const conflict = conversation.begin(api,first,input,() => configChanged.resolve(true))!
  await configChanged.promise
  assert.deepEqual(calls.map(call => [call.method,call.path]),[
    ['POST',chatPath],['POST',chatPath],['GET',mediaPath],
  ])
  assert.deepEqual(calls[1]?.body,{
    ...input,llm_config_version:first.llm_config_version,
    history:[{role:'user',content:result.user_summary},
      {role:'assistant',content:JSON.stringify(result.decision)}],
  })
  assert.equal(conversation.begin(api,first,input,unexpected),undefined)
  reload.resolve(second)
  const settings = await conflict.done
  conflict.finish()
  assert.deepEqual(settings,{kind:'config_changed',media:second})
  assert.equal(calls.length,3)

  state.post = async () => result
  assert.equal(settings?.kind,'config_changed')
  const manual = conversation.begin(api,settings.media,input,unexpected)!
  await manual.done
  manual.finish()
  assert.deepEqual(calls[3]?.body,{...input,llm_config_version:second.llm_config_version,history:[]})
})

test('loading a new valid version independently also removes prior model history', async () => {
  const {api,calls} = fixture()
  const conversation = createSandboxChat()
  const original = conversation.begin(api,first,input,unexpected)!
  await original.done
  original.finish()

  const fresh = conversation.begin(api,second,input,unexpected)!
  await fresh.done
  fresh.finish()
  assert.deepEqual(calls[1]?.body,{...input,llm_config_version:second.llm_config_version,history:[]})
})

test('abandoning a request cannot restore old history or release a replacement request', async () => {
  const {api,calls,state} = fixture()
  const conversation = createSandboxChat()
  const late = deferred<unknown>()
  state.post = () => late.promise // Deliberately ignores transport cancellation.
  const abandoned = conversation.begin(api,first,input,unexpected)!
  conversation.reset()
  assert.equal(calls[0]?.signal?.aborted,true)

  const replacement = deferred<unknown>()
  state.post = () => replacement.promise
  const newTrial = conversation.begin(api,second,input,unexpected)!
  late.resolve({...result,user_summary:'旧回包不应进入记录'})
  assert.equal(await abandoned.done,undefined)
  abandoned.finish()
  assert.equal(newTrial.current(),true)
  replacement.resolve(result)
  await newTrial.done
  newTrial.finish()

  state.post = async () => result
  const manual = conversation.begin(api,second,input,unexpected)!
  await manual.done
  manual.finish()
  assert.deepEqual(calls[2]?.body,{
    ...input,llm_config_version:second.llm_config_version,
    history:[{role:'user',content:result.user_summary},
      {role:'assistant',content:JSON.stringify(result.decision)}],
  })
})

test('refresh failure leaves no sendable replacement configuration', async () => {
  const {api,calls,state} = fixture()
  const conversation = createSandboxChat()
  state.post = rejected
  state.get = async () => { throw new ApiError(0,'network_unavailable') }
  let cleared = false
  const conflict = conversation.begin(api,first,input,() => {cleared = true})!
  const settings = await conflict.done
  conflict.finish()
  assert.equal(cleared,true)
  assert.equal(settings?.kind,'config_changed')
  assert.equal(settings.media,undefined)
  assert.equal(conversation.begin(api,settings.media,input,unexpected),undefined)
  assert.deepEqual(calls.map(call => call.path),[chatPath,mediaPath])
})

test('missing and malformed versions never authorize a trial request', async () => {
  const {api,calls,state} = fixture()
  const conversation = createSandboxChat()
  const signal = new AbortController().signal
  for (const version of [undefined,42,'a'.repeat(31),'A'.repeat(32),'a'.repeat(31)+'\n']) {
    const media = {...first,llm_config_version:version}
    state.get = async () => media
    await assert.rejects(readSandboxMedia(api,signal),/invalid_sandbox_media/)
    assert.equal(conversation.begin(api,media as typeof first,input,unexpected),undefined)
  }
  assert.equal(calls.some(call => call.method === 'POST'),false)
})

test('unrelated conflicts do not trigger a cross-configuration refresh', async () => {
  const {api,calls,state} = fixture()
  const conversation = createSandboxChat()
  state.post = async () => { throw new ApiError(409,'other_conflict') }
  const conflict = conversation.begin(api,first,input,unexpected)!
  await assert.rejects(conflict.done,{status:409,code:'other_conflict'})
  conflict.finish()
  assert.deepEqual(calls.map(call => call.path),[chatPath])
})

test('persona conflict discards history, refetches active and presets, and never replays POST', async () => {
  const {api,calls,state} = fixture()
  const conversation = createSandboxChat()
  const initial = conversation.begin(api,first,input,unexpected)!
  assert.deepEqual(await initial.done,{kind:'result',result})
  initial.finish()

  const origGet = api.get.bind(api)
  const getCalls: string[] = []
  const wrappedApi = {
    async get<T>(path: string, signal?: AbortSignal): Promise<T> {
      getCalls.push(path)
      if (path === '/v1/persona') return personaB as T
      if (path === '/v1/watch/personas') return {presets: []} as T
      return await origGet<T>(path, signal)
    },
    post: api.post.bind(api),
  }
  state.post = async () => { throw new ApiError(409,'persona_changed') }
  let cleared = false
  const conflict = conversation.begin(wrappedApi,first,input,unexpected,() => { cleared = true })!
  const outcome = await conflict.done
  conflict.finish()
  assert.equal(cleared,true)
  assert.deepEqual(getCalls.sort(),['/v1/persona','/v1/watch/personas'])
  assert.deepEqual(outcome,{kind:'persona_changed',active:personaB,presets:[]})
  assert.equal(calls.length,2)

  state.post = async () => result
  const next = conversation.begin(wrappedApi,first,{...input,persona_version:personaB.persona_version},unexpected)!
  await next.done
  next.finish()
  assert.deepEqual(calls[2]?.body,{
    ...input,persona_version:personaB.persona_version,llm_config_version:first.llm_config_version,history:[],
  })
})
