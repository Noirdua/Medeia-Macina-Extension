import { callHost, getSettings } from './lib/native.js'
import { HydrusClient, fileUrl, thumbnailUrl, displayTitle } from './lib/hydrus.js'

const $ = (id) => document.getElementById(id)
let settings = null
let results = []
let seeking = false

function showError(text) {
  $('error').hidden = !text
  $('error').textContent = text || ''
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

async function refresh() {
  const st = await callHost('status')
  if (!handle(st)) return
  if (!st.running) {
    $('np-title').textContent = 'mpv not running'
    $('np-time').textContent = ''
    $('playlist').innerHTML = ''
    return
  }
  $('np-title').textContent = st.media_title || (st.idle_active ? 'Idle' : '')
  $('np-time').textContent = `${st.pause ? 'Paused' : 'Playing'} · ${fmt(st.time_pos)} / ${fmt(st.duration)}`
  if (!seeking && st.duration) $('seek').value = String(Math.round((100 * (st.time_pos || 0)) / st.duration))
  if (typeof st.volume === 'number') $('volume').value = String(Math.round(st.volume))
  $('seek').dataset.duration = st.duration || 0
  const pl = $('playlist')
  pl.innerHTML = ''
  ;(st.playlist || []).forEach((e, i) => {
    const li = document.createElement('li')
    li.textContent = e.title || `item ${i + 1}`
    if (e.current) li.className = 'current'
    li.onclick = () => control('jump', { value: i })
    pl.appendChild(li)
  })
}

async function control(action, extra = {}) {
  handle(await callHost('control', { action, ...extra }))
  setTimeout(refresh, 250)
}

function item(f) {
  return { url: fileUrl(settings, f.fileId), title: displayTitle(f) }
}

async function play(files, mode) {
  if (!files.length) return
  handle(await callHost('play', { items: files.map(item), mode }))
  setTimeout(refresh, 800)
}

function renderResults() {
  const ul = $('results')
  ul.innerHTML = ''
  for (const f of results) {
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
    p.onclick = () => play([f], 'replace')
    const q = document.createElement('button')
    q.textContent = '+'
    q.title = 'Queue'
    q.onclick = () => play([f], 'append')
    li.append(img, meta, p, q)
    ul.appendChild(li)
  }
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
    const client = new HydrusClient(settings)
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
$('volume').onchange = () => control('volume', { value: Number($('volume').value) })
$('search-form').onsubmit = search
$('play-all').onclick = (e) => { e.preventDefault(); play(results, 'replace') }
$('queue-all').onclick = (e) => { e.preventDefault(); play(results, 'append') }
$('open-options').onclick = (e) => { e.preventDefault(); chrome.runtime.openOptionsPage() }

;(async () => {
  settings = await getSettings()
  $('audio-only').checked = settings.audioOnly !== false
  const last = await chrome.storage.session?.get({ lastError: '' })
  if (last && last.lastError) showError(`Last menu action failed: ${last.lastError}`)
  await refresh()
  setInterval(refresh, 1500)
})()
