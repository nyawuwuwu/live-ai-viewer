import { ApiError, type OperatorApi } from './api.ts'
import { utf8Length } from './operatorFormValues.ts'

export type SandboxMedia = {
  llm_api_ready: boolean
  llm_api_model: string
  llm_config_version: string
}

export type SandboxActivePersona = {
  name: string
  instructions: string
  revision: number
  persona_version: string
}

export type SandboxPresetPersona = {
  id: string
  label: string
  name: string
  instructions: string
  persona_version: string
}

export type SandboxPersonaSource = {persona_source:'active',persona_version:string}
  | {persona_source:'preset',preset_id:string,persona_version:string}
  | {persona_source:'custom',persona:{name:string,instructions:string}}

export type SandboxInput = SandboxPersonaSource & {
  lines: string[]
  speech: string[]
  note: string
  auto_chat: boolean
  auto_gift: boolean
  max_batteries: number
  available_gifts?: {name:string,unit:number,single_only:boolean}[]
}

type Message = {role:'user'|'assistant',content:string}
type Decision = {action:'silence'|'reply'|'gift'|'reply_and_gift',text:string,
  gift:null|{name:string,unit:number,quantity:number}}
export type SandboxResult = {ok:true,model:string,provider:string,user_summary:string,
  decision:Decision,warnings:string[],latency_ms:number}
type Result = SandboxResult | {ok:false,message:string}
type Outcome = {kind:'result',result:Result}
  | {kind:'config_changed',media?:SandboxMedia}
  | {kind:'persona_changed',active?:SandboxActivePersona,presets?:SandboxPresetPersona[]}
type Transport = Pick<OperatorApi,'get'|'post'>

function validVersion(version: unknown): version is string {
  return typeof version === 'string' && version.length === 32 && /^[a-f0-9]+$/.test(version)
}

export async function readSandboxMedia(api: Pick<OperatorApi,'get'>, signal: AbortSignal): Promise<SandboxMedia> {
  const media = await api.get<SandboxMedia>('/v1/watch/media',signal)
  if (typeof media?.llm_api_ready !== 'boolean' || typeof media.llm_api_model !== 'string'
      || !validVersion(media.llm_config_version)) {
    throw new Error('invalid_sandbox_media')
  }
  return media
}

export async function readSandboxActivePersona(
  api: Pick<OperatorApi,'get'>, signal: AbortSignal,
): Promise<SandboxActivePersona> {
  const persona = await api.get<SandboxActivePersona>('/v1/persona',signal)
  if (typeof persona?.name !== 'string' || typeof persona.instructions !== 'string'
      || typeof persona.revision !== 'number' || !validVersion(persona.persona_version)) {
    throw new Error('invalid_sandbox_persona')
  }
  return persona
}

export async function readSandboxPresets(
  api: Pick<OperatorApi,'get'>, signal: AbortSignal,
): Promise<SandboxPresetPersona[]> {
  const library = await api.get<{presets: SandboxPresetPersona[]}>('/v1/watch/personas',signal)
  if (!Array.isArray(library?.presets) || library.presets.some(p =>
      typeof p?.id !== 'string' || typeof p.label !== 'string'
      || typeof p.name !== 'string' || typeof p.instructions !== 'string'
      || !validVersion(p.persona_version))) {
    throw new Error('invalid_sandbox_persona')
  }
  return library.presets
}

function inputPersonaKey(input: SandboxPersonaSource): string | undefined {
  if (input.persona_source === 'custom') return 'custom'
  if (!validVersion(input.persona_version)) return undefined
  return input.persona_source === 'active'
    ? `active:${input.persona_version}`
    : `preset:${input.preset_id}:${input.persona_version}`
}

const clip = (text:string) => Array.from(text).slice(0,400).join('')

// Only trial messages are retained, in memory and scoped to one model and persona version.
export function createSandboxChat() {
  let history: Message[] = []
  let version: string | undefined
  let personaKey: string | undefined
  let active: AbortController | undefined

  return {
    reset() {
      active?.abort()
      active = undefined
      history = []
      version = undefined
      personaKey = undefined
    },
    begin(
      api: Transport,
      media: SandboxMedia | undefined,
      input: SandboxInput,
      onConfigChanged: () => void,
      onPersonaChanged: () => void = () => {},
    ) {
      const nextPersonaKey = inputPersonaKey(input)
      if (active || !media?.llm_api_ready || !validVersion(media.llm_config_version) || !nextPersonaKey) return
      if (version !== media.llm_config_version || personaKey !== nextPersonaKey) {
        history = []
        version = media.llm_config_version
        personaKey = nextPersonaKey
      }
      const controller = new AbortController()
      active = controller
      const {signal} = controller
      const current = () => active === controller && !signal.aborted
      const body = {...input,llm_config_version:version,history:history.slice()}
      while (body.history.length && utf8Length(JSON.stringify(body)) > 32768) body.history.splice(0,2)

      async function send(): Promise<Outcome | undefined> {
        try {
          const result = await api.post<Result>('/v1/watch/sandbox/chat',body,signal)
          if (!current()) return
          if (result.ok) {
            const messages:Message[] = [
              {role:'user',content:clip(result.user_summary)},
              {role:'assistant',content:clip(JSON.stringify(result.decision))},
            ]
            history = history.concat(messages).slice(-20)
          }
          return {kind:'result',result}
        } catch (error) {
          if (!current()) return
          if (!(error instanceof ApiError && error.status === 409
              && (error.code === 'llm_config_changed' || error.code === 'persona_changed'))) throw error
          // Discard the rejected scope before fetching updates. Never replay its POST.
          history = []
          version = undefined
          personaKey = undefined
          if (error.code === 'llm_config_changed') {
            onConfigChanged()
            if (!current()) return
            let fresh: SandboxMedia | undefined
            try { fresh = await readSandboxMedia(api,signal) } catch { /* Leave sending disabled until reloaded. */ }
            if (current()) return {kind:'config_changed',media:fresh}
            return
          }
          onPersonaChanged()
          if (!current()) return
          let freshActive: SandboxActivePersona | undefined
          let freshPresets: SandboxPresetPersona[] | undefined
          try {
            [freshActive, freshPresets] = await Promise.all([
              readSandboxActivePersona(api,signal),
              readSandboxPresets(api,signal),
            ])
          } catch { /* Leave sending disabled until reloaded. */ }
          if (current()) return {kind:'persona_changed',active:freshActive,presets:freshPresets}
        }
      }

      return {done:send(),current,finish:() => {if (current()) active = undefined}}
    },
  }
}
