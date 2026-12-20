// Native-messaging bridge.
//  - Bridge: ONE long-lived chrome.runtime.connectNative port (owned by the popup).
//    Closing the popup disconnects the port, which makes the host exit on EOF.
//  - callOnce(): short-lived port for user-initiated actions (context menu, options page).
// Nothing here runs on a timer except per-request timeouts that are cleared on reply.
import { logError, logInfo, logDebug } from './log.js'
import { redact } from './redact.js'
import { normalizeSettings, STORAGE_QUERY } from './settings.js'

export const HOST_NAME = 'com.medeia.macina'
export const CALL_TIMEOUT_MS = 20000

export async function getSettings() {
  return normalizeSettings(await chrome.storage.local.get(STORAGE_QUERY))
}

export function isHostMissing(message) {
  return /native messaging host not found|specified native messaging host|communicating with the native messaging host|native host has exited|not allowed to access|host has exited|forbidden/i.test(String(message || ''))
}

// Exponential backoff schedule for reconnecting after an unexpected disconnect.
export function backoffDelay(attempt, base = 1000, max = 30000) {
  return Math.min(max, base * 2 ** Math.max(0, attempt))
}

export class Bridge {
  constructor({ source = 'popup', onEvent = () => {}, onState = () => {} } = {}) {
    this.source = source
    this.onEvent = onEvent
    this.onState = onState
    this.port = null
    this.pending = new Map()
    this.seq = 0
    this.settings = null
    this.attempt = 0
  }

  async connect() {
    if (this.port) return true
    this.settings = await getSettings()
    try {
      this.port = chrome.runtime.connectNative(HOST_NAME)
    } catch (e) {
      this.port = null
      await logError(this.source, `connectNative threw: ${e}`)
      this.onState({ state: 'down', error: String(e), hostMissing: true })
      return false
    }
    const port = this.port
    port.onMessage.addListener((m) => this._onMessage(m))
    port.onDisconnect.addListener(() => this._onDisconnect(port))
    await logInfo(this.source, 'host port connected')
    this.onState({ state: 'up' })
    if (this.settings.debug) this.call('set_debug', { debug: true }).catch(() => {})
    return true
  }

  _onMessage(m) {
    if (m && m.id !== undefined && m.id !== null && this.pending.has(m.id)) {
      const p = this.pending.get(m.id)
      this.pending.delete(m.id)
      clearTimeout(p.timer)
      if (!m.ok) logError(this.source, `host op ${p.op} failed: ${m.error}`)
      else logDebug(this.source, `host op ${p.op} ok ${Date.now() - p.t0}ms`)
      p.resolve(m)
    } else if (m && m.event) {
      this.attempt = 0
      this.onEvent(m)
    }
  }

  _onDisconnect(port) {
    if (this.port !== port) return
    const err = chrome.runtime.lastError ? chrome.runtime.lastError.message : 'host disconnected'
    this.port = null
    const hostMissing = isHostMissing(err)
    logError(this.source, `host port disconnected: ${redact(err)}`)
    for (const [, p] of this.pending) {
      clearTimeout(p.timer)
      p.resolve({ ok: false, error: err, hostMissing })
    }
    this.pending.clear()
    this.onState({ state: 'down', error: err, hostMissing })
  }

  async call(op, payload = {}) {
    if (!(await this.connect())) return { ok: false, error: 'cannot connect to native host', hostMissing: true }
    const s = this.settings
    const id = ++this.seq
    const msg = { id, op, medeia_path: s.medeiaPath || undefined, api_path: s.apiPath || undefined, python_path: s.pythonPath || undefined, ...payload }
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        logError(this.source, `host op ${op} timed out after ${CALL_TIMEOUT_MS}ms`)
        resolve({ ok: false, error: `host did not answer ${op} within ${CALL_TIMEOUT_MS / 1000}s` })
      }, CALL_TIMEOUT_MS)
      this.pending.set(id, { resolve, timer, op, t0: Date.now() })
      try {
        this.port.postMessage(msg)
      } catch (e) {
        clearTimeout(timer)
        this.pending.delete(id)
        resolve({ ok: false, error: String(e), hostMissing: true })
      }
    })
  }

  close() {
    const port = this.port
    this.port = null
    for (const [, p] of this.pending) clearTimeout(p.timer)
    this.pending.clear()
    if (port) {
      try { port.disconnect() } catch { /* already gone */ }
    }
  }
}

// One request on a short-lived port; the host exits as soon as we disconnect.
export async function callOnce(op, payload = {}, source = 'background') {
  const bridge = new Bridge({ source })
  try {
    return await bridge.call(op, payload)
  } finally {
    bridge.close()
  }
}
