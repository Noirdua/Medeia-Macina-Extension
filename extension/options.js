import { callHost, getSettings } from './lib/native.js'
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
  data.hydrusUrl = baseUrl(data.hydrusUrl)
  const granted = data.hydrusUrl ? await originPermission(data.hydrusUrl) : true
  await chrome.storage.local.set(data)
  say(granted ? 'Saved.' : 'Saved, but site access to the Hydrus URL was not granted; search will fail.')
}

$('test').onclick = async () => {
  const s = await getSettings()
  const lines = []
  try {
    await new HydrusClient(s).verify()
    lines.push('Hydrus: OK')
  } catch (e) {
    lines.push('Hydrus: ' + e.message)
  }
  const ping = await callHost('ping')
  if (ping.ok) {
    lines.push(`Native host: OK (v${ping.version}, python ${ping.python})`)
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
})()
