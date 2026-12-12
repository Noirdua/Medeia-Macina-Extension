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

const EXT = join(dirname(fileURLToPath(import.meta.url)), '..', 'extension')
const manifest = JSON.parse(readFileSync(join(EXT, 'manifest.json'), 'utf8'))

function jsFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
    e.isDirectory() ? jsFiles(join(dir, e.name)) : e.name.endsWith('.js') ? [join(dir, e.name)] : [])
}

test('manifest is MV3 with the pieces we rely on', () => {
  assert.equal(manifest.manifest_version, 3)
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
