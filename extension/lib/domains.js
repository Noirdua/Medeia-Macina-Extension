// The yt-dlp site list: fetched ONCE from Medeia through the native host (op ytdlp_domains), cached in
// chrome.storage.local and refreshed rarely - on install/update, from Settings, or opportunistically at
// most once a day. Never per tab or per navigation, and never from a timer.
import { callOnce } from './native.js'
import { createMatcher, sanitizeDomains } from './playable.js'
import { logInfo, logError } from './log.js'

export const KEYS = { domains: 'ytdlpDomains', at: 'ytdlpDomainsAt', tried: 'ytdlpDomainsTried', error: 'ytdlpDomainsError', version: 'ytdlpVersion' }
export const MAX_AGE_MS = 24 * 3600 * 1000
export const RETRY_MS = 6 * 3600 * 1000 // after a failed attempt (e.g. native host not installed)
export const RETRY_EMPTY_MS = 3600 * 1000 // no cache at all yet

// Pure: should the opportunistic refresh run now?
export function shouldRefresh({ at = 0, tried = 0, hasDomains = false }, now = Date.now()) {
  if (now - tried < (hasDomains ? RETRY_MS : RETRY_EMPTY_MS)) return false
  return !hasDomains || now - at >= MAX_AGE_MS
}

export async function loadCache() {
  const s = await chrome.storage.local.get({ [KEYS.domains]: [], [KEYS.at]: 0, [KEYS.tried]: 0, [KEYS.error]: '', [KEYS.version]: '' })
  return { domains: Array.isArray(s[KEYS.domains]) ? s[KEYS.domains] : [], at: s[KEYS.at], tried: s[KEYS.tried], error: s[KEYS.error], version: s[KEYS.version] }
}

export async function loadMatcher() {
  const c = await loadCache()
  return createMatcher(c.domains)
}

// One host spawn (callOnce) -> sanitized list -> storage. Resolves { ok, count, error }.
export async function refreshDomains(source = 'unknown', call = callOnce) {
  const now = Date.now()
  await chrome.storage.local.set({ [KEYS.tried]: now })
  await logInfo('domains', `refresh (${source})`)
  const r = await call('ytdlp_domains', {}, 'domains')
  if (!r || !r.ok) {
    const error = (r && r.error) || 'no reply'
    await chrome.storage.local.set({ [KEYS.error]: error })
    await logError('domains', `refresh failed: ${error}`)
    return { ok: false, count: 0, error }
  }
  const domains = sanitizeDomains(r.domains)
  await chrome.storage.local.set({ [KEYS.domains]: domains, [KEYS.at]: now, [KEYS.error]: '', [KEYS.version]: r.ytdlp_version || '' })
  await logInfo('domains', `cached ${domains.length} yt-dlp domains (yt-dlp ${r.ytdlp_version || '?'})`)
  return { ok: true, count: domains.length, error: '' }
}

let lastCheck = 0
// Cheap guard for event handlers: reads storage at most every 10 min per worker lifetime.
export async function maybeRefresh(source) {
  const now = Date.now()
  if (now - lastCheck < 10 * 60 * 1000) return null
  lastCheck = now
  const c = await loadCache()
  if (!shouldRefresh({ at: c.at, tried: c.tried, hasDomains: c.domains.length > 0 }, now)) return null
  return refreshDomains(source)
}
