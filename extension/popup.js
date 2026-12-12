import { Bridge, backoffDelay, getSettings } from './lib/native.js'
import { HydrusClient, fileUrl, thumbnailUrl, displayTitle } from './lib/hydrus.js'
import { log, logError, logInfo, setDebug } from './lib/log.js'
import { loadMatcher } from './lib/domains.js'
import { QUALITIES, qualityLabel } from './lib/quality.js'
import { popupAudioOnlyDefault } from './lib/settings.js'
import { buildPlayRequest } from './lib/play.js'
import { tooltipFor } from './lib/playable.js'

// One long-lived native port for as long as the popup is open. The host pushes
// status events (only while watching); closing the popup disconnects the port and
// the host exits. No setInterval anywhere.
const MAX_RESULTS_SHOWN = 200
let bridge = null
let reconnectTimer = null
let reconnectAttempt = 0

const callHost = (op, payload) => bridge.call(op, payload)

const $ = (id) => document.getElementById(id)
let settings = null
let results = []
let seeking = false
let matcher = null
let pageTab = {}

function showError(text) {
  $('error').hidden = !text
  $('error').textContent = text || ''
  if (!text) showRestart(false)
}

// Shown when mpv is stuck (pipe open but not answering): one click kills it and starts a fresh mpv.
function showRestart(on) {
  $('restart-mpv').hidden = !on
}

async function restartMpv() {
  $('restart-mpv').disabled = true
  $('job').textContent = 'Restarting mpv…'
  logInfo('popup', 'restart mpv requested')
  const r = await callHost('restart_mpv', {})
  $('restart-mpv').disabled = false
  if (handle(r)) {
    showRestart(false)
    $('job').textContent = r.killed && r.killed.length ? `Restarted mpv (closed stuck process ${r.killed.join(', ')}).` : 'Restarted mpv.'
  } else {
    showRestart(true)
  }
}

function handle(reply) {
  if (reply && reply.hostMissing) {
    $('host-missing').hidden = false
    $('host-error').textContent = reply.error || ''
    return false
  }
  if (!reply || !reply.ok) {
    showError((reply && reply.error) || 'host error')
    return false
  }
  $('host-missing').hidden = true
  showError('')
  return true
}

const fmt = (s) => {
  if (typeof s !== 'number' || !isFinite(s)) return '--:--'
  s = Math.max(0, Math.floor(s))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

function renderStatus(st) {
  if (!st.running) {
    $('np-title').textContent = st.error ? `mpv status error: ${st.error}` : 'mpv not running'
    $('np-time').textContent = ''
    $('playlist').innerHTML = ''
    return
  }
  $('np-title').textContent = st.media_title || (st.idle_active ? 'Idle' : '')
  $('np-time').textContent = `${st.pause ? 'Paused' : 'Playing'} · ${fmt(st.time_pos)} / ${fmt(st.duration)}`
  if (!seeking && st.duration) $('seek').value = String(Math.round((100 * (st.time_pos || 0)) / st.duration))
  if (typeof st.volume === 'number') $('volume').value = String(Math.round(st.volume))
  $('seek').dataset.duration = st.duration || 0
  const sig = JSON.stringify(st.playlist || [])
  if (sig !== renderStatus.lastPlaylist) {
    renderStatus.lastPlaylist = sig
    const pl = $('playlist')
    pl.replaceChildren(...(st.playlist || []).map((e, i) => {
      const li = document.createElement('li')
      li.textContent = e.title || `item ${i + 1}`
      if (e.current) li.className = 'current'
      li.onclick = () => control('jump', { value: i })
      return li
    }))
  }
}

function onHostEvent(m) {
  if (m.event === 'play-result' || m.event === 'play-warning') logInfo('popup', `host event ${m.event}: ${JSON.stringify(m)}`)
  if (m.event === 'play-result') {
    $('job').textContent = m.ok ? (m.queued ? `Queued in mpv (resolved in ${m.seconds}s).` : `Loaded in mpv (resolved in ${m.seconds}s).`) : ''
    if (!m.ok) showError(`Could not play: ${m.error || 'unknown error'}\nSee Settings → Bug report (includes the mpv log).`)
    return
  }
  if (m.event === 'play-warning') {
    showError(`mpv did not start playing: ${m.error}`)
    if (m.unresponsive || m.stalled) showRestart(true)
    return
  }
  if (m.event === 'status') {
    $('host-missing').hidden = true
    if (m.busy) {
      $('job').dataset.busy = '1'
      $('job').textContent = `mpv is busy (loading / resolving)… ${m.busy_seconds ? m.busy_seconds + 's' : ''}`
      return
    }
    if ($('job').dataset.busy) {  // busy clears itself as soon as mpv answers (or is declared stuck)
      delete $('job').dataset.busy
      $('job').textContent = ''
    }
    if (m.unresponsive) {
      showError(m.error || 'mpv is not responding')
      showRestart(true)
    }
    renderStatus(m)
  }
}

function onHostState(s) {
  if (s.state === 'up') {
    reconnectAttempt = 0
    return
  }
  if (s.hostMissing) {
    $('host-missing').hidden = false
    $('host-error').textContent = s.error || ''
    return // not installed: never retry in a loop
  }
  scheduleReconnect(s.error)
}

function scheduleReconnect(error) {
  if (reconnectTimer || reconnectAttempt >= 5) {
    if (reconnectAttempt >= 5) showError(`Lost the native host: ${error || ''}\nReopen the popup to retry.`)
    return
  }
  const delay = backoffDelay(reconnectAttempt++)
  logInfo('popup', `reconnecting in ${delay}ms (attempt ${reconnectAttempt})`)
  reconnectTimer = setTimeout(async () => {
    reconnectTimer = null
    if (await bridge.connect()) bridge.call('watch', { interval: 1 })
  }, delay)
}

async function control(action, extra = {}) {
  handle(await callHost('control', { action, ...extra }))  // host pushes the new status right away
}

function item(f) {
  return { url: fileUrl(settings, f.fileId), title: displayTitle(f) }
}

async function play(files, mode) {
  if (!files.length) return
  if (!settings.hydrusKey) return showError('The Hydrus access key is empty. Set it in Settings (or "Fill from Medeia config").')
  const req = { items: files.map(item), mode }
  if (settings.rememberVolume && typeof settings.volume === 'number') req.volume = settings.volume
  handle(await callHost('play', req))
}

function renderResults() {
  const ul = $('results')
  const rows = []
  for (const f of results.slice(0, MAX_RESULTS_SHOWN)) {
    const li = document.createElement('li')
    const img = document.createElement('img')
    img.loading = 'lazy'
    img.src = thumbnailUrl(settings, f.fileId)
    const meta = document.createElement('div')
    meta.className = 'meta'
    const t = document.createElement('div')
    t.textContent = f.title
    const sub = document.createElement('div')
    sub.className = 'small'
    sub.textContent = [f.artist, f.album].filter(Boolean).join(' · ')
    meta.append(t, sub)
    const p = document.createElement('button')
    p.textContent = '▶'
    p.title = 'Play'
    p.onclick = () => play([f], settings.defaultMode)
    const q = document.createElement('button')
    q.textContent = '+'
    q.title = 'Queue'
    q.onclick = () => play([f], 'append')
    li.append(img, meta, p, q)
    rows.push(li)
  }
  ul.replaceChildren(...rows)
}

async function search(ev) {
  ev && ev.preventDefault()
  if (!settings.hydrusKey) {
    showError('Set the Hydrus URL and access key in Settings first.')
    return
  }
  showError('')
  $('results').innerHTML = '<li class="small">Searching…</li>'
  try {
    const client = new HydrusClient(settings, undefined, (level, msg) => log(level, 'hydrus', msg))
    const ids = await client.search($('q').value, { audioOnly: $('audio-only').checked, limit: 200 })
    results = await client.metadata(ids)
    renderResults()
    if (!results.length) $('results').innerHTML = '<li class="small">No results</li>'
  } catch (e) {
    $('results').innerHTML = ''
    showError(`${e.message}\n(Check Settings: Hydrus URL/key, and that the site permission was granted.)`)
  }
}

document.querySelectorAll('.controls button').forEach((b) => {
  b.onclick = () => {
    const a = b.dataset.a
    if (a === 'seekback') return control('seek', { value: -10 })
    if (a === 'seekfwd') return control('seek', { value: 10 })
    return control(a)
  }
})
$('seek').onpointerdown = () => { seeking = true }
$('seek').onchange = () => {
  seeking = false
  const d = Number($('seek').dataset.duration || 0)
  if (d) control('seek', { value: (Number($('seek').value) / 100) * d, absolute: true })
}
$('volume').onchange = () => {
  const value = Number($('volume').value)
  if (settings.rememberVolume) chrome.storage.local.set({ volume: value })
  control('volume', { value })
}
$('search-form').onsubmit = search
$('play-all').onclick = (e) => { e.preventDefault(); play(results, settings.defaultMode) }
$('queue-all').onclick = (e) => { e.preventDefault(); play(results, 'append') }
async function currentTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true })
  return tab || {}
}

async function pollJob(pid, started = Date.now()) {
  const r = await callHost('job', { pid })
  if (!handle(r)) return
  if (r.state === 'completed') {
    $('job').textContent = `Saved to Hydrus ${settings.hydrusInstance}.`
    return
  }
  if (r.state === 'failed') {
    $('job').textContent = `Send failed: ${r.error || 'exit ' + r.exit_code} (see ${r.log})`
    return
  }
  const secs = Math.round((Date.now() - started) / 1000)
  $('job').textContent = `Sending… ${secs}s`
  if (secs < 900) setTimeout(() => pollJob(pid, started), secs < 20 ? 1500 : 5000)
}

async function playPage(action) {
  const tab = await currentTab()
  if (!tab.url) return showError('No page URL')
  const base = matcher.classify(tab.url)
  // Not recognised: still try (yt-dlp has a generic extractor); the resolver reports a clear error.
  const classification = base.playable ? base : { ...base, resolve: /^https?:/i.test(tab.url) }
  const req = buildPlayRequest({ url: tab.url, title: tab.title || '', settings, classification, quality: $('quality').value || undefined, action })
  logInfo('popup', `${action} page: ${tab.url} format=${req.items[0].format || '-'} start=${req.items[0].start || '-'}`)
  const r = await callHost('play', req)
  if (handle(r) && r.resolving) $('job').textContent = `Resolving with yt-dlp (${$('quality').selectedOptions[0].textContent})… (mpv opens first, the video follows)`
}
$('play-page').onclick = () => playPage('play')
$('queue-page').onclick = () => playPage('queue')
$('send-page').onclick = async () => {
  const tab = await currentTab()
  if (!tab.url) return showError('No page URL')
  const r = await callHost('send_to_hydrus', {
    url: tab.url,
    instance: settings.hydrusInstance || 'rpi',
    notify: { success_text: `Saved to Hydrus ${settings.hydrusInstance}`, failure_text: 'Send to Hydrus failed' },
  })
  if (handle(r)) pollJob(r.pid)
}
$('restart-mpv').onclick = (e) => { e.preventDefault(); restartMpv() }
$('open-options').onclick = (e) => { e.preventDefault(); chrome.runtime.openOptionsPage() }

window.addEventListener('pagehide', () => { if (bridge) bridge.close() })

;(async () => {
  settings = await getSettings()
  setDebug(settings.debug)
  $('audio-only').checked = popupAudioOnlyDefault(settings)
  $('quality').replaceChildren(new Option('Default (' + qualityLabel(settings.quality) + ')', ''), ...QUALITIES.map((q) => new Option(q.label, q.id)))
  matcher = await loadMatcher()
  pageTab = await currentTab()
  const c = matcher.classify(pageTab.url || '')
  $('page-info').textContent = c.playable ? `Playable page: ${c.label}${c.start ? `, starts at ${c.start}s` : ''}` : 'Not recognised as playable (Play will still try yt-dlp)'
  $('play-page').title = tooltipFor(c)
  if (settings.defaultMode === 'append') $('play-page').textContent = '＋ Play this page (adds to queue)'

  const last = await chrome.storage.session?.get({ lastError: '' })
  if (last && last.lastError) showError(`Last menu action failed: ${last.lastError}`)
  bridge = new Bridge({ source: 'popup', onEvent: onHostEvent, onState: onHostState })
  if (await bridge.connect()) {
    const r = await bridge.call('watch', { interval: 1 })
    handle(r)
  }
})()
