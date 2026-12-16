// Service worker: toolbar-icon state, context menus, keyboard shortcuts. No timers, no polling, no persistent
// host port. Everything per-tab is a local URL match (lib/playable.js); the native host is only spawned for an
// explicit user action (play / send / refresh of the yt-dlp site list, which is cached and rarely refreshed).
import { callOnce, getSettings } from './lib/native.js'
import { logError, logInfo, setDebug } from './lib/log.js'
import { loadMatcher, refreshDomains, maybeRefresh, KEYS, loadCache } from './lib/domains.js'
import { rebuildMenus } from './lib/menus.js'
import { tooltipFor } from './lib/playable.js'
import { migrationPatch, STORAGE_QUERY } from './lib/settings.js'
import { buildPlayRequest } from './lib/play.js'

const ICONS = (prefix) => ({ 16: `icons/${prefix}-16.png`, 32: `icons/${prefix}-32.png`, 48: `icons/${prefix}-48.png`, 128: `icons/${prefix}-128.png` })
const ACTIVE = ICONS('icon')
const GREY = ICONS('icon-off')
const DEFAULT_TITLE = 'Medeia-Macina'

// Matcher is rebuilt only when the cached domain list changes (storage.onChanged), not per event.
let matcherPromise = null
const getMatcher = () => (matcherPromise ||= loadMatcher())
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes[KEYS.domains]) matcherPromise = null
})

async function paint(tabId, url) {
  if (tabId == null || tabId < 0) return
  const c = (await getMatcher()).classify(url)
  try {
    await chrome.action.setIcon({ tabId, path: c.playable ? ACTIVE : GREY })
    await chrome.action.setTitle({ tabId, title: c.playable ? tooltipFor(c) : DEFAULT_TITLE })
    await chrome.action.setBadgeText({ tabId, text: c.playable ? '\u25B6' : '' })
    if (c.playable) await chrome.action.setBadgeBackgroundColor({ tabId, color: '#1e9e55' })
  } catch {
    // tab closed meanwhile
  }
}

async function paintActive() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true })
  if (tab) await paint(tab.id, tab.url)
}

chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  try {
    const tab = await chrome.tabs.get(tabId)
    await paint(tabId, tab.url)
  } catch { /* gone */ }
  maybeRefresh('daily').catch(() => {})
})

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.url) paint(tabId, changeInfo.url)
})

async function setup(reason) {
  const stored = await chrome.storage.local.get(STORAGE_QUERY)
  const patch = migrationPatch(stored)
  if (Object.keys(patch.set).length) await chrome.storage.local.set(patch.set)
  if (patch.remove.length) await chrome.storage.local.remove(patch.remove)
  const r = await refreshDomains(reason)
  await rebuildMenus((await loadCache()).domains)
  await paintActive()
  return r
}

chrome.runtime.onInstalled.addListener((details) => {
  setup('installed:' + details.reason).catch((e) => logError('background', 'setup failed: ' + e))
})

chrome.runtime.onStartup.addListener(() => {
  paintActive().catch(() => {})
  maybeRefresh('startup').catch(() => {})
})

// API Media Player (and other allowed pages) ask the extension to play a URL.
// The host decides whether yt-dlp is needed; Hydrus file URLs load directly.
chrome.runtime.onMessageExternal.addListener((msg, _sender, sendResponse) => {
  const type = msg && msg.type
  if (type !== 'play' && type !== 'queue') return false
  const url = String((msg && msg.url) || '').trim()
  if (!/^https?:/i.test(url)) {
    sendResponse({ ok: false, error: 'url must be http(s)' })
    return false
  }
  playRequested(url, String((msg && msg.title) || ''), type)
    .then((reply) => sendResponse(reply || { ok: false, error: 'no reply' }))
    .catch((e) => sendResponse({ ok: false, error: String(e) }))
  return true
})

async function playRequested(url, title, action) {
  const s = await getSettings()
  setDebug(s.debug)
  const req = { items: [{ url, title }], mode: action === 'queue' ? 'append' : (s.defaultMode === 'append' ? 'append' : 'replace') }
  if (s.rememberVolume && typeof s.volume === 'number') req.volume = s.volume
  await logInfo('background', `external ${action}`, { url: url.slice(0, 200), mode: req.mode })
  return callOnce('play', req)
}

// The Settings page asks for a refresh through a message so the menus are rebuilt with the new list.
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === 'refresh-domains') {
    refreshDomains('settings')
      .then(async (r) => {
        if (r.ok) await rebuildMenus((await loadCache()).domains)
        await paintActive()
        sendResponse(r)
      })
      .catch((e) => sendResponse({ ok: false, count: 0, error: String(e) }))
    return true
  }
  return false
})

async function flagError(tab, text) {
  await logError('background', text)
  chrome.storage.session?.set({ lastError: text })
  if (tab && tab.id != null) {
    chrome.action.setBadgeBackgroundColor({ tabId: tab.id, color: '#c0392b' })
    chrome.action.setBadgeText({ tabId: tab.id, text: '!' })
  }
}

// action: 'play' | 'queue'
async function playUrl(url, title, action, tab) {
  const s = await getSettings()
  setDebug(s.debug)
  const classification = (await getMatcher()).classify(url)
  if (!classification.playable) return flagError(tab, `Not recognised as playable: ${(url || '').slice(0, 120)}`)
  const req = buildPlayRequest({ url, title, settings: s, classification, action })
  await logInfo('background', `${action} ${classification.label}`, { url: url.slice(0, 200), mode: req.mode, format: req.items[0].format })
  const reply = await callOnce('play', req)
  chrome.storage.session?.set({ lastError: reply && !reply.ok ? reply.error : '' })
  if (!reply || !reply.ok) return flagError(tab, `Play failed: ${reply && reply.error}`)
  return reply
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const link = info.linkUrl || info.srcUrl || ''
  const url = link || info.pageUrl || (tab && tab.url) || ''
  const title = link ? '' : (tab && tab.title) || ''
  const s = await getSettings()
  setDebug(s.debug)
  await logInfo('background', `menu ${info.menuItemId}`, { url: url.slice(0, 200) })
  const id = info.menuItemId
  if (id === 'play-page' || id === 'play-link') return playUrl(url, title, 'play', tab)
  if (id === 'queue-page' || id === 'queue-link') return playUrl(url, title, 'queue', tab)
  const reply = await callOnce('send_to_hydrus', {
    url,
    instance: s.hydrusInstance || 'rpi',
    notify: { success_text: `Saved to Hydrus ${s.hydrusInstance}`, failure_text: 'Send to Hydrus failed' },
  })
  if (!reply || !reply.ok) await flagError(tab, `Send to Hydrus failed: ${reply && reply.error}`)
  else chrome.storage.session?.set({ lastError: '' })
})

chrome.commands.onCommand.addListener(async (command, tab) => {
  if (!tab || !tab.url) {
    const [t] = await chrome.tabs.query({ active: true, lastFocusedWindow: true })
    tab = t
  }
  if (!tab) return
  await logInfo('background', `shortcut ${command}`)
  if (command === 'play-page') await playUrl(tab.url, tab.title || '', 'play', tab)
  else if (command === 'queue-page') await playUrl(tab.url, tab.title || '', 'queue', tab)
})
