import { callHost, getSettings } from './lib/native.js'

const MENU = [
  { id: 'play-page', title: 'Play this page in mpv', contexts: ['page'] },
  { id: 'play-link', title: 'Play link in mpv', contexts: ['link', 'video', 'audio'] },
  { id: 'queue-link', title: 'Queue link in mpv', contexts: ['link', 'video', 'audio'] },
  { id: 'send-page', title: 'Send page to Hydrus', contexts: ['page'] },
  { id: 'send-link', title: 'Send link to Hydrus', contexts: ['link', 'video', 'audio'] },
]

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    for (const m of MENU) chrome.contextMenus.create(m)
  })
})

function notifyBadge(ok) {
  chrome.action.setBadgeText({ text: ok ? '' : '!' })
  if (!ok) chrome.action.setBadgeBackgroundColor({ color: '#c0392b' })
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl || info.pageUrl || (tab && tab.url) || ''
  const title = info.linkUrl ? '' : (tab && tab.title) || ''
  let reply
  if (info.menuItemId === 'play-page' || info.menuItemId === 'play-link') {
    reply = await callHost('play', { items: [{ url, title }], mode: 'replace' })
  } else if (info.menuItemId === 'queue-link') {
    reply = await callHost('play', { items: [{ url, title }], mode: 'append' })
  } else {
    const s = await getSettings()
    reply = await callHost('send_to_hydrus', {
      url,
      instance: s.hydrusInstance || 'rpi',
      notify: { success_text: `Saved to Hydrus ${s.hydrusInstance}`, failure_text: 'Send to Hydrus failed' },
    })
  }
  notifyBadge(reply && reply.ok)
  if (!reply || !reply.ok) console.warn('[medeia] host error', reply)
  chrome.storage.session?.set({ lastError: reply && !reply.ok ? reply.error : '' })
})
