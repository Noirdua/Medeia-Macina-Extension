// Default / per-play quality -> the yt-dlp format string Medeia's resolver (ytdlp plugin,
// resolve_playback_url) is called with. Heights above 1080 skip the avc1 preference because
// YouTube only serves H.264 up to 1080p (VP9/AV1 above that; mpv decodes them fine).
export const QUALITIES = [
  { id: 'best', label: 'Best' },
  { id: '2160p', label: '2160p (4K)' },
  { id: '1440p', label: '1440p' },
  { id: '1080p', label: '1080p' },
  { id: '720p', label: '720p' },
  { id: '480p', label: '480p' },
  { id: '360p', label: '360p' },
  { id: 'audio', label: 'Audio only' },
]
export const DEFAULT_QUALITY = '1080p'

export function normalizeQuality(q) {
  return QUALITIES.some((x) => x.id === q) ? q : DEFAULT_QUALITY
}

export function qualityLabel(q) {
  return (QUALITIES.find((x) => x.id === q) || QUALITIES.find((x) => x.id === DEFAULT_QUALITY)).label
}

export function heightOf(q) {
  const m = /^(\d+)p$/.exec(String(q || ''))
  return m ? Number(m[1]) : null
}

export function formatFor(q) {
  const quality = normalizeQuality(q)
  if (quality === 'best') return 'bv*+ba/b'
  if (quality === 'audio') return 'bestaudio/best'
  const h = heightOf(quality)
  const cap = `[height<=${h}]`
  if (h <= 1080) return `bv*${cap}[vcodec^=avc1]+ba/bv*${cap}+ba/b${cap}/b`
  return `bv*${cap}+ba/b${cap}/b`
}
