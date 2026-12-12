// Small ring-buffer logger persisted in chrome.storage.local (last RING_MAX entries).
// error/warn/info always logged (low volume: connects, disconnects, failures);
// debug only when the "debug" setting is on, so normal use adds no work.
import { redact } from './redact.js'

export const RING_KEY = 'debugLog'
export const RING_MAX = 500
let debugOn = false
let chain = Promise.resolve()

export function setDebug(on) {
  debugOn = !!on
}

export function pushEntry(entries, entry, max = RING_MAX) {
  const next = entries.concat([entry])
  return next.length > max ? next.slice(next.length - max) : next
}

function write(entry) {
  // serialised read-modify-write; no timers
  chain = chain
    .then(async () => {
      const { [RING_KEY]: cur = [] } = await chrome.storage.local.get(RING_KEY)
      await chrome.storage.local.set({ [RING_KEY]: pushEntry(Array.isArray(cur) ? cur : [], entry) })
    })
    .catch(() => {})
  return chain
}

export function log(level, source, message, data) {
  if (level === 'debug' && !debugOn) return Promise.resolve()
  let extra = ''
  if (data !== undefined) {
    try { extra = ' ' + JSON.stringify(data) } catch { extra = ' [unserialisable]' }
  }
  return write({ t: new Date().toISOString(), level, source, msg: redact(String(message) + extra).slice(0, 2000) })
}

export const logError = (source, message, data) => log('error', source, message, data)
export const logInfo = (source, message, data) => log('info', source, message, data)
export const logDebug = (source, message, data) => log('debug', source, message, data)

export async function readRing() {
  const { [RING_KEY]: cur = [] } = await chrome.storage.local.get(RING_KEY)
  return Array.isArray(cur) ? cur : []
}

export async function clearRing() {
  await chrome.storage.local.remove(RING_KEY)
}
