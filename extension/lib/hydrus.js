// Minimal Hydrus client API helpers (pure; unit-tested with node --test).
import { redact as redactSecrets } from './redact.js'

export const ACCESS_KEY_PARAM = 'Hydrus-Client-API-Access-Key'

export function baseUrl(url) {
  return String(url || '').trim().replace(/\/+$/, '')
}

export function buildSearchTags(text, { audioOnly = true, limit = 100 } = {}) {
  const tags = String(text || '')
    .split(',')
    .map((t) => t.trim().toLowerCase())
    .filter(Boolean)
  if (audioOnly) tags.push('system:filetype = audio')
  if (!tags.some((t) => t.startsWith('system:limit'))) tags.push(`system:limit = ${limit}`)
  return tags
}

export function apiUrl(cfg, path, params = {}, withKey = false) {
  const u = new URL(baseUrl(cfg.hydrusUrl) + path)
  for (const [k, v] of Object.entries(params)) u.searchParams.set(k, typeof v === 'string' ? v : JSON.stringify(v))
  if (withKey) u.searchParams.set(ACCESS_KEY_PARAM, cfg.hydrusKey || '')
  return u.toString()
}

// Media URLs go to mpv / <img>, which cannot send headers: key in the query.
export function fileUrl(cfg, fileId) {
  return apiUrl(cfg, '/get_files/file', { file_id: String(fileId) }, true)
}

export function thumbnailUrl(cfg, fileId) {
  return apiUrl(cfg, '/get_files/thumbnail', { file_id: String(fileId) }, true)
}

export const redact = redactSecrets

function allTags(meta) {
  const out = new Set()
  const services = (meta && meta.tags) || {}
  for (const svc of Object.values(services)) {
    const groups = (svc && (svc.display_tags || svc.storage_tags)) || {}
    for (const t of groups['0'] || []) out.add(String(t))
  }
  return [...out]
}

export function namespaceValue(tags, ns) {
  const prefix = ns + ':'
  const hit = tags.find((t) => t.toLowerCase().startsWith(prefix))
  return hit ? hit.slice(prefix.length) : ''
}

export function describeFile(meta) {
  const tags = allTags(meta)
  const title = namespaceValue(tags, 'title') || `Hydrus file ${meta.file_id}`
  return {
    fileId: meta.file_id,
    title,
    artist: namespaceValue(tags, 'artist') || namespaceValue(tags, 'creator'),
    album: namespaceValue(tags, 'album'),
    mime: meta.mime || '',
    duration: typeof meta.duration === 'number' ? meta.duration / 1000 : null,
  }
}

// A loopback Hydrus URL is a classic: it only works when Hydrus runs on this very PC.
export function loopbackWarning(url) {
  try {
    const h = new URL(baseUrl(url)).hostname
    if (h === '127.0.0.1' || h === 'localhost' || h === '::1' || h === '[::1]')
      return `The Hydrus URL points at this computer (${h}). If Hydrus runs on another machine (e.g. a Raspberry Pi), use its address instead, e.g. http://<pi-ip>:45899.`
  } catch { /* ignore */ }
  return ''
}

export function displayTitle(f) {
  return [f.artist, f.title].filter(Boolean).join(' - ')
}

export class HydrusClient {
  // onLog(level, message): optional hook for request timings (debug) and failures (error)
  constructor(cfg, fetchImpl = globalThis.fetch.bind(globalThis), onLog = () => {}) {
    this.cfg = cfg
    this.fetch = fetchImpl
    this.onLog = onLog
  }

  async get(path, params) {
    const t0 = Date.now()
    let res
    try {
      res = await this.fetch(apiUrl(this.cfg, path, params), {
        headers: { [ACCESS_KEY_PARAM]: this.cfg.hydrusKey || '' },
      })
    } catch (e) {
      this.onLog('error', `Hydrus ${path} network error after ${Date.now() - t0}ms: ${redact(e && e.message)}`)
      throw e
    }
    if (!res.ok) {
      const body = await res.text().catch(() => '')
      this.onLog('error', `Hydrus ${path} HTTP ${res.status} after ${Date.now() - t0}ms: ${redact(body.slice(0, 200))}`)
      throw new Error(`Hydrus ${path} failed (${res.status}) ${redact(body.slice(0, 200))}`)
    }
    this.onLog('debug', `Hydrus ${path} ok ${Date.now() - t0}ms`)
    return res.json()
  }

  async verify() {
    return this.get('/verify_access_key')
  }

  // Can mpv actually fetch a file? Same URL shape as play (key in the query), 1 byte only.
  async checkFileFetch() {
    const ids = await this.search('', { audioOnly: false, limit: 1 })
    if (!ids.length) return { ok: true, note: 'no files to test with' }
    const url = fileUrl(this.cfg, ids[0])
    let res
    try {
      res = await this.fetch(url, { headers: { Range: 'bytes=0-0' } })
    } catch (e) {
      throw new Error(`file fetch network error: ${redact(e && e.message)}`)
    }
    if (!(res.ok || res.status === 206)) throw new Error(`file fetch failed (HTTP ${res.status}) - the key may lack the "import and edit" / "search" permissions`)
    return { ok: true }
  }

  async search(text, opts) {
    const data = await this.get('/get_files/search_files', { tags: buildSearchTags(text, opts), return_file_ids: 'true' })
    return Array.isArray(data.file_ids) ? data.file_ids : []
  }

  async metadata(fileIds) {
    const out = []
    for (let i = 0; i < fileIds.length; i += 100) {
      const chunk = fileIds.slice(i, i + 100)
      const data = await this.get('/get_files/file_metadata', { file_ids: chunk, include_notes: 'false' })
      for (const m of data.metadata || []) out.push(describeFile(m))
    }
    return out
  }
}
