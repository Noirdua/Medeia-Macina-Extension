// Native-messaging bridge (shared by popup, options and background).
export const HOST_NAME = 'com.medeia.macina'

export async function getSettings() {
  const s = await chrome.storage.local.get({
    hydrusUrl: 'http://127.0.0.1:45869',
    hydrusKey: '',
    hydrusInstance: 'rpi',
    medeiaPath: '',
    pythonPath: '',
    audioOnly: true,
  })
  return s
}

export function isHostMissing(message) {
  return /native messaging host not found|specified native messaging host|not allowed to access|host has exited/i.test(String(message || ''))
}

export async function callHost(op, payload = {}) {
  const s = await getSettings()
  const msg = { id: Date.now(), op, medeia_path: s.medeiaPath || undefined, python_path: s.pythonPath || undefined, ...payload }
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendNativeMessage(HOST_NAME, msg, (reply) => {
        const err = chrome.runtime.lastError
        if (err) {
          resolve({ ok: false, error: err.message, hostMissing: isHostMissing(err.message) })
          return
        }
        resolve(reply || { ok: false, error: 'empty reply from host' })
      })
    } catch (e) {
      resolve({ ok: false, error: String(e), hostMissing: true })
    }
  })
}
