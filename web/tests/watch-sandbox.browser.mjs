import assert from 'node:assert/strict'

// Reuses the existing fully intercepted desktop page and its synthetic personas.
export async function checkSandboxModelCutover(page, origin, navigate) {
  const config = suffix => ({
    llm_api_ready: true, llm_api_model: 'sandbox-model-' + suffix, llm_config_version: suffix.repeat(32),
  })
  const a = config('a'), b = config('b')
  let media = a
  const reads = []
  const posts = []
  const mediaPath = origin + '/v1/watch/media'
  let releaseRefresh
  const pendingRefresh = new Promise(resolve => { releaseRefresh = resolve })
  const firstDecision = {action:'reply',text:'A 模型的合成回复',gift:null}
  await page.route(mediaPath, async route => {
    if (route.request().method() !== 'GET') return route.fallback()
    const snapshot = media
    reads.push(snapshot.llm_config_version)
    if (snapshot === b) await pendingRefresh
    return route.fulfill({json:snapshot})
  })
  await page.route(origin + '/v1/watch/sandbox/chat', route => {
    assert.equal(route.request().method(),'POST')
    const body = route.request().postDataJSON()
    posts.push(body)
    if (body.llm_config_version !== media.llm_config_version) {
      return route.fulfill({status:409,json:{error:'llm_config_changed'}})
    }
    const isFirst = media === a
    return route.fulfill({json:{
      ok:true, model:media.llm_api_model, provider:'openai_chat', latency_ms:1, warnings:[],
      user_summary:isFirst ? 'A 模型的合成输入' : 'B 模型的合成输入',
      decision:isFirst ? firstDecision : {action:'reply',text:'B 模型的合成回复',gift:null},
    }})
  })
  try {
    await navigate('试聊与统计')
    const trial = page.locator('article').filter({has:page.getByRole('heading',{name:'人设试聊', exact:true})})
    const start = trial.getByRole('button',{name:'开始试聊', exact:true})
    const oldRound = trial.getByText('A 模型的合成输入',{exact:true})
    await start.click()
    await oldRound.waitFor()
    assert.deepEqual(posts.map(({llm_config_version,history}) => [llm_config_version,history]),
      [[a.llm_config_version,[]]])

    media = b
    const refreshing = page.waitForRequest(req => req.url() === mediaPath && req.method() === 'GET')
    await trial.getByRole('button',{name:'继续试聊', exact:true}).click()
    await refreshing
    await trial.getByRole('status').filter({hasText:'主对话 API 配置已变更'}).waitFor()
    await oldRound.waitFor({state:'detached'})
    assert.equal(await trial.getByRole('button',{name:'处理中…', exact:true}).isDisabled(),true)
    assert.equal(posts.length,2)
    assert.equal(posts[1].llm_config_version,a.llm_config_version)
    assert.deepEqual(posts[1].history,[
      {role:'user',content:'A 模型的合成输入'},
      {role:'assistant',content:JSON.stringify(firstDecision)},
    ])

    releaseRefresh()
    await trial.getByText(/sandbox-model-b · 切换人设/).waitFor()
    assert.deepEqual(reads,[a.llm_config_version,b.llm_config_version])
    assert.equal(posts.length,2)
    assert.equal(await oldRound.count(),0)
    await start.click()
    await trial.getByText('B 模型的合成输入',{exact:true}).waitFor()
    assert.equal(posts.length,3)
    assert.equal(posts[2].llm_config_version,b.llm_config_version)
    assert.deepEqual(posts[2].history,[])
    console.log('PASS trial config conflict clears old rounds, refetches, and sends empty history only after a new click')
  } finally {
    releaseRefresh()
  }
}
