// Settings schema, defaults and migration. Pure (no chrome.*), so it is unit tested.
import { normalizeQuality, DEFAULT_QUALITY } from './quality.js'

export const SETTINGS_VERSION = 2

export const DEFAULTS = {
  hydrusUrl: 'http://127.0.0.1:45869',
  hydrusKey: '',
  hydrusInstance: 'rpi',
  medeiaPath: '',
  apiPath: '',
  pythonPath: '',
  quality: DEFAULT_QUALITY, // default quality for pages played through yt-dlp
  defaultMode: 'replace', // what the Play actions do: replace the playlist, or add to the queue
  rememberVolume: false,
  volume: null, // last volume set in the popup (only used when rememberVolume)
  searchAudioOnly: true, // Hydrus search filter; was "audioOnly" before 0.4.0
  debug: false,
}

// What chrome.storage.local.get is asked for: the defaults plus the legacy key (null = not stored).
export const STORAGE_QUERY = { ...DEFAULTS, audioOnly: null, quality: null, settingsVersion: null }

// Turns whatever is stored (any older version) into the current settings object.
// 0.4.0: "audioOnly" (a Hydrus *search* filter, never a playback option) becomes searchAudioOnly, so
// existing users keep their search behaviour and playback quality starts at the default instead of
// silently turning every YouTube page into audio-only. Choosing the "Audio only" quality also turns
// the search filter on by default (see popupAudioOnlyDefault).
export function normalizeSettings(stored = {}) {
  const s = { ...DEFAULTS, ...Object.fromEntries(Object.entries(stored || {}).filter(([, v]) => v !== null && v !== undefined)) }
  if (stored && stored.searchAudioOnly == null && typeof stored.audioOnly === 'boolean') s.searchAudioOnly = stored.audioOnly
  delete s.audioOnly
  delete s.settingsVersion
  s.quality = normalizeQuality(s.quality)
  s.defaultMode = s.defaultMode === 'append' ? 'append' : 'replace'
  s.rememberVolume = !!s.rememberVolume
  s.volume = typeof s.volume === 'number' && isFinite(s.volume) ? Math.max(0, Math.min(130, s.volume)) : null
  s.searchAudioOnly = s.searchAudioOnly !== false
  return s
}

// The storage writes that finish a migration (idempotent): keys to set, keys to remove.
export function migrationPatch(stored = {}) {
  const set = {}
  const remove = []
  if (stored.settingsVersion !== SETTINGS_VERSION) set.settingsVersion = SETTINGS_VERSION
  if (stored.audioOnly !== undefined && stored.audioOnly !== null) {
    if (stored.searchAudioOnly == null) set.searchAudioOnly = !!stored.audioOnly
    remove.push('audioOnly')
  }
  if (stored.quality == null) set.quality = DEFAULT_QUALITY
  if (stored.defaultMode == null) set.defaultMode = 'replace'
  return { set, remove }
}

export function popupAudioOnlyDefault(s) {
  return s.quality === 'audio' || s.searchAudioOnly !== false
}
