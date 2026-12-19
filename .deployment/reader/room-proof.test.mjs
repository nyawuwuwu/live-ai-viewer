import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import test from 'node:test';

async function runReader(caseData) {
  const realTemp = await realpath(tmpdir());
  const folder = await mkdtemp(join(realTemp, 'viewer-room-proof-'));
  try {
    const moduleDir = join(folder, 'node_modules', 'playwright-core');
    await mkdir(moduleDir, { recursive: true });
    await writeFile(join(moduleDir, 'package.json'), '{"type":"module","exports":"./index.js"}');
    await writeFile(join(moduleDir, 'index.js'), await readFile(new URL('./fixtures/room-proof-playwright.mjs', import.meta.url)));
    for (const file of ['reader.mjs', 'outputs.mjs']) {
      await writeFile(join(folder, file), await readFile(new URL(file, import.meta.url)));
    }
    const child = spawn(process.execPath, ['reader.mjs','./unused', String(caseData.target || '42'),...(caseData.writer ? ['writer'] : [])], {
      cwd: folder, env: { PATH: process.env.PATH, ...(process.platform === 'win32' ? { SystemRoot: process.env.SystemRoot } : {}),
        SYNTHETIC_ROOM: JSON.stringify(caseData) }, stdio: ['pipe', 'pipe', 'pipe'],
    });
    const closed = once(child, 'close');
    const rows = [], events = [];
    let navigated = false, triedWrite = false;
    createInterface({ input: child.stderr }).on('line', line => events.push(JSON.parse(line)));
    createInterface({ input: child.stdout }).on('line', line => {
      const row = JSON.parse(line);
      rows.push(row);
      if (caseData.writeProbe && row.status === 'playing' && !triedWrite) {
        triedWrite = true;
        child.stdin.write(JSON.stringify({kind:'permissions', revision:37, scan:false}) + '\n');
        child.stdin.write(JSON.stringify({kind:'chat', revision:37, id:'dry-write', text:'synthetic'}) + '\n');
      }
      if (row.receipt === 'dry-write') child.stdin.end();
      if (row.status === 'room_unverified' && rows.some(r => r.status === 'chat_only')) {
        navigated = true;
        return;
      }
      if (!caseData.next && (row.status === 'room_unverified' || row.localPreview)) child.stdin.end();
      if (caseData.next && navigated && (row.status === 'chat_only' || row.roomRejection === 'room_mismatch')) child.stdin.end();
    });
    // Give a denial time to survive the next poll; close only this synthetic process.
    const limit = setTimeout(() => child.stdin.end(), caseData.next ? 950 : 900);
    const hard = setTimeout(() => child.kill(), 3800);
    try {
      const [code] = await closed;
      assert.equal(code, 0);
    } finally {
      clearTimeout(limit); clearTimeout(hard);
    }
    return { rows, events };
  } finally {
    assert.equal(dirname(await realpath(folder)), realTemp);
    await rm(folder, { recursive: true, force: true });
  }
}

test('same numeric room with a trailing slash must re-attest and resume', async () => {
  const {rows} = await runReader({next:'42/'});
  assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.lines.includes('verified before navigation')));
  assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.lines.includes('verified after navigation')), JSON.stringify(rows));
  assert.ok(rows.some(r => r.roomRejection === 'navigation_changed'));
});
for (const next of ['43', '42/']) {
  test('foreign room after binding cannot collect or publish new input at ' + next, async () => {
    const {rows, events} = await runReader({next,foreign:true});
    assert.ok(rows.some(r => r.roomRejection === 'room_mismatch' && r.exactRoom === false));
    assert.ok(!rows.some(r => r.lines?.includes('verified after navigation')));
    assert.ok(!events.some(e => e.type === 'capture' && e.afterNavigation));
  });
}
for (const [scenario, reason] of [[{missing:true}, 'metadata_missing'], [{conflict:true}, 'metadata_conflict']]) {
  test('different no-capture diagnostics: ' + reason, async () => {
    const {rows, events} = await runReader(scenario);
    assert.ok(rows.some(r => r.status === 'room_unverified' && r.exactRoom === false && r.roomRejection === reason));
    assert.ok(!rows.some(r => r.lines || r.jpeg || r.wav));
    assert.ok(!events.some(e => e.type === 'capture' && e.mode !== 'local-preview'));
    if (reason === 'metadata_conflict') assert.ok(!events.some(e => e.type === 'capture'));
  });
}

test('top requested route with missing metadata publishes only bounded owner preview', async () => {
  const {rows, events} = await runReader({missing:true,preview:true});
  const previews = rows.filter(row => row.localPreview);
  assert.equal(previews.length, 1);
  assert.deepEqual(Object.keys(previews[0]).sort(), ['localPreview','observationEpoch']);
  assert.equal(previews[0].localPreview.room, '42');
  assert.ok(previews[0].localPreview.jpeg.startsWith('/9h'));
  assert.ok(events.some(e => e.type === 'pixels' && e.mode === 'local-preview'));
  assert.ok(!events.some(e => e.type === 'capture' && /chat|gift|textarea|uname|userinfo|visitor-hint/.test(e.selector)));
  assert.ok(!rows.some(r => r.exactRoom || r.lines || r.wav || r.jpeg || r.menu));
});

for (const [scenario, label] of [
  [{missing:true,preview:true,startPath:'43'}, 'foreign numeric route'],
  [{preview:true,conflict:true}, 'conflicting room metadata'],
  [{missing:true,preview:true,challenge:true}, 'browser verification modal'],
  [{missing:true,preview:true,tainted:true}, 'video cannot be rasterized'],
  [{missing:true,preview:true,duringPreview:true}, 'navigation during pixel capture'],
  [{missing:true,preview:true,writer:true}, 'optional auxiliary chat reader'],
]) {
  test('owner preview fails closed: ' + label, async () => {
    const {rows} = await runReader(scenario);
    assert.ok(!rows.some(r => r.localPreview || r.exactRoom || r.lines || r.wav || r.jpeg || r.menu));
  });
}

test('verified primary chat no longer hides the same-room player; new read lane cannot send', async () => {
  const {rows, events} = await runReader({child:true,writeProbe:true,topPaused:true});
  const row = rows.find(r => r.status === 'playing' && r.exactRoom && r.jpeg);
  assert.ok(row, JSON.stringify(rows));
  assert.equal(row.readOnlyVideo, true);
  assert.equal(row.loggedIn, true);
  assert.deepEqual(row.lines, ['verified before navigation']);
  assert.ok(events.some(e => e.type === 'pixels' && e.actor === 'child' && e.mode === 'media-only'));
  assert.ok(!events.some(e => e.actor === 'child' && /chat-items|gift|textarea/.test(e.selector)));
  assert.ok(rows.some(r => r.receipt === 'dry-write' && r.outcome === 'blocked'));
});

for (const [scenario, label] of [
  [{childForeign:true}, 'foreign metadata on matching iframe route'],
  [{childWrongPath:true}, 'other iframe route'],
  [{childUnproved:true}, 'no iframe identity'],
  [{childChallenge:true}, 'iframe browser verification'],
  [{reloadChild:true}, 'same-URL iframe reload during sampling'],
]) {
  test('iframe supplement preserves primary-only chat when refusing ' + label, async () => {
    const {rows} = await runReader({child:true,...scenario});
    assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.lines.includes('verified before navigation')));
    assert.ok(!rows.some(r => r.jpeg || r.wav || r.readOnlyVideo || r.lines?.includes('secondary text must not escape')));
  });
}

test('playing proved iframe with unreadable pixels reports unavailable picture, not a room failure', async () => {
  const {rows} = await runReader({child:true,childTainted:true});
  const row = rows.find(r => r.videoFrameUnavailable);
  assert.ok(row?.status === 'playing' && row.exactRoom && row.readOnlyVideo && !row.jpeg);
  assert.deepEqual(row.lines, ['verified before navigation']);
});

test('activity wrapper room proves embedded /blanc/ room via BilibiliLive and delivers first frame', async () => {
  const {rows} = await runReader({
    target: '31421411', canonicalId: '31421411', startPath: '31421411',
    activity: true, childBilibiliLive: true, childLoggedIn: true,
  });
  const row = rows.find(r => r.status === 'playing' && r.exactRoom && r.jpeg);
  assert.ok(row, JSON.stringify(rows));
  assert.equal(row.loggedIn, true);
  assert.equal(row.readOnlyVideo, undefined);
  assert.deepEqual(row.lines, ['activity child chat']);
});

test('activity wrapper room refuses mismatched embedded /blanc/ room', async () => {
  const {rows} = await runReader({
    target: '31421411', canonicalId: '31421411', startPath: '31421411',
    activity: true, childBilibiliLive: true, childForeign: true, childBlancId: '43',
  });
  assert.ok(rows.some(r => r.status === 'room_unverified' && r.roomRejection === 'room_mismatch'), JSON.stringify(rows));
  assert.ok(!rows.some(r => r.jpeg || r.exactRoom));
});

test('guest window challenge or login modal emits verify/login immediately even without room metadata', async () => {
  const verifyRun = await runReader({ missing: true, challenge: true });
  assert.ok(verifyRun.rows.some(r => r.status === 'verify' && r.loggedIn === false), JSON.stringify(verifyRun.rows));
  const loginRun = await runReader({ missing: true, loginModal: true });
  assert.ok(loginRun.rows.some(r => r.status === 'login' && r.loggedIn === false), JSON.stringify(loginRun.rows));
  const childVerifyRun = await runReader({
    target: '31421411', canonicalId: '31421411', startPath: '31421411',
    activity: true, childUnproved: true, childChallenge: true,
  });
  assert.ok(childVerifyRun.rows.some(r => r.status === 'verify' && r.loggedIn === false), JSON.stringify(childVerifyRun.rows));
});

test('unrelated page-wide offline text does not hide a playable embedded player', async () => {
  const {rows} = await runReader({ child: true, topPaused: true, bodyOfflineNoise: true });
  const row = rows.find(r => r.status === 'playing' && r.exactRoom && r.jpeg);
  assert.ok(row, JSON.stringify(rows));
  assert.ok(!rows.some(r => r.status === 'offline'));
});

test('short room id switching to canonical room id re-attests without room_mismatch', async () => {
  const {rows} = await runReader({
    target: '6', shortId: '6', canonicalId: '7734200', startPath: '6', next: '7734200',
  });
  assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.lines.includes('verified before navigation')), JSON.stringify(rows));
  assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.lines.includes('verified after navigation')), JSON.stringify(rows));
  assert.ok(!rows.some(r => r.roomRejection === 'room_mismatch'), JSON.stringify(rows));
});
