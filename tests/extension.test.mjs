// Lint/build check for the extension: manifest sanity, every JS parses, every
// referenced file exists, and the Hydrus helpers behave.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, existsSync, readdirSync } from 'node:fs'
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import * as hy from '../extension/lib/hydrus.js'
import { redact, redactSettings } from '../extension/lib/redact.js'
import { pushEntry, RING_MAX } from '../extension/lib/log.js'
import { buildReport } from '../extension/lib/report.js'
import { Bridge, backoffDelay, isHostMissing } from '../extension/lib/native.js'

const EXT = join(dirname(fileURLToPath(import.meta.url)), '..', 'extension')
const manifest = JSON.parse(readFileSync(join(EXT, 'manifest.json'), 'utf8'))

function jsFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
    e.isDirectory() ? jsFiles(join(dir, e.name)) : e.name.endsWith('.js') ? [join(dir, e.name)] : [])
}

test('manifest is MV3 with the pieces we rely on', () => {
  assert.equal(manifest.manifest_version, 3)
  assert.equal(manifest.version, '0.4.1')
  assert.ok(!manifest.content_scripts, 'no content scripts')
  for (const p of ['nativeMessaging', 'storage', 'contextMenus']) assert.ok(manifest.permissions.includes(p), p)
  for (const f of [manifest.background.service_worker, manifest.action.default_popup, manifest.options_ui.page, manifest.icons['128']]) {
    assert.ok(existsSync(join(EXT, f)), f)
  }
})

test('manifest key matches the extension id the installer allows', () => {
  const der = Buffer.from(manifest.key, 'base64')
  const id = [...createHash('sha256').update(der).digest('hex').slice(0, 32)].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join('')
  assert.equal(id, readFileSync(join(EXT, 'EXTENSION_ID.txt'), 'utf8').trim())
  const ps1 = readFileSync(join(EXT, '..', 'scripts', 'install-host.ps1'), 'utf8')
  assert.ok(ps1.includes(`"${id}"`))
})

test('every JS file parses and html script/link targets exist', () => {
  for (const f of jsFiles(EXT)) execFileSync(process.execPath, ['--check', f])
  for (const html of readdirSync(EXT).filter((f) => f.endsWith('.html'))) {
    const text = readFileSync(join(EXT, html), 'utf8')
    for (const m of text.matchAll(/(?:src|href)="([^"#:]+)"/g)) assert.ok(existsSync(join(EXT, m[1])), `${html} -> ${m[1]}`)
  }
})

test('no secrets committed in the extension', () => {
  for (const f of jsFiles(EXT)) assert.doesNotMatch(readFileSync(f, 'utf8'), /[0-9a-f]{64}/)
})

const cfg = { hydrusUrl: 'http://rpi.local:45869/', hydrusKey: 'k&y' }

test('search tags', () => {
  assert.deepEqual(hy.buildSearchTags(' Artist:Foo , album:bar ', { audioOnly: true, limit: 50 }),
    ['artist:foo', 'album:bar', 'system:filetype = audio', 'system:limit = 50'])
  assert.deepEqual(hy.buildSearchTags('', { audioOnly: false }), ['system:limit = 100'])
})

test('urls carry the key only where needed', () => {
  assert.equal(hy.fileUrl(cfg, 7), 'http://rpi.local:45869/get_files/file?file_id=7&Hydrus-Client-API-Access-Key=k%26y')
  const api = hy.apiUrl(cfg, '/get_files/search_files', { tags: ['a b'] })
  assert.ok(!api.includes('Access-Key'))
  assert.equal(new URL(api).searchParams.get('tags'), '["a b"]')
  assert.equal(hy.redact(hy.fileUrl(cfg, 7)), 'http://rpi.local:45869/get_files/file?file_id=7&Hydrus-Client-API-Access-Key=REDACTED')
})

test('describeFile reads namespaces from any tag service', () => {
  const f = hy.describeFile({ file_id: 3, mime: 'audio/flac', duration: 61000, tags: {
    a: { display_tags: { 0: ['title:Song', 'genre:x'] } },
    b: { storage_tags: { 0: ['artist:Band', 'album:LP'] } },
  } })
  assert.deepEqual(f, { fileId: 3, title: 'Song', artist: 'Band', album: 'LP', mime: 'audio/flac', duration: 61 })
  assert.equal(hy.displayTitle(f), 'Band - Song')
  assert.equal(hy.describeFile({ file_id: 9 }).title, 'Hydrus file 9')
})

test('HydrusClient sends the key header and batches metadata', async () => {
  const seen = []
  const fake = async (url, init) => {
    seen.push({ url, init })
    const u = new URL(url)
    if (u.pathname === '/get_files/search_files') return { ok: true, json: async () => ({ file_ids: Array.from({ length: 150 }, (_, i) => i) }) }
    const ids = JSON.parse(u.searchParams.get('file_ids'))
    return { ok: true, json: async () => ({ metadata: ids.map((id) => ({ file_id: id })) }) }
  }
  const c = new hy.HydrusClient(cfg, fake)
  const ids = await c.search('x')
  const meta = await c.metadata(ids)
  assert.equal(meta.length, 150)
  assert.equal(seen.length, 3)
  assert.equal(seen[0].init.headers['Hydrus-Client-API-Access-Key'], 'k&y')
  const bad = new hy.HydrusClient(cfg, async () => ({ ok: false, status: 403, text: async () => 'nope' }))
  await assert.rejects(bad.verify(), /403/)
})

test('no timers, polling or per-call native spawns in the background script', () => {
  const bg = readFileSync(join(EXT, 'background.js'), 'utf8')
  for (const bad of ['setInterval', 'setTimeout', 'sendNativeMessage', 'chrome.alarms', 'connectNative']) {
    assert.ok(!bg.includes(bad), `background.js must not use ${bad}`)
  }
  assert.ok(!manifest.permissions.includes('alarms'))
})

test('sendNativeMessage / setInterval are not used anywhere in the extension', () => {
  for (const f of jsFiles(EXT)) {
    const text = readFileSync(f, 'utf8').replace(/\/\/.*$/gm, '')
    assert.ok(!text.includes('sendNativeMessage'), f)
    assert.ok(!text.includes('setInterval'), f)
  }
})

test('context menus are only created on install', () => {
  const bg = readFileSync(join(EXT, 'background.js'), 'utf8')
  const top = bg.split('chrome.runtime.onInstalled.addListener')[0]
  assert.ok(!top.includes('contextMenus.create'))
})

test('redaction strips access keys in every form', () => {
  const key = 'deadbeef'.repeat(8)
  const samples = [
    `http://h:45869/get_files/file?file_id=1&Hydrus-Client-API-Access-Key=${key}&x=1`,
    `Hydrus-Client-API-Access-Key: ${key}`,
    `{"hydrusKey":"${key}","hydrusUrl":"http://h"}`,
    `access_key=${key}`,
  ]
  for (const t of samples) {
    const out = redact(t)
    assert.ok(!out.includes(key), t)
    assert.ok(out.includes('REDACTED'), t)
  }
  assert.ok(redact(samples[0]).includes('&x=1'))
  assert.equal(redact('no secrets here'), 'no secrets here')
})

test('redactSettings hides the key and scrubs other fields', () => {
  const out = redactSettings({ hydrusKey: 'abcd1234', hydrusUrl: 'http://h', note: 'access_key=zzz' })
  assert.ok(!JSON.stringify(out).includes('abcd1234'))
  assert.ok(!JSON.stringify(out).includes('zzz'))
  assert.equal(out.hydrusUrl, 'http://h')
  assert.equal(out.hydrusKey, 'set (8 chars)')
  assert.equal(redactSettings({ hydrusKey: '' }).hydrusKey, 'EMPTY')
  assert.equal(redactSettings({}).hydrusKey, undefined)
})

test('loopbackWarning flags 127.0.0.1 / localhost only', () => {
  assert.match(hy.loopbackWarning('http://127.0.0.1:45869'), /another machine/)
  assert.match(hy.loopbackWarning('http://localhost:1/'), /this computer/)
  assert.equal(hy.loopbackWarning('http://100.115.180.25:45899'), '')
  assert.equal(hy.loopbackWarning('garbage'), '')
})

test('checkFileFetch fetches a file url with the key and reports HTTP failures', async () => {
  const seen = []
  const mk = (fileStatus) => async (url) => {
    seen.push(String(url))
    if (String(url).includes('search_files')) return { ok: true, status: 200, json: async () => ({ file_ids: [7] }), text: async () => '' }
    return { ok: fileStatus === 200 || fileStatus === 206, status: fileStatus, text: async () => 'nope' }
  }
  const cfg = { hydrusUrl: 'http://h:1', hydrusKey: 'SEKRET' }
  assert.deepEqual(await new hy.HydrusClient(cfg, mk(206)).checkFileFetch(), { ok: true })
  assert.ok(seen.some((u) => u.includes('/get_files/file?file_id=7') && u.includes('Hydrus-Client-API-Access-Key=SEKRET')))
  await assert.rejects(new hy.HydrusClient(cfg, mk(403)).checkFileFetch(), /HTTP 403/)
})

test('ring buffer keeps only the last RING_MAX entries', () => {
  let ring = []
  for (let i = 0; i < RING_MAX + 25; i++) ring = pushEntry(ring, { t: 't', level: 'info', source: 's', msg: String(i) })
  assert.equal(ring.length, RING_MAX)
  assert.equal(ring[0].msg, '25')
  assert.equal(ring.at(-1).msg, String(RING_MAX + 24))
})

test('bug report contains the pieces and never the key', () => {
  const key = 'cafebabe'.repeat(8)
  const text = buildReport({
    manifest: { version: '0.3.0' },
    userAgent: 'Edg/130',
    settings: { hydrusKey: key, hydrusUrl: 'http://h:45869' },
    ring: [{ t: '2026-12-11T00:00:00Z', level: 'error', source: 'popup', msg: `GET ?Hydrus-Client-API-Access-Key=${key} failed` }],
    host: { host_version: '0.3.0', platform: 'win32', executable: 'C:/py/python.exe', medeia_path: 'C:/m-cli', api_path: 'C:/m-api', host_log_path: 'C:/m-cli/Log/medeia-extension-host.log', host_log: `line with access_key=${key}`, mpv_log_path: 'C:/m-cli/Log/mpv-extension.log', mpv_log: '[ytdl_hook] ERROR: boom', oneshot_log_path: 'C:/m-cli/Log/medeia-oneshot-1.log', oneshot_log: 'ok', helper_log_path: 'C:/m-api/Log/medeia-mpv-helper.log', helper_log: '[watch] mpv core NOT answering since 23:53:36', lua_log_path: 'C:/m-cli/Log/medeia-mpv-lua.log', lua_log: 'lua ok' },
  })
  assert.ok(!text.includes(key))
  for (const want of ['0.3.0', 'Edg/130', 'http://h:45869', 'medeia-extension-host.log', 'medeia-oneshot-1.log', 'mpv-extension.log', 'medeia-mpv-helper.log', 'mpv core NOT answering', 'medeia-mpv-lua.log', 'ytdl_hook] ERROR: boom', 'popup', 'C:/m-cli', 'C:/m-api']) assert.ok(text.includes(want), want)
  assert.ok(buildReport({ manifest: {}, userAgent: 'x', settings: {}, ring: [], hostError: 'not found' }).includes('host unavailable: not found'))
})

test('backoff is exponential and capped; missing host is detected', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5, 6, 10].map((a) => backoffDelay(a)), [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000])
  assert.ok(isHostMissing('Specified native messaging host not found.'))
  assert.ok(isHostMissing('Error when communicating with the native messaging host.'))
  assert.ok(isHostMissing('Access to the native messaging host was forbidden.'))
  assert.ok(!isHostMissing('some other error'))
})

test('Bridge sends the configured CLI/API paths to the host', async () => {
  let sent = null
  globalThis.chrome = {
    storage: { local: { get: async (d) => ({ ...(d && typeof d === 'object' ? d : {}), medeiaPath: 'C:/Medeia-CLI', apiPath: 'C:/Medeia-API', pythonPath: 'C:/Medeia-API/.venv/python.exe' }), set: async () => {} } },
    runtime: {
      lastError: null,
      connectNative: () => {
        const listeners = { msg: [], disc: [] }
        return {
          onMessage: { addListener: (f) => listeners.msg.push(f) },
          onDisconnect: { addListener: (f) => listeners.disc.push(f) },
          postMessage: (m) => { sent = m; queueMicrotask(() => listeners.msg.forEach((f) => f({ id: m.id, ok: true }))) },
          disconnect: () => {},
        }
      },
    },
  }
  const b = new Bridge({ source: 'test' })
  assert.equal((await b.call('ping')).ok, true)
  assert.equal(sent.medeia_path, 'C:/Medeia-CLI')
  assert.equal(sent.api_path, 'C:/Medeia-API')
  assert.equal(sent.python_path, 'C:/Medeia-API/.venv/python.exe')
  b.close()
  delete globalThis.chrome
})

test('Bridge: many calls share ONE native port; disconnect resolves pending calls', async () => {
  let connects = 0
  let port
  globalThis.chrome = {
    storage: { local: { get: async (d) => (typeof d === 'string' ? {} : { ...d }), set: async () => {} } },
    runtime: {
      lastError: null,
      connectNative: () => {
        connects++
        const listeners = { msg: [], disc: [] }
        port = {
          onMessage: { addListener: (f) => listeners.msg.push(f) },
          onDisconnect: { addListener: (f) => listeners.disc.push(f) },
          postMessage: (m) => { if (m.op !== 'hang') queueMicrotask(() => listeners.msg.forEach((f) => f({ id: m.id, ok: true, op: m.op }))) },
          disconnect: () => {},
          listeners,
        }
        return port
      },
    },
  }
  const states = []
  const b = new Bridge({ source: 'test', onState: (s) => states.push(s.state) })
  for (let i = 0; i < 25; i++) assert.equal((await b.call('status')).ok, true)
  assert.equal(connects, 1)
  const pending = b.call('hang')
  await new Promise((r) => setTimeout(r, 5))
  globalThis.chrome.runtime.lastError = { message: 'Specified native messaging host not found.' }
  port.listeners.disc.forEach((f) => f())
  const r = await pending
  assert.equal(r.ok, false)
  assert.equal(r.hostMissing, true)
  assert.deepEqual(states, ['up', 'down'])
  delete globalThis.chrome
})


test('icons: lit and greyed PNGs at 16/32/48/128, true colour + alpha, wired in the manifest', () => {
  for (const [prefix, key] of [['icon', manifest.icons], ['icon-off', manifest.action.default_icon]]) {
    for (const n of [16, 32, 48, 128]) {
      const rel = key[String(n)]
      assert.equal(rel, 'icons/' + prefix + '-' + n + '.png')
      const buf = readFileSync(join(EXT, rel))
      assert.equal(buf.subarray(1, 4).toString(), 'PNG')
      assert.equal(buf.readUInt32BE(16), n)
      assert.equal(buf.readUInt32BE(20), n)
      assert.equal(buf[24], 8, 'bit depth')
      assert.equal(buf[25], 6, 'RGBA')
    }
  }
  assert.notDeepEqual(readFileSync(join(EXT, 'icons/icon-48.png')), readFileSync(join(EXT, 'icons/icon-off-48.png')))
})

test('manifest 0.4: tabs permission (URL matching), shortcuts, no host spawn permission creep', () => {
  assert.ok(manifest.permissions.includes('tabs'))
  assert.ok(!manifest.permissions.includes('alarms'))
  assert.deepEqual(Object.keys(manifest.commands).sort(), ['play-page', 'queue-page'])
  for (const c of Object.values(manifest.commands)) assert.ok(c.suggested_key.default.startsWith('Alt+'))
  assert.ok(!manifest.host_permissions, 'no always-on host permissions')
})
