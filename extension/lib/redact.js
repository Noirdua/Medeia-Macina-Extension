// Secret stripping shared by logging, bug reports and error messages.
const PATTERNS = [
  /(Hydrus-Client-API-Access-Key\s*[=:]\s*)[^&\s"',}]+/gi,
  /("?(?:hydrusKey|hydrus_key|access_key|accessKey|api_key|apikey)"?\s*[:=]\s*"?)[^&\s"',}]+/gi,
]

export function redact(text) {
  let out = String(text ?? '')
  for (const p of PATTERNS) out = out.replace(p, '$1REDACTED')
  return out
}

export function redactSettings(settings) {
  const out = { ...(settings || {}) }
  // Never the key itself, but say whether one is set: an EMPTY key is a common cause of "won't play".
  if ('hydrusKey' in out) out.hydrusKey = out.hydrusKey ? `set (${String(out.hydrusKey).length} chars)` : 'EMPTY'
  for (const k of Object.keys(out)) if (typeof out[k] === 'string' && k !== 'hydrusKey') out[k] = redact(out[k])
  return out
}
