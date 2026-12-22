import assert from 'node:assert/strict'

// Driven by the intercepted desktop page in .deployment/reader/watch-desk.test.mjs.
export async function checkPersonaSwitch(page, origin, navigate) {
  const presets = [
    {id: 'fixture-first', label: '甲预设', name: '第一位', instructions: '甲正文', persona_version: '1'.repeat(32)},
    {id: 'fixture-second', label: '乙预设', name: '第二位', instructions: '乙正文', persona_version: '2'.repeat(32)},
  ]
  let active = {
    name: '原昵称', instructions: '原正文', revision: 7,
    persona_version: '3'.repeat(32), persistence: 'process_only', applied: false,
  }
  const writes = []
  let failNext = true
  await page.route(origin + '/v1/persona', route => {
    if (route.request().method() !== 'PUT') return route.fulfill({json: active})
    const body = route.request().postDataJSON()
    writes.push(['apply', body])
    if (failNext) {
      failNext = false
      return route.fulfill({status: 409, json: {error: 'stale'}})
    }
    active = {...active, ...body, revision: active.revision + 1, persona_version: '4'.repeat(32)}
    return route.fulfill({json: active})
  })
  await page.route(origin + '/v1/watch/personas', route => {
    if (route.request().method() !== 'POST') return route.fulfill({json: {presets}})
    const body = route.request().postDataJSON()
    writes.push(['save', body])
    const preset = {...body, id:body.id || 'fixture-generated', label:body.label || [...body.name].slice(0,64).join('')}
    return route.fulfill({json: {preset, presets}})
  })
  await navigate('人设工作室')
  const first = page.locator('.persona-preset-row').filter({has: page.getByText('甲预设', {exact: true})})
  const second = page.locator('.persona-preset-row').filter({has: page.getByText('乙预设', {exact: true})})
  const label = page.getByLabel('预设标签（可选）')
  const name = page.getByLabel('人设昵称')
  const text = page.getByLabel('风格与指令')
  await first.getByRole('button', {name: '载入编辑'}).click()
  await label.fill('甲草稿标签')
  await name.fill('甲草稿昵称')
  await text.fill('甲未保存正文')
  await second.getByRole('button', {name: '切换生效'}).click()
  await page.getByRole('alert').filter({hasText: '配置与当前状态冲突'}).waitFor()
  await first.getByText('编辑中', {exact: true}).waitFor()
  assert.equal(await second.getByText('编辑中', {exact: true}).count(), 0)
  assert.equal(await label.inputValue(), '甲草稿标签')
  assert.equal(await name.inputValue(), '甲草稿昵称')
  assert.equal(await text.inputValue(), '甲未保存正文')
  await page.getByRole('button', {name: '更新当前预设', exact: true}).click()
  await page.getByText('已更新自定义人设「甲草稿标签」。').waitFor()
  assert.deepEqual(writes, [
    ['apply', {name: '第二位', instructions: '乙正文', revision: 7}],
    ['save', {id: 'fixture-first', label: '甲草稿标签', name: '甲草稿昵称', instructions: '甲未保存正文'}],
  ])
  await second.getByRole('button', {name: '切换生效'}).click()
  await second.getByText('编辑中', {exact: true}).waitFor()
  assert.equal(await label.inputValue(), '乙预设')
  assert.equal(await name.inputValue(), '第二位')
  assert.equal(await text.inputValue(), '乙正文')
  assert.deepEqual(writes.at(-1), ['apply', {name: '第二位', instructions: '乙正文', revision: 7}])
  await page.getByText(/直连 API 只使用前 1500 个字符/).waitFor()
  const longName = '昀'.repeat(80)
  await name.fill(longName)
  await text.fill('a'.repeat(1501))
  await label.fill('   ')
  await page.getByRole('button', {name: '另存为新预设', exact: true}).click()
  await page.getByText('已保存自定义人设「' + longName.slice(0, 64) + '」，之后可随时一键切换。').waitFor()
  assert.deepEqual(writes.at(-1), ['save', {name:longName, instructions:'a'.repeat(1501), label:''}])
  console.log('PASS empty preset label deferred to server; 1500-character API boundary visible')
  console.log('PASS rejected preset switch preserves target, label, nickname, text and next overwrite; successful switch updates all')
}
