// "Can yt-dlp / mpv play this URL?" - pure, synchronous and cheap (a Set lookup per label of the host),
// so it is safe to run on every tab event. No native host involved: the yt-dlp site list is fetched once
// from Medeia and cached (see domains.js); BUILTIN_DOMAINS is the fallback until then.

export const BUILTIN_DOMAINS = [
  'youtube.com', 'youtu.be', 'youtube-nocookie.com', 'vimeo.com', 'soundcloud.com', 'twitch.tv', 'bandcamp.com',
  'x.com', 'twitter.com', 'reddit.com', 'redd.it', 'tiktok.com', 'dailymotion.com', 'dai.ly', 'rumble.com', 'odysee.com',
  'instagram.com', 'facebook.com', 'fb.watch', 'mixcloud.com', 'archive.org', 'bilibili.com', 'nicovideo.jp',
  'peertube.tv', 'streamable.com', 'vk.com', 'ok.ru', 'imgur.com', 'tumblr.com', 'ted.com', 'kick.com', 'bsky.app',
]

export const MEDIA_EXTENSIONS = [
  'mp4', 'm4v', 'webm', 'mkv', 'mov', 'avi', 'flv', 'wmv', 'mpg', 'mpeg', 'ts', 'm2ts', '3gp', 'ogv', 'm3u8', 'mpd',
  'mp3', 'm4a', 'aac', 'flac', 'ogg', 'oga', 'opus', 'wav', 'wma', 'aiff', 'ape', 'mka',
]
const EXT_SET = new Set(MEDIA_EXTENSIONS)

// yt-dlp's extractor-derived list contains entries that are not sites: file-extension "TLDs"
// (1.html) and public suffixes (co.uk, com.au) that would match half the web.
const JUNK_TLDS = new Set(['html', 'htm', 'aspx', 'asp', 'php', 'jsp', 'vimp', 'json', 'xml', 'txt'])
const SUFFIX_FIRST_LABELS = new Set(['co', 'com', 'org', 'net', 'gov', 'edu', 'ac', 'or', 'ne', 'go', 'gob', 'mil', 'nom', 'sch', 'gv'])
// Big non-media sites that yt-dlp has a niche extractor for: a visit there is not "playable".
const BLOCKED = new Set([
  'google.com', 'amazon.com', 'microsoft.com', 'yahoo.com', 'live.com', 'adobe.com', 'ebay.com', 'linkedin.com',
  'dropbox.com', 'yandex.ru', 'apple.com', 'bing.com', 'github.com', 'wikipedia.org', 'paypal.com', 'mail.ru',
])
const DOMAIN_RE = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/

export function sanitizeDomains(list) {
  const out = new Set()
  for (const raw of Array.isArray(list) ? list : []) {
    const d = String(raw || '').trim().toLowerCase()
    if (!d || d.length > 100 || !DOMAIN_RE.test(d)) continue
    const parts = d.split('.')
    if (JUNK_TLDS.has(parts[parts.length - 1])) continue
    if (parts.length === 2 && SUFFIX_FIRST_LABELS.has(parts[0])) continue
    out.add(d)
  }
  return [...out].sort()
}

export function isBlockedDomain(d) {
  return BLOCKED.has(d)
}

const LABELS = {
  'youtube.com': 'YouTube', 'youtu.be': 'YouTube', 'youtube-nocookie.com': 'YouTube', 'vimeo.com': 'Vimeo',
  'soundcloud.com': 'SoundCloud', 'twitch.tv': 'Twitch', 'bandcamp.com': 'Bandcamp', 'x.com': 'X / Twitter',
  'twitter.com': 'X / Twitter', 'reddit.com': 'Reddit', 'redd.it': 'Reddit', 'tiktok.com': 'TikTok',
  'dailymotion.com': 'Dailymotion', 'dai.ly': 'Dailymotion', 'rumble.com': 'Rumble', 'odysee.com': 'Odysee',
  'instagram.com': 'Instagram', 'facebook.com': 'Facebook', 'fb.watch': 'Facebook', 'mixcloud.com': 'Mixcloud',
  'archive.org': 'Internet Archive', 'bilibili.com': 'Bilibili', 'nicovideo.jp': 'Niconico', 'streamable.com': 'Streamable',
  'kick.com': 'Kick', 'bsky.app': 'Bluesky', 'ted.com': 'TED',
}

const NO = { playable: false, kind: null, label: '', resolve: false, start: null }

function hostSuffixes(host) {
  const parts = host.split('.')
  const out = []
  for (let i = 0; i < parts.length - 1; i++) out.push(parts.slice(i).join('.'))
  return out
}

// "1h2m3s", "90s", "90", "1:02:03" -> seconds (or null)
export function parseTimestamp(text) {
  const t = String(text || '').trim().toLowerCase()
  if (!t) return null
  if (/^\d+(\.\d+)?$/.test(t)) return Number(t) > 0 ? Number(t) : null
  const hms = /^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s?)?$/.exec(t)
  if (hms && (hms[1] || hms[2] || hms[3])) {
    const v = Number(hms[1] || 0) * 3600 + Number(hms[2] || 0) * 60 + Number(hms[3] || 0)
    return v > 0 ? v : null
  }
  const colon = /^(?:(\d+):)?(\d+):(\d+)$/.exec(t)
  if (colon) {
    const v = Number(colon[1] || 0) * 3600 + Number(colon[2]) * 60 + Number(colon[3])
    return v > 0 ? v : null
  }
  return null
}

// Start offset carried by the URL: YouTube ?t= / &start= / &time_continue=, Twitch ?t=, #t= on anything.
export function startTimeOf(url) {
  let u
  try { u = new URL(url) } catch { return null }
  const host = u.hostname.toLowerCase()
  const isYt = host === 'youtu.be' || host.endsWith('youtube.com') || host.endsWith('youtube-nocookie.com')
  if (isYt) {
    for (const k of ['t', 'start', 'time_continue']) {
      const v = parseTimestamp(u.searchParams.get(k))
      if (v) return v
    }
  }
  if (host.endsWith('twitch.tv')) {
    const v = parseTimestamp(u.searchParams.get('t'))
    if (v) return v
  }
  const m = /(?:^#|&)t=([^&]+)/.exec(u.hash)
  return m ? parseTimestamp(decodeURIComponent(m[1])) : null
}

const SEG = (path) => path.split('/').filter(Boolean)

const TWITCH_RESERVED = new Set(['directory', 'downloads', 'jobs', 'p', 'settings', 'subscriptions', 'wallet', 'turbo', 'store', 'friends', 'inventory', 'drops', 'prime', 'search', 'videos', 'popout', 'moderator', 'u'])
const SOUNDCLOUD_RESERVED = new Set(['discover', 'you', 'search', 'stream', 'upload', 'charts', 'pro', 'people', 'terms-of-use', 'pages', 'feed', 'settings', 'popular', 'mobile', 'jobs', 'imprint', 'creators', 'messages', 'notifications'])

// Per-site rules (root = matched registrable domain). Return a label, or '' for "not a playable page".
function siteRule(root, host, u) {
  const path = u.pathname
  const seg = SEG(path)
  switch (root) {
    case 'youtu.be':
      return seg.length >= 1 ? 'YouTube' : ''
    case 'youtube.com':
    case 'youtube-nocookie.com': {
      const music = host.startsWith('music.')
      const label = music ? 'YouTube Music' : 'YouTube'
      const first = seg[0] || ''
      if (first === 'watch' && u.searchParams.get('v')) return label
      if (first === 'playlist' && u.searchParams.get('list')) return label
      if (['shorts', 'live', 'embed', 'v', 'clip'].includes(first) && seg.length >= 2) return label
      return ''
    }
    case 'x.com':
    case 'twitter.com':
      return /^\/(?:[^/]+\/status(?:es)?\/\d+|i\/(?:status|broadcasts|spaces)\/[^/]+)/.test(path) ? 'X / Twitter' : ''
    case 'reddit.com':
      return /^\/(?:r|user|u)\/[^/]+\/(?:comments|s)\//.test(path) || host === 'v.redd.it' ? 'Reddit' : ''
    case 'redd.it':
      return seg.length >= 1 ? 'Reddit' : ''
    case 'tiktok.com':
      if (host === 'www.tiktok.com' || host === 'tiktok.com' || host === 'm.tiktok.com') return /\/(?:video|photo)\/\d+|^\/t\//.test(path) ? 'TikTok' : ''
      return seg.length >= 1 ? 'TikTok' : ''
    case 'twitch.tv':
      if (host === 'clips.twitch.tv') return seg.length >= 1 ? 'Twitch' : ''
      return seg.length >= 1 && !(TWITCH_RESERVED.has(seg[0]) && seg[0] !== 'videos') ? 'Twitch' : ''
    case 'vimeo.com':
      return /\/\d{5,}(?:\/|$)/.test(path) || /^\/(?:channels|groups|album|showcase|ondemand)\/[^/]+\/?/.test(path) && seg.length >= 2 ? 'Vimeo' : ''
    case 'soundcloud.com':
      return host === 'on.soundcloud.com' ? (seg.length >= 1 ? 'SoundCloud' : '') : seg.length >= 2 && !SOUNDCLOUD_RESERVED.has(seg[0]) ? 'SoundCloud' : ''
    case 'bandcamp.com':
      return /^\/(?:track|album)\//.test(path) ? 'Bandcamp' : ''
    case 'facebook.com':
      return /^\/(?:watch|reel|share\/[vr])|\/videos\//.test(path) ? 'Facebook' : ''
    case 'instagram.com':
      return /^\/(?:p|reel|reels|tv|stories)\//.test(path) || /^\/[^/]+\/(?:p|reel)\//.test(path) ? 'Instagram' : ''
    case 'dailymotion.com':
      return /^\/video\//.test(path) ? 'Dailymotion' : ''
    default:
      return null // no special rule
  }
}

export function createMatcher(extraDomains = []) {
  const set = new Set(BUILTIN_DOMAINS)
  for (const d of sanitizeDomains(extraDomains)) set.add(d)

  function classify(url) {
    let u
    try { u = new URL(String(url || '')) } catch { return { ...NO } }
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return { ...NO }
    const host = u.hostname.toLowerCase().replace(/\.$/, '')
    if (!host) return { ...NO }
    const start = startTimeOf(u.href)
    // direct media file: mpv opens it itself, no yt-dlp
    const last = SEG(u.pathname).pop() || ''
    const ext = /\.([a-z0-9]{2,5})$/i.exec(last)
    if (ext && EXT_SET.has(ext[1].toLowerCase())) return { playable: true, kind: 'file', label: 'media file', resolve: false, start }
    if (!host.includes('.')) return { ...NO } // sites need a real domain (files on LAN hosts are fine, above)
    if (host === 'drive.google.com') {
      return /^\/file\/d\//.test(u.pathname) ? { playable: true, kind: 'site', label: 'Google Drive', resolve: true, start } : { ...NO }
    }
    let root = ''
    for (const cand of hostSuffixes(host)) {
      if (set.has(cand)) { root = cand; break }
    }
    if (!root || BLOCKED.has(root)) return { ...NO }
    const special = siteRule(root, host, u)
    let label
    if (special === null) {
      if (u.pathname === '/' || u.pathname === '') return { ...NO } // a site's front page is not a media page
      label = LABELS[root] || root
    } else {
      label = special
    }
    if (!label) return { ...NO }
    return { playable: true, kind: 'site', label, resolve: true, start }
  }

  return { classify, size: set.size, has: (d) => set.has(d) }
}

export function tooltipFor(c) {
  return c && c.playable ? `Play in mpv (${c.label})` : 'Medeia-Macina (this page is not recognised as playable)'
}
