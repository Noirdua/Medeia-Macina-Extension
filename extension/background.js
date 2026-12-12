// Service worker: context menus only. No timers, no polling, no persistent host port;
// each user click uses a short-lived native port (callOnce) that closes right after the reply.
import { callOnce } from './lib/native.js'
import { getSettings } from './lib/native.js'
import { logError, logInfo, setDebug } from './lib/log.js'

const MENU = [
  { id: 'play-page', title: 'Play this page in mpv', contexts: ['page'] },
  { id: 'play-link', title: 'Play link in mpv', contexts: ['link', 'video', 'audio'] },
  { id: 'queue-link', title: 'Queue link in mpv', contexts: ['link', 'video', 'audio'] },
  { id: 'send-page', title: 'Send page to Hydrus', contexts: ['page'] },
  { id: 'send-link', title: 'Send link to Hydrus', contexts: ['link', 'video', 'audio'] },
]

// Menus persist across service-worker restarts; (re)create them only on install/update.
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    for (const m of MENU) chrome.contextMenus.create(m)
  })
})

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl || info.pageUrl || (tab && tab.url) || ''
  const title = info.linkUrl ? '' : (tab && tab.title) || ''
  const s = await getSettings()
  setDebug(s.debug)
  await logInfo('background', `menu ${info.menuItemId}`, { url: url.slice(0, 200) })
  let reply
  if (info.menuItemId === 'play-page' || info.menuItemId === 'play-link') {
    reply = await callOnce('play', { items: [{ url, title }], mode: 'replace' })
  } else if (info.menuItemId === 'queue-link') {
    reply = await callOnce('play', { items: [{ url, title }], mode: 'append' })
  } else {
    reply = await callOnce('send_to_hydrus', {
      url,
      instance: s.hydrusInstance || 'rpi',
      notify: { success_text: `Saved to Hydrus ${s.hydrusInstance}`, failure_text: 'Send to Hydrus failed' },
    })
  }
  chrome.action.setBadgeText({ text: reply && reply.ok ? '' : '!' })
  if (!reply || !reply.ok) {
    chrome.action.setBadgeBackgroundColor({ color: '#c0392b' })
    await logError('background', `menu ${info.menuItemId} failed: ${reply && reply.error}`)
  }
  chrome.storage.session?.set({ lastError: reply && !reply.ok ? reply.error : '' })
})
