import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import test from 'node:test';

async function runReader(caseData, expectedCode = 0) {
  const realTemp = await realpath(tmpdir());
  const folder = await mkdtemp(join(realTemp, 'viewer-room-proof-'));
  try {
    const moduleDir = join(folder, 'node_modules', 'playwright-core');
    await mkdir(moduleDir, { recursive: true });
    await writeFile(join(moduleDir, 'package.json'), '{"type":"module","exports":"./index.js"}');
    await writeFile(join(moduleDir, 'index.js'), await readFile(new URL('./fixtures/room-proof-playwright.mjs', import.meta.url)));
    for (const file of ['reader.mjs', 'outputs.mjs', 'battery-balance.mjs']) {
      await writeFile(join(folder, file), await readFile(new URL(file, import.meta.url)));
    }
    if (caseData.afterDelivery || caseData.scanProbe || caseData.accountProbe) {
      // Stub only click/scan effects. The actual browser account binder and
      // verifier still execute against the synthetic renderer objects.
      await writeFile(join(folder, 'account-proof.mjs'), await readFile(join(folder, 'outputs.mjs')));
      await writeFile(join(folder, 'outputs.mjs'),
        "export { lockPageAccount, samePageAccount } from './account-proof.mjs';\n" +
        'export const deliver = frame => frame.syntheticDelivery();\n' +
        'export const scan = (frame, active) => frame.syntheticScan(active);\n');
    }
    const child = spawn(process.execPath, ['reader.mjs','./unused', String(caseData.target || '42'),...(caseData.writer ? ['writer'] : [])], {
      cwd: folder, env: { PATH: process.env.PATH, ...(process.platform === 'win32' ? { SystemRoot: process.env.SystemRoot } : {}),
        SYNTHETIC_ROOM: JSON.stringify(caseData) }, stdio: ['pipe', 'pipe', 'pipe'],
    });
    const closed = once(child, 'close');
    const rows = [], events = [];
    let navigated = false, triedWrite = false, triedScan = false, triedAccountWrite = false, retriedAfterLoss = false;
    const command = payload => child.stdin.write(JSON.stringify(payload) + '\n');
    createInterface({ input: child.stderr }).on('line', line => {
      const e = JSON.parse(line);
      events.push(e);
      if (caseData.closeDuringLaunch && e.type === 'launch-pending') child.stdin.end();
      if (caseData.revokeScan && e.type === 'scan-start')
        child.stdin.write(JSON.stringify({kind:'permissions', revision:38, scan:false}) + '\n');
      if (caseData.mediaEpochDuringScan && e.type === 'scan-start' && e.number === 1) {
        // Same ordering as the service for an audio-only observation change.
        command({kind:'media', audioEpoch:3, observationEpoch:1, audio:true});
        command({kind:'permissions', revision:38, scan:true});
      }
    });
    createInterface({ input: child.stdout }).on('line', line => {
      const row = JSON.parse(line);
      rows.push(row);
      if (caseData.closeMode && (row.status === 'opening' || row.writerStatus === 'opening')) child.stdin.end();
      if (caseData.scanProbe && row.status === 'playing' && !triedScan) {
        triedScan = true;
        child.stdin.write(JSON.stringify({kind:'media', audioEpoch:2, observationEpoch:0, audio:true}) + '\n');
        child.stdin.write(JSON.stringify({kind:'permissions', revision:37, scan:true}) + '\n');
      }
      if (caseData.writeProbe && row.status === 'playing' && !triedWrite) {
        triedWrite = true;
        child.stdin.write(JSON.stringify({kind:'permissions', revision:37, scan:false}) + '\n');
        child.stdin.write(JSON.stringify({kind:'chat', revision:37, id:'dry-write', text:'synthetic'}) + '\n');
      }
      if (row.receipt === 'dry-write') child.stdin.end();
      if (caseData.accountProbe) {
        if (row.status === 'playing' && !triedScan) {
          triedScan = true;
          command({kind:'permissions', revision:37, scan:true});
          if (caseData.accountProbe === 'guest')
            command({kind:'gift', id:'guest-probe', revision:37});
        }
        if (row.menu && !triedAccountWrite && ['same', 'after-click'].includes(caseData.accountProbe)) {
          triedAccountWrite = true;
          command({kind:'gift', id:'account-probe', revision:37});
        }
        if (row.status === 'playing' && !retriedAfterLoss && rows.some(r => r.roomRejection === 'account_changed')) {
          retriedAfterLoss = true;
          // The fixture has restored its original account in the meantime.
          command({kind:'permissions', revision:38, scan:true});
          command({kind:'gift', id:'after-loss-probe', revision:38});
        }
      }
      if (row.status === 'room_unverified' && rows.some(r => r.status === 'chat_only')) {
        navigated = true;
        return;
      }
      if (!caseData.next && !caseData.accountProbe && (row.status === 'room_unverified' || row.localPreview)) child.stdin.end();
      if (caseData.next && navigated && (row.status === 'chat_only' || row.roomRejection === 'room_mismatch')) child.stdin.end();
    });
    // Give a denial time to survive the next poll; close only this synthetic process.
    const limit = setTimeout(() => child.stdin.end(), caseData.scanProbe || caseData.accountProbe ? 1700 : (caseData.next ? 950 : 900));
    const hard = setTimeout(() => child.kill(), caseData.closeMode || caseData.closeDuringLaunch ? 6500 : 3800);
    try {
      const [code] = await closed;
      assert.equal(code, expectedCode, JSON.stringify(rows));
    } finally {
      clearTimeout(limit); clearTimeout(hard);
    }
    return { rows, events };
  } finally {
    assert.equal(dirname(await realpath(folder)), realTemp);
    await rm(folder, { recursive: true, force: true });
  }
}

function walletForSample(rows, sample) {
  assert.equal(sample.batteryBalance, null);
  const answer = rows.find(row => row.kind === 'wallet_sighting' && row.readId === sample.walletReadId);
  if (!answer) return null;
  assert.ok(rows.indexOf(sample) < rows.indexOf(answer));
  assert.equal(answer.observationEpoch, sample.observationEpoch);
  assert.equal(answer.resolvedRoomId, sample.resolvedRoomId);
  assert.deepEqual(Object.keys(answer).sort(), [
    'batteryBalance','kind','observationEpoch','readId','resolvedRoomId','resolvedShortId',
  ]);
  return answer.batteryBalance;
}

for (const [name, entries, expected] of [
  ['verified zero', [{text:'0'}], 0],
  ['duplicate display format', [{text:'1,280'}, {text:'1280'}], 1280],
  ['explicit wallet-row label', [{tag:'.wallet-balance', text:'电池余额：0.5万'}], 5000],
  ['wallet footer with adjacent label', [{tag:'.battery',label:'电池余额：',text:'256'}], 256],
  ['unscoped unlabelled badges are not read', [
    {unscoped:true,tag:'.battery',text:'12'},
    {unscoped:true,tag:'.gold-seed',text:'14'},
    {unscoped:true,tag:'.battery-balance',text:'20'},
  ], null],
  ['generic badges in wallet without battery balance evidence are ignored', [
    {tag:'.battery',text:'12'},{tag:'.gold-seed',text:'14'},
    {tag:'.balance',text:'15 电池'},
  ], null],
  ['positive inline label in wallet row', [{atRoot:true,row:'.wallet-balance',text:'电池余额：356'}], 356],
  ['font-size-zero nonblank value in visible wallet box', [{text:'777',zeroGlyph:true}], null],
  ['font-size-zero label cannot authorize a generic value', [{tag:'.battery', label:'电池余额', zeroLabel:true, text:'772'}], null],
  ['unpainted indentation whitespace is harmless', [{text:'720',collapsedWhitespace:true}], 720],
  ['ambiguous rendered placeholder on positively identified value', [
    {text:'--'}, {text:'75'},
  ], null],
  ['clipped or occluded numeric value unavailable', [
    {text:'101',clipped:true}, {text:'75',overlay:true}, {text:'18',textClip:true},
  ], null],
  ['noninteractive cover and transparent glyphs do not qualify although hit tests succeed', [
    {text:'501',pointerCover:true}, {text:'504',transparent:true}, {text:'507',transparentFill:true},
  ], null],
  ['transparent or paint-occluded label cannot authorize generic value', [
    {tag:'.battery',label:'电池余额',text:'501',pointerCoverLabel:true},
    {tag:'.gold-seed',label:'电池余额',text:'507',transparentLabel:true},
  ], null],
  ['clipped, hidden or occluded label does not authorize a generic value', [
    {tag:'.battery',label:'电池余额',text:'101',clippedLabel:true},
    {tag:'.gold-seed',label:'电池余额',text:'75',overlayLabel:true},
    {tag:'.battery',label:'电池余额',text:'18',hiddenLabel:true},
  ], null],
  ['foreign-currency-only label', [{tag:'.wallet-bar > span',label:'银瓜子',text:'256'}], null],
  ['conflicting values', [{text:'12'},{text:'13'}], null],
  ['malformed decimal with another candidate', [{text:'12'},{text:'12.3'}], null],
  ['price button popup and hidden wallet', [
    {text:'102', ancestor:'.gift-item'}, {text:'103', ancestor:'.preset'},
    {text:'104', ancestor:'button'}, {text:'105', ancestor:'.recharge-btn'},
    {text:'106', ancestor:'[role="dialog"]'}, {text:'107', ancestor:'.pay-panel'},
    {text:'108', ancestor:'.bl-dialog'}, {text:'109', ancestor:'.recharge-panel'},
    {text:'25', hidden:true}, {text:'555', inside:'.gift-item'},
    {tag:'.wallet-balance', text:'金瓜子 54'},
  ], null],
]) {
  test('owner-only wallet: ' + name, async () => {
    const {rows} = await runReader({wallet:true, walletEntries:entries});
    const row = rows.find(r => r.status === 'chat_only' && r.exactRoom);
    assert.ok(row?.loggedIn);
    assert.equal(walletForSample(rows, row), expected);
    assert.ok(!rows.some(r => 'walletTexts' in r));
  });
}
for (const scenario of [{walletNoObserver:true}, {walletObserverV1:true}, {walletObserverStalls:true}]) {
  test('wallet paint proof unsupported or timed out: ' + JSON.stringify(scenario), async () => {
    const {rows, events} = await runReader({wallet:true, walletEntries:[{text:'1131'}], ...scenario});
    assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.batteryBalance === null));
    if (!scenario.walletNoObserver) assert.ok(events.some(e => e.type === 'wallet-observer-disconnected'));
  });
}
test('wallet-only renderer timeout still publishes verified chat without a balance', async () => {
  const {rows, events} = await runReader({wallet:true, walletEvaluateStalls:true, walletEntries:[{text:'331'}]});
  assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.batteryBalance === null &&
    r.lines.includes('verified before navigation')));
  const probes = events.filter(e => e.type === 'wallet-probe-entered');
  assert.equal(probes.length, 1);
  assert.equal(probes[0].observedPrimary, true);
  assert.ok(rows.filter(r => r.status === 'chat_only').length > 1);
  assert.ok(!rows.some(r => r.kind === 'wallet_sighting'));
});
test('expired wallet evaluation does not start reading DOM after renderer resumes', async () => {
  const {rows, events} = await runReader({wallet:true, walletEvaluationArrivesLate:true, walletEntries:[{text:'999'}]});
  assert.ok(rows.some(r => r.status === 'chat_only' && r.exactRoom && r.batteryBalance === null));
  assert.ok(!events.some(e => e.selector === '#gift-control-vm, .gift-control-panel'));
});
for (const scenario of [{visitor:true}, {writer:true}, {missing:true}, {conflict:true}, {loginModal:true}]) {
  test('no wallet DOM access without reader proof: ' + JSON.stringify(scenario), async () => {
    const {rows, events} = await runReader({wallet:true, walletEntries:[{text:'5521'}], ...scenario});
    assert.ok(rows.length > 0);
    assert.ok(!rows.some(r => r.batteryBalance != null || 'walletTexts' in r));
    assert.ok(!events.some(e => e.selector === '#gift-control-vm, .gift-control-panel'));
  });
}
for (const [label, visibility, expected] of [
  ['visible', {}, 117],
  ['hidden', {frameHidden:true}, null],
  ['clipped', {frameClipped:true}, null],
  ['covered', {frameOverlay:true}, null],
  ['covered without intercepting input', {framePointerCover:true}, null],
]) {
  test('activity iframe wallet ancestor: ' + label, async () => {
    const {rows} = await runReader({activity:true, childBilibiliLive:true, childLoggedIn:true,
      childWallet:true, walletEntries:[{text:'117'}], ...visibility});
    const row = rows.find(r => r.status === 'playing' && r.exactRoom);
    assert.ok(row?.loggedIn);
    assert.equal(walletForSample(rows, row), expected);
  });
}
test('separately verified video publishes only the primary wallet', async () => {
  const {rows, events} = await runReader({wallet:true, walletEntries:[{text:'321'}], child:true, topPaused:true});
  const row = rows.find(r => r.status === 'playing' && r.readOnlyVideo);
  assert.ok(row);
  assert.equal(walletForSample(rows, row), 321);
  assert.ok(!events.some(e => e.actor === 'child' && e.selector === '#gift-control-vm, .gift-control-panel'));
});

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
  assert.equal(row.resolvedRoomId, '31421411');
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
  const reports = rows.filter(r => r.exactRoom);
  assert.ok(reports.length >= 2);
  assert.ok(reports.every(r => r.resolvedRoomId === '7734200' && r.resolvedShortId === '6'));
});

test('writer reports canonical and short room IDs only with current exact proof', async () => {
  const {rows} = await runReader({writer:true, target:'6', shortId:'6', canonicalId:'7734200'});
  assert.ok(rows.some(r => r.writerReady && r.exactRoom && r.resolvedRoomId === '7734200' && r.resolvedShortId === '6'));
  assert.ok(!rows.some(r => !r.exactRoom && ('resolvedRoomId' in r || 'resolvedShortId' in r)));
});

test('a textarea alone cannot prove login; an ambiguous, disabled or blocked account cannot write', async t => {
  const cases = [
    ['positive profile and editable input', {}, true],
    ['missing profile', {noProfile:true}, false], ['hidden profile', {hiddenProfile:true}, false],
    ['conflicting profiles', {conflictingProfiles:true}, false], ['two editors', {twoEditors:true}, false],
    ['disabled editor', {disabled:true}, false], ['readonly editor', {readOnly:true}, false],
    ['inert editor', {inert:true}, false], ['visible visitor notice', {visitor:true}, false],
    ['top-level visitor notice', {topVisitor:true}, false], ['top-level payment dialog', {topPayment:true}, false],
  ];
  for (const [label, values, expected] of cases) await t.test(label, async () => {
    const {rows} = await runReader({activity:true, childLoggedIn:true, ...values});
    const row = rows.find(r => r.status === 'playing' && r.exactRoom);
    assert.ok(row);
    assert.equal(row.loggedIn, expected);
  });
});

for (const afterDelivery of ['changed', 'navigated']) {
  test('a synthetic submitted result becomes unknown after proof loss: ' + afterDelivery, async () => {
    const {rows, events} = await runReader({preview:true, writeProbe:true, afterDelivery});
    assert.equal(events.filter(e => e.type === 'synthetic-delivery').length, 1);
    const receipts = rows.filter(r => r.receipt === 'dry-write');
    assert.deepEqual(receipts.map(r => r.outcome), ['unknown']);
    assert.ok(rows.some(r => r.status === 'room_unverified'));
  });
}

test('activity wrapper checks other candidates before selecting; every acquired handle is disposed even on a scroll error', async () => {
  const {rows,events} = await runReader({activity:true, peers:['43','44'], failScroll:true});
  assert.ok(rows.some(r => r.status === 'playing' && r.exactRoom && r.resolvedRoomId === '42'));
  for (const actor of ['peer0','peer1','child']) assert.ok(events.some(e => e.type === 'identity' && e.actor === actor));
  const handles = events.filter(e => e.type === 'frame-handle');
  assert.ok(handles.some(e => e.event === 'acquired'));
  assert.ok(handles.every(e => e.actor === 'child'));
  assert.equal(handles.filter(e => e.event === 'acquired').length, handles.filter(e => e.event === 'disposed').length);
});

for (const [peers, reason] of [[['42'],'metadata_conflict'], [Array(8).fill('43'),'document_unverified']]) {
  test('activity wrapper refuses ambiguous or unexamined candidates: ' + reason, async () => {
    const {rows,events} = await runReader({activity:true, peers});
    assert.ok(rows.some(r => r.roomRejection === reason));
    assert.ok(!rows.some(r => r.exactRoom || r.jpeg || r.lines || r.resolvedRoomId));
    assert.ok(!events.some(e => e.type === 'frame-handle'));
    assert.ok(events.filter(e => e.type === 'identity').length <= 8);
  });
}

test('audio is drained during a long read-only scan, and overflow is a per-drain delta', async () => {
  const {rows,events} = await runReader({preview:true, scanProbe:true});
  assert.ok(events.some(e => e.type === 'audio-drained-during-scan'));
  assert.equal(events.filter(e => e.type === 'scan-start').length, 1);
  const audio = rows.filter(r => r.wav && r.audioEpoch === 2);
  assert.ok(audio.length >= 2);
  assert.deepEqual(audio.filter(r => r.audioOverflowSamples).map(r => r.audioOverflowSamples), [20*4096 - 64000]);
  assert.deepEqual(rows.filter(r => r.menu).map(r => [r.revision, r.menu.length]), [[37, 1]]);
});

test('revocation during an in-flight read-only scan suppresses late menu publication', async () => {
  const {rows,events} = await runReader({preview:true, scanProbe:true, revokeScan:true});
  assert.ok(events.some(e => e.type === 'scan-end' && !e.current));
  assert.ok(!rows.some(r => r.menu));
});

test('an audio observation epoch drops the old scan and publishes only the rescan revision', async () => {
  const {rows,events} = await runReader({preview:true, scanProbe:true, mediaEpochDuringScan:true});
  assert.deepEqual(events.filter(e => e.type === 'scan-end').map(e => [e.number,e.current]), [[1,false],[2,true]]);
  assert.ok(rows.some(row => row.status === 'playing' && row.observationEpoch === 0));
  assert.ok(rows.some(row => row.status === 'playing' && row.observationEpoch === 1));
  assert.deepEqual(rows.filter(row => row.menu).map(row => [row.revision,row.menu.map(item => item.name)]),
    [[38,['synthetic menu item 2']]]);
  assert.equal(events.filter(e => e.type === 'synthetic-account-binding').length, 1);
});

test('same renderer account permits a scan and synthetic action across polls', async () => {
  const {rows,events} = await runReader({preview:true, accountProbe:'same'});
  assert.ok(rows.filter(row => row.status === 'playing' && row.loggedIn).length >= 2);
  assert.deepEqual(rows.filter(row => row.menu).map(row => row.revision), [37]);
  assert.deepEqual(rows.filter(row => row.receipt).map(row => [row.receipt,row.outcome]), [['account-probe','submitted']]);
  assert.equal(events.filter(e => e.type === 'synthetic-account-binding').length, 1);
  assert.equal(events.filter(e => e.type === 'synthetic-delivery').length, 1);
  assert.ok(!rows.some(row => row.roomRejection === 'account_changed'));
  assert.doesNotMatch(JSON.stringify(rows), /741005[23]|space\.bilibili\.com|"uid"/);
});
for (const accountProbe of ['between-ticks','without-profile','before-scan-completion','before-menu','new-document','after-click']) {
  test('Reader revokes once and never adopts another/restored account: ' + accountProbe, async () => {
    const {rows,events} = await runReader({preview:true, accountProbe});
    const revokes = rows.filter(row => row.roomRejection === 'account_changed');
    assert.deepEqual(revokes, [{status:'room_unverified',exactRoom:false,roomRejection:'account_changed'}]);
    const later = rows.slice(rows.indexOf(revokes[0]) + 1);
    assert.ok(later.some(row => row.status === 'playing' && row.exactRoom && row.loggedIn === false && row.readOnlyVideo === true));
    assert.ok(!later.some(row => row.loggedIn || row.menu || row.walletReadId || row.kind === 'wallet_sighting'));
    assert.ok(later.some(row => row.receipt === 'after-loss-probe' && row.outcome === 'blocked'));
    assert.equal(events.filter(e => e.type === 'synthetic-account-binding').length, 1);
    assert.equal(events.filter(e => e.type === 'synthetic-delivery').length, accountProbe === 'after-click' ? 1 : 0);
    if (accountProbe === 'after-click') assert.deepEqual(rows.filter(row => row.receipt === 'account-probe').map(row => row.outcome), ['unknown']);
    if (accountProbe === 'before-menu' || accountProbe === 'before-scan-completion') assert.ok(!rows.some(row => row.menu));
    assert.doesNotMatch(JSON.stringify({rows,events}), /741005[23]|space\.bilibili\.com|"uid"/);
  });
}
test('a never-bound guest can watch without account-change warnings or outputs', async () => {
  const {rows,events} = await runReader({preview:true, accountProbe:'guest'});
  assert.ok(rows.some(row => row.status === 'playing' && row.exactRoom && row.loggedIn === false));
  assert.ok(rows.some(row => row.receipt === 'guest-probe' && row.outcome === 'blocked'));
  assert.ok(!rows.some(row => row.roomRejection === 'account_changed' || row.menu));
  assert.ok(!events.some(e => ['synthetic-account-binding','synthetic-delivery','scan-start'].includes(e.type)));
});

const terminalRows = rows => rows.filter(r =>
  ['closed', 'cleanup_unknown'].includes(r.writerStatus ?? r.status));

test('clean Reader exit waits until the persistent browser disconnects', async () => {
  const {rows,events} = await runReader({closeMode:'late-disconnect'});
  assert.deepEqual(terminalRows(rows), [{status:'closed'}]);
  assert.deepEqual(rows.at(-1), {status:'closed'});
  assert.equal(events.filter(e => e.type === 'context-close-request').length, 1);
  assert.ok(events.some(e => e.type === 'context-closed'));
  assert.ok(events.some(e => e.type === 'browser-disconnected'));
});

test('writer close refusal revokes authority and reports cleanup_unknown, never closed', async () => {
  const {rows,events} = await runReader({writer:true, closeMode:'refused'}, 1);
  assert.deepEqual(terminalRows(rows), [
    {writer:true, writerReady:false, exactRoom:false, writerStatus:'cleanup_unknown'},
  ]);
  assert.equal(events.filter(e => e.type === 'context-close-request').length, 1);
});

test('Reader must not claim closure after a missing close acknowledgement', async t => {
  for (const closeMode of ['pending', 'no-context-event', 'no-disconnect']) {
    await t.test(closeMode, async () => {
      const {rows,events} = await runReader({closeMode}, 1);
      assert.deepEqual(terminalRows(rows), [{status:'cleanup_unknown'}]);
      assert.equal(events.filter(e => e.type === 'context-close-request').length, 1);
    });
  }
});

test('stopping during launch prevents navigation and still awaits cleanup', async () => {
  const {rows,events} = await runReader({closeDuringLaunch:'resolves'});
  assert.deepEqual(rows, [{status:'closed'}]);
  assert.ok(events.some(e => e.type === 'context-close-request'));
  assert.ok(!events.some(e => e.type === 'synthetic-navigation'));
});

test('an unacknowledged launch at stop cannot report a clean exit', async () => {
  const {rows,events} = await runReader({closeDuringLaunch:'unresolved'}, 1);
  assert.deepEqual(rows, [{status:'cleanup_unknown'}]);
  assert.ok(!events.some(e => e.type === 'synthetic-navigation'));
});
