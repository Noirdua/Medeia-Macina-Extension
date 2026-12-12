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
  if (out.hydrusKey) out.hydrusKey = `REDACTED(${String(out.hydrusKey).length} chars)`
  for (const k of Object.keys(out)) if (typeof out[k] === 'string' && k !== 'hydrusKey') out[k] = redact(out[k])
  return out
}
