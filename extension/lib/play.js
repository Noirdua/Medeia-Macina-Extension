// Builds the host "play" request from a URL, its classification and the settings. Pure.
import { formatFor, normalizeQuality } from './quality.js'

// action: 'play' (uses the default mode) | 'queue' (always appends)
export function buildPlayRequest({ url, title = '', settings, classification, quality, action = 'play' }) {
  const c = classification || { resolve: false, start: null }
  const item = { url, title }
  if (c.resolve === true || c.resolve === false) item.resolve = !!c.resolve
  if (c.start) item.start = c.start
  if (item.resolve) item.format = formatFor(normalizeQuality(quality || settings.quality))
  const req = { items: [item], mode: action === 'queue' ? 'append' : settings.defaultMode === 'append' ? 'append' : 'replace' }
  if (settings.rememberVolume && typeof settings.volume === 'number') req.volume = settings.volume
  return req
}
