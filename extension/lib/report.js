// Builds the text bundle Audrion can send as a bug report (everything redacted).
import { redact, redactSettings } from './redact.js'

export function formatRing(entries) {
  return (entries || []).map((e) => `${e.t} ${String(e.level).toUpperCase()} [${e.source}] ${e.msg}`).join('\n')
}

export function buildReport({ manifest, userAgent, settings, ring, host, hostError, now = new Date() }) {
  const parts = []
  parts.push(`Medeia-Macina extension bug report  ${now.toISOString()}`)
  parts.push(`extension version: ${manifest && manifest.version}`)
  parts.push(`browser: ${userAgent}`)
  parts.push('\n== settings (secrets redacted) ==')
  parts.push(JSON.stringify(redactSettings(settings), null, 2))
  parts.push('\n== extension log (last entries) ==')
  parts.push(formatRing(ring) || '(empty)')
  parts.push('\n== native host ==')
  if (host) {
    parts.push(`host version: ${host.host_version}  platform: ${host.platform}\npython: ${host.executable}\nmedeia CLI: ${host.medeia_path || host.medeia_error || '?'}\nmedeia API: ${host.api_path || host.api_error || '?'}`)
    parts.push(`\n-- host log: ${host.host_log_path} --\n${host.host_log || '(empty)'}`)
    parts.push(`\n-- mpv log (yt-dlp / ffmpeg errors land here): ${host.mpv_log_path || '(none)'} --\n${host.mpv_log || '(empty)'}`)
    parts.push(`\n-- mpv helper log: ${host.helper_log_path || '(none)'} --\n${host.helper_log || '(empty)'}`)
    parts.push(`\n-- mpv Lua log: ${host.lua_log_path || '(none)'} --\n${host.lua_log || '(empty)'}`)
    parts.push(`\n-- newest one-shot log: ${host.oneshot_log_path || '(none)'} --\n${host.oneshot_log || ''}`)
  } else {
    parts.push(`host unavailable: ${hostError || 'unknown'}`)
  }
  return redact(parts.join('\n'))
}
