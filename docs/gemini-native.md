# Gemini 原生 API：配置与离线验证

这里是 Google Gemini Developer API 的 **适配器配置说明**，不是 Gemini CLI、Antigravity 的 Agent 登录或实时语音 Live API。默认仍使用 `mock`、`fake` 和 `proposal_only`；不需要 Gemini 密钥。

**下面的示例不会启用联网。** 当前 `replay` 只接受假模型，`run` 只做获授权的只读事件观测，`local-propose` 只接本机的 OpenAI 兼容服务；工作台里的 Gemini 选项只保存草稿。没有一个现有命令会用这份配置直接启动远程 Gemini。

## 配置样例：先只验证文字

下面整段可作为一个独立 YAML 文件供 `load_config()` 本地校验。不修改 `configs/config.example.yaml`。

```yaml
perception:
  mode: text_only
  vision_enabled: false
llm:
  provider: gemini_native
  model: gemini-4-hydrogen
  base_url: null
  api_key_env: GEMINI_API_KEY
  capabilities:
    supports_audio: false
    supports_vision: false
    supports_structured_output: true
```

`base_url: null` 使用固定的 Google HTTPS 地址和 `v1beta` `generateContent` 方法。`api_key_env` 只写环境变量**名称**；适配器读取该变量并在 `x-goog-api-key` 请求头传递，不把值写入命令行、URL、YAML、网页、聊天或日志。解析配置不读取密钥；真正建立远程客户端还需要独立的运行时许可。模型标识和能力以 [Google 模型说明](https://aistudio.google.com/docs/models/gemini-4-hydrogen) 为准，能力声明不是传输数据的授权。

`text_only` 不传音频或图像。其他路由需要分别声明并启用能力：本地 ASR 可提供转写和可选 JPEG；直接音频只使用经校验的 WAV，且无有效语音时不会仅凭一张图发请求。输出仍只是文字建议或沉默，不提供平台写入工具。带出站凭据护栏的版本会拒绝当前 provider 密钥的精确文本，以及规范化 WAV/JPEG 在 Base64 前包含的同一精确字节串；它不会识别图片里的文字、音频里说出的密码或其他凭据，不能代替脱敏。

## 离线验收与上线边界

```sh
pytest tests/test_llm_backends.py -k gemini_native
```

测试使用内存 `httpx.MockTransport` 和合成凭据，不请求 Google、不计费。它核对 URL、请求头、媒体编码与回复解析，不证明所选模型、账号或结构化输出在真实服务上可用。若以后单独获准做真实冒烟，应先确认部署包含凭据护栏，再只用一条合成文本、最多尝试一次，不重试、不附带直播数据。尝试次数不是费用保证。

真实接入前查 [Google 支持地区](https://aistudio.google.com/docs/available-regions)；中国大陆不在目前的 Gemini Developer API 名单中，不应绕过限制。不要把私有聊天、个人信息或直播素材用于试请求；另见 [Google 数据使用条款](https://aistudio.google.com/docs/terms#unpaid-services)。

官方参考：[GenerateContent 接口](https://aistudio.google.com/api-reference/generate-content/generate-content)、[结构化输出](https://aistudio.google.com/docs/structured-output?generate-content=true)、[密钥安全](https://aistudio.google.com/docs/api-key#security)。
