import { callOnce, getSettings } from './lib/native.js'
import { readRing, clearRing, logError, logInfo, setDebug } from './lib/log.js'
import { buildReport } from './lib/report.js'
import { HydrusClient, baseUrl } from './lib/hydrus.js'

const FIELDS = ['hydrusUrl', 'hydrusKey', 'hydrusInstance', 'medeiaPath', 'pythonPath']
const $ = (id) => document.getElementById(id)
const say = (t) => { $('status').textContent = t }

async function originPermission(url) {
  try {
    const origin = new URL(baseUrl(url)).origin + '/*'
    return await chrome.permissions.request({ origins: [origin] })
  } catch {
    return false
  }
}

$('save').onclick = async () => {
  const data = {}
  for (const f of FIELDS) data[f] = $(f).value.trim()
  data.audioOnly = $('audioOnly').checked
  data.debug = $('debug').checked
  setDebug(data.debug)
  data.hydrusUrl = baseUrl(data.hydrusUrl)
  const granted = data.hydrusUrl ? await originPermission(data.hydrusUrl) : true
  await chrome.storage.local.set(data)
  say(granted ? 'Saved.' : 'Saved, but site access to the Hydrus URL was not granted; search will fail.')
}

$('test').onclick = async () => {
  const s = await getSettings()
  const lines = []
  try {
    await new HydrusClient(s, undefined, (l, m) => (l === 'error' ? logError('hydrus', m) : 0)).verify()
    lines.push('Hydrus: OK')
  } catch (e) {
    lines.push('Hydrus: ' + e.message)
    logError('options', 'Hydrus test failed: ' + e.message)
  }
  const ping = await callOnce('ping', {}, 'options')
  if (ping.ok) {
    lines.push(`Native host: OK (v${ping.version}, python ${ping.python})\nHost log: ${ping.log}`)
    lines.push(ping.medeia_error ? 'Medeia: ' + ping.medeia_error : 'Medeia: ' + ping.medeia_path)
    lines.push(ping.mpv_error ? 'mpv: ' + ping.mpv_error : `mpv: ${ping.mpv_running ? 'running' : 'not running (starts on first play)'}`)
  } else {
    lines.push('Native host: ' + ping.error + (ping.hostMissing ? '\nRun scripts\\install-host.ps1 (see README), then restart the browser.' : ''))
  }
  say(lines.join('\n'))
}

;(async () => {
  const s = await getSettings()
  for (const f of FIELDS) $(f).value = s[f] || ''
  $('audioOnly').checked = s.audioOnly !== false
  $('debug').checked = !!s.debug
  setDebug(s.debug)
})()

async function collectReport() {
  const s = await getSettings()
  const ring = await readRing()
  const host = await callOnce('get_logs', {}, 'options')
  return buildReport({
    manifest: chrome.runtime.getManifest(),
    userAgent: navigator.userAgent,
    settings: s,
    ring,
    host: host.ok ? host : null,
    hostError: host.ok ? '' : host.error,
  })
}

const rsay = (t) => { $('report-status').textContent = t }

$('copy-report').onclick = async () => {
  rsay('Collecting…')
  const text = await collectReport()
  try {
    await navigator.clipboard.writeText(text)
    rsay(`Copied ${text.length} characters. Paste it into your bug report.`)
  } catch (e) {
    rsay('Clipboard blocked: ' + e.message + ' (use Download log instead)')
  }
}

$('download-report').onclick = async () => {
  rsay('Collecting…')
  const text = await collectReport()
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }))
  const a = document.createElement('a')
  a.href = url
  a.download = `medeia-extension-report-${new Date().toISOString().replace(/[:.]/g, '-')}.txt`
  a.click()
  URL.revokeObjectURL(url)
  rsay('Downloaded.')
}

$('clear-log').onclick = async () => {
  await clearRing()
  logInfo('options', 'log cleared')
  rsay('Extension log cleared.')
}
