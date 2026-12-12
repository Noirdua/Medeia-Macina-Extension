// Context menus. Playable-only entries use documentUrlPatterns / targetUrlPatterns built from the same
// domain list as the matcher, so they only show up for pages and links yt-dlp or mpv can handle
// (the click handler re-checks with the exact matcher, which also knows the per-site path rules).
import { BUILTIN_DOMAINS, MEDIA_EXTENSIONS, sanitizeDomains, isBlockedDomain } from './playable.js'
import { logInfo, logError } from './log.js'

const MAX_PATTERNS = 6000

export function urlPatterns(domains = []) {
  const set = new Set(BUILTIN_DOMAINS)
  for (const d of sanitizeDomains(domains)) set.add(d)
  const out = []
  for (const d of [...set].sort()) {
    if (!isBlockedDomain(d)) out.push(`*://*.${d}/*`)
  }
  out.push('*://drive.google.com/file/d/*')
  for (const e of MEDIA_EXTENSIONS) out.push(`*://*/*.${e}`, `*://*/*.${e}?*`)
  return out.slice(0, MAX_PATTERNS)
}

export const MENU = (patterns) => [
  { id: 'play-page', title: 'Play page in mpv', contexts: ['page'], documentUrlPatterns: patterns },
  { id: 'queue-page', title: 'Queue page in mpv', contexts: ['page'], documentUrlPatterns: patterns },
  { id: 'play-link', title: 'Play in mpv', contexts: ['link', 'video', 'audio'], targetUrlPatterns: patterns },
  { id: 'queue-link', title: 'Queue in mpv', contexts: ['link', 'video', 'audio'], targetUrlPatterns: patterns },
  { id: 'send-page', title: 'Send page to Hydrus', contexts: ['page'] },
  { id: 'send-link', title: 'Send link to Hydrus', contexts: ['link', 'video', 'audio'] },
]

function createAll(items) {
  return new Promise((resolve) => {
    chrome.contextMenus.removeAll(() => {
      let failed = ''
      for (const m of items) {
        chrome.contextMenus.create(m, () => {
          if (chrome.runtime.lastError && !failed) failed = chrome.runtime.lastError.message
        })
      }
      // create() callbacks run in order; this one runs after the last
      chrome.contextMenus.create({ id: 'medeia-sentinel', title: 'x', visible: false, contexts: ['page'] }, () => {
        chrome.contextMenus.remove('medeia-sentinel', () => { void chrome.runtime.lastError; resolve(failed) })
      })
    })
  })
}

// Recreate the menus (install/update and after the domain list changes - never per navigation).
export async function rebuildMenus(domains = []) {
  const full = urlPatterns(domains)
  let err = await createAll(MENU(full))
  if (err) {
    await logError('menus', `menus with ${full.length} patterns failed (${err}); falling back to built-in sites`)
    err = await createAll(MENU(urlPatterns([])))
  }
  await logInfo('menus', `built (${full.length} patterns${err ? ', FAILED: ' + err : ''})`)
  return !err
}
