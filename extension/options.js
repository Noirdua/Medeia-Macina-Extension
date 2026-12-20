import { callOnce, getSettings } from './lib/native.js'
import { readRing, clearRing, logError, logInfo, setDebug } from './lib/log.js'
import { buildReport } from './lib/report.js'
import { HydrusClient, baseUrl, loopbackWarning } from './lib/hydrus.js'
import { QUALITIES } from './lib/quality.js'
import { loadCache } from './lib/domains.js'

const FIELDS = ['hydrusUrl', 'hydrusKey', 'hydrusInstance', 'medeiaPath', 'apiPath', 'pythonPath']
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
  data.searchAudioOnly = $('searchAudioOnly').checked
  data.quality = $('quality').value
  data.defaultMode = $('defaultMode').value
  data.rememberVolume = $('rememberVolume').checked
  if (!data.rememberVolume) data.volume = null
  data.debug = $('debug').checked
  setDebug(data.debug)
  data.hydrusUrl = baseUrl(data.hydrusUrl)
  const granted = data.hydrusUrl ? await originPermission(data.hydrusUrl) : true
  await chrome.storage.local.set(data)
  await chrome.storage.local.remove('audioOnly')
  say(granted ? 'Saved.' : 'Saved, but site access to the Hydrus URL was not granted; search will fail.')
}

$('fill').onclick = async () => {
  const r = await callOnce('get_hydrus_instance', { instance: $('hydrusInstance').value.trim() || 'rpi' }, 'options')
  if (!r.ok) return say('Could not read the Medeia config: ' + r.error)
  $('hydrusUrl').value = r.url
  $('hydrusKey').value = r.api_key
  say(`Filled from Medeia instance "${r.instance}" (${r.url}, key ${r.api_key ? 'set' : 'EMPTY'}). Press Save.`)
}

$('test').onclick = async () => {
  const s = await getSettings()
  const lines = []
  lines.push(`Hydrus URL: ${s.hydrusUrl || '(empty)'}   key: ${s.hydrusKey ? `set (${s.hydrusKey.length} chars)` : 'EMPTY'}`)
  const client = new HydrusClient(s, undefined, (l, m) => (l === 'error' ? logError('hydrus', m) : 0))
  const warn = loopbackWarning(s.hydrusUrl)
  try {
    await client.verify()
    lines.push('Hydrus API: OK')
    try {
      const f = await client.checkFileFetch()
      lines.push('Hydrus file fetch (what mpv does): OK' + (f.note ? ` (${f.note})` : ''))
    } catch (e) {
      lines.push('Hydrus file fetch: ' + e.message)
      logError('options', 'Hydrus file fetch test failed: ' + e.message)
    }
  } catch (e) {
    lines.push('Hydrus: ' + e.message)
    logError('options', 'Hydrus test failed: ' + e.message)
    if (warn) lines.push('Warning: ' + warn)
  }
  if (!s.hydrusKey) lines.push('Warning: the Hydrus access key is EMPTY - playing Hydrus files will fail. (YouTube / "Play this page" does not use Hydrus.)')
  const ping = await callOnce('ping', {}, 'options')
  if (ping.ok) {
    lines.push(`Native host: OK (v${ping.version}, python ${ping.python})\nHost log: ${ping.log}`)
    lines.push(ping.medeia_error ? 'Medeia CLI: ' + ping.medeia_error : 'Medeia CLI: ' + ping.medeia_path)
    if (ping.api_path) lines.push('Medeia API: ' + ping.api_path)
    else if (ping.api_error) lines.push('Medeia API: ' + ping.api_error)
    lines.push(ping.mpv_error ? 'mpv: ' + ping.mpv_error : `mpv: ${ping.mpv_running ? 'running' : 'not running (starts on first play)'}`)
  } else {
    lines.push('Native host: ' + ping.error + (ping.hostMissing ? '\nRun scripts\\install-host.ps1 (see README), then restart the browser.' : ''))
  }
  say(lines.join('\n'))
}

;(async () => {
  const s = await getSettings()
  for (const f of FIELDS) $(f).value = s[f] || ''
  $('searchAudioOnly').checked = s.searchAudioOnly !== false
  $('quality').replaceChildren(...QUALITIES.map((q) => new Option(q.label, q.id)))
  $('quality').value = s.quality
  $('defaultMode').value = s.defaultMode
  $('rememberVolume').checked = s.rememberVolume
  showSites()
  $('debug').checked = !!s.debug
  setDebug(s.debug)
})()

async function showSites() {
  const c = await loadCache()
  const when = c.at ? new Date(c.at).toLocaleString() : 'never'
  $('sites-status').textContent = c.domains.length
    ? `${c.domains.length} sites cached (yt-dlp ${c.version || '?'}), updated ${when}`
    : `using the built-in list only (not fetched yet${c.error ? ': ' + c.error : ''})`
}

$('refresh-sites').onclick = async () => {
  $('sites-status').textContent = 'Asking Medeia for the yt-dlp site list…'
  const r = await chrome.runtime.sendMessage({ type: 'refresh-domains' })
  await showSites()
  if (!r || !r.ok) $('sites-status').textContent += `  (refresh failed: ${(r && r.error) || 'no reply'})`
}

async function collectReport() {
  const s = await getSettings()
  const ring = await readRing()
  const host = await callOnce('get_logs', {}, 'options')
  return buildReport({
    manifest: chrome.runtime.getManifest(),
    userAgent: navigator.userAgent,
    settings: { ...s, ytdlpSites: { cached: (await loadCache()).domains.length, updated: (await loadCache()).at || 'never', error: (await loadCache()).error || '' } },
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

$('clear-downloads').onclick = async () => {
  rsay('Clearing download files…')
  const r = await callOnce('clear_downloads', {}, 'options')
  rsay(r.ok ? `Removed ${r.removed} file(s) from ${r.path}` : ('Clear failed: ' + r.error))
}
