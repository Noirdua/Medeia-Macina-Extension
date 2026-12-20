// Matcher, quality mapping, settings migration, menu patterns, play requests, domain refresh.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createMatcher, sanitizeDomains, parseTimestamp, startTimeOf, tooltipFor, BUILTIN_DOMAINS } from '../extension/lib/playable.js'
import { QUALITIES, formatFor, normalizeQuality, DEFAULT_QUALITY, heightOf } from '../extension/lib/quality.js'
import { normalizeSettings, migrationPatch, popupAudioOnlyDefault, SETTINGS_VERSION } from '../extension/lib/settings.js'
import { urlPatterns, MENU } from '../extension/lib/menus.js'
import { buildPlayRequest } from '../extension/lib/play.js'

const EXT = join(dirname(fileURLToPath(import.meta.url)), '..', 'extension')
const m = createMatcher([])
const ok = (u) => m.classify(u).playable
const label = (u) => m.classify(u).label

test('YouTube: watch/shorts/live/playlist/embed light up, front page and search do not', () => {
  for (const u of [
    'https://www.youtube.com/watch?v=S0Nt7kq3-W0', 'https://m.youtube.com/watch?v=abc&t=621s', 'https://music.youtube.com/watch?v=abc',
    'https://www.youtube.com/shorts/abcDEF', 'https://www.youtube.com/live/abcDEF', 'https://www.youtube.com/playlist?list=PL123',
    'https://youtu.be/abc?t=5', 'https://www.youtube.com/embed/abc', 'https://www.youtube-nocookie.com/embed/abc',
  ]) assert.ok(ok(u), u)
  for (const u of [
    'https://www.youtube.com/', 'https://www.youtube.com', 'https://www.youtube.com/results?search_query=x', 'https://www.youtube.com/feed/subscriptions',
    'https://www.youtube.com/@somebody', 'https://www.youtube.com/watch', 'https://www.youtube.com/playlist', 'https://youtu.be/', 'https://music.youtube.com/',
  ]) assert.ok(!ok(u), u)
  assert.equal(label('https://music.youtube.com/watch?v=a'), 'YouTube Music')
  assert.equal(label('https://youtu.be/abc'), 'YouTube')
  assert.equal(tooltipFor(m.classify('https://youtu.be/abc')), 'Play in mpv (YouTube)')
})

test('built-in fallback covers the common sites, with per-site path rules', () => {
  assert.ok(BUILTIN_DOMAINS.length >= 25)
  for (const u of [
    'https://vimeo.com/76979871', 'https://soundcloud.com/artist/track', 'https://www.twitch.tv/somechannel', 'https://www.twitch.tv/videos/123',
    'https://artist.bandcamp.com/track/song', 'https://x.com/user/status/1234567', 'https://twitter.com/user/status/1234567',
    'https://www.reddit.com/r/videos/comments/abc/title/', 'https://www.tiktok.com/@u/video/123456', 'https://vm.tiktok.com/ZMabc/',
    'https://www.dailymotion.com/video/x8abc', 'https://www.instagram.com/reel/Cabc/', 'https://www.facebook.com/watch/?v=1', 'https://drive.google.com/file/d/abc/view',
  ]) assert.ok(ok(u), u)
  for (const u of [
    'https://vimeo.com/', 'https://soundcloud.com/', 'https://soundcloud.com/discover', 'https://www.twitch.tv/', 'https://www.twitch.tv/directory',
    'https://artist.bandcamp.com/', 'https://x.com/home', 'https://x.com/user', 'https://www.reddit.com/', 'https://www.reddit.com/r/videos/',
    'https://www.tiktok.com/', 'https://www.instagram.com/', 'https://www.facebook.com/', 'https://drive.google.com/drive/my-drive',
  ]) assert.ok(!ok(u), u)
  assert.equal(label('https://x.com/user/status/1'), 'X / Twitter')
})

test('direct media files by extension (query strings allowed), not for pages', () => {
  for (const u of ['https://example.org/a/b.mp4', 'http://h/x.MP3', 'https://h/v.m3u8?token=1', 'https://h/a.flac#t=30', 'https://h/s.webm']) {
    const c = m.classify(u)
    assert.ok(c.playable && c.kind === 'file' && c.resolve === false, u)
  }
  for (const u of ['https://example.org/article.html', 'https://example.org/', 'https://example.org/file.pdf', 'https://example.org/x.mp4x']) assert.ok(!ok(u), u)
})

test('non-web and malformed URLs are never playable', () => {
  for (const u of ['', 'chrome://extensions', 'edge://settings', 'about:blank', 'file:///C:/a.mp4', 'ftp://youtube.com/watch?v=1', 'not a url', 'http://localhost/a', 'http://nas/watch', 'javascript:1']) assert.ok(!ok(u), u)
})

test('cached yt-dlp domains extend the matcher; junk and mega-sites are filtered', () => {
  const cached = ['example-video.net', '1.html', 'co.uk', 'com.au', 'google.com', 'amazon.com', 'x', 'bad domain.com', 'ok.tv', 'Upper.Example.org', 'a'.repeat(120) + '.com']
  assert.deepEqual(sanitizeDomains(cached), ['example-video.net', 'google.com', 'amazon.com', 'ok.tv', 'upper.example.org'].sort())
  const mm = createMatcher(cached)
  assert.ok(mm.classify('https://www.example-video.net/v/123').playable)
  assert.ok(mm.classify('https://sub.ok.tv/show/1').playable)
  assert.ok(!mm.classify('https://example-video.net/').playable, 'front page of a generic site is not a media page')
  assert.ok(!mm.classify('https://www.google.com/search?q=x').playable)
  assert.ok(!mm.classify('https://www.amazon.com/dp/B000').playable)
  assert.ok(!mm.classify('https://www.bbc.co.uk/news').playable, 'public suffix must not match all of co.uk')
  assert.ok(!createMatcher([]).classify('https://example-video.net/v/123').playable)
  assert.ok(mm.size > createMatcher([]).size)
})

test('matching is cheap: 100k URL checks against 4000 domains', () => {
  const doms = Array.from({ length: 4000 }, (_, i) => `site${i}.example${i % 50}.com`)
  const big = createMatcher(doms)
  const t0 = performance.now()
  let n = 0
  for (let i = 0; i < 100000; i++) if (big.classify(`https://www.site${i % 5000}.example${i % 50}.com/watch/${i}`).playable) n++
  const ms = performance.now() - t0
  assert.ok(n > 0)
  assert.ok(ms < 3000, `took ${ms}ms`)
})

test('start times: youtube t/start, h-m-s forms, twitch, #t=', () => {
  assert.equal(parseTimestamp('621s'), 621)
  assert.equal(parseTimestamp('1h2m3s'), 3723)
  assert.equal(parseTimestamp('90'), 90)
  assert.equal(parseTimestamp('1:02:03'), 3723)
  assert.equal(parseTimestamp('2:30'), 150)
  assert.equal(parseTimestamp('abc'), null)
  assert.equal(parseTimestamp('0'), null)
  assert.equal(startTimeOf('https://www.youtube.com/watch?v=a&t=621s'), 621)
  assert.equal(startTimeOf('https://youtu.be/a?t=45'), 45)
  assert.equal(startTimeOf('https://www.youtube.com/watch?v=a&start=12'), 12)
  assert.equal(startTimeOf('https://www.twitch.tv/videos/1?t=1h2m3s'), 3723)
  assert.equal(startTimeOf('https://h/a.mp3#t=30'), 30)
  assert.equal(startTimeOf('https://www.youtube.com/watch?v=a'), null)
  assert.equal(startTimeOf('https://example.org/page?t=5'), null, 't= means nothing on arbitrary sites')
  assert.equal(m.classify('https://www.youtube.com/watch?v=S_M2Q3gDces&t=621s').start, 621)
})

test('quality -> yt-dlp format string', () => {
  assert.deepEqual(QUALITIES.map((q) => q.id), ['best', '2160p', '1440p', '1080p', '720p', '480p', '360p', 'audio'])
  assert.equal(formatFor('best'), 'bv*+ba/b')
  assert.equal(formatFor('audio'), 'bestaudio/best')
  assert.equal(formatFor('1080p'), 'bv*[height<=1080][vcodec^=avc1]+ba/bv*[height<=1080]+ba/b[height<=1080]/b')
  assert.equal(formatFor('360p'), 'bv*[height<=360][vcodec^=avc1]+ba/bv*[height<=360]+ba/b[height<=360]/b')
  assert.equal(formatFor('2160p'), 'bv*[height<=2160]+ba/b[height<=2160]/b')
  assert.equal(formatFor('1440p'), 'bv*[height<=1440]+ba/b[height<=1440]/b')
  // the plugin's HLS fallback reads the first "height<=N" of the selector
  assert.equal(/height<=(\d+)/.exec(formatFor('720p'))[1], '720')
  assert.equal(formatFor('bogus'), formatFor(DEFAULT_QUALITY))
  assert.equal(normalizeQuality(undefined), DEFAULT_QUALITY)
  assert.equal(heightOf('1080p'), 1080)
  assert.equal(heightOf('audio'), null)
  for (const q of QUALITIES) assert.ok(formatFor(q.id).length > 3)
})

test('settings migration: audioOnly (a Hydrus search filter) becomes searchAudioOnly, quality defaults', () => {
  const old = { hydrusUrl: 'http://h', hydrusKey: 'k', audioOnly: false, debug: true }
  const s = normalizeSettings(old)
  assert.equal(s.searchAudioOnly, false)
  assert.equal(s.quality, DEFAULT_QUALITY)
  assert.equal(s.defaultMode, 'replace')
  assert.equal(s.rememberVolume, false)
  assert.equal(s.volume, null)
  assert.ok(!('audioOnly' in s) && !('settingsVersion' in s))
  assert.equal(s.hydrusInstance, 'rpi')
  assert.equal(normalizeSettings({ audioOnly: true }).searchAudioOnly, true)
  assert.equal(normalizeSettings({}).searchAudioOnly, true)
  assert.equal(normalizeSettings({}).apiPath, '')
  assert.equal(normalizeSettings({ apiPath: ' C:/Medeia-API ' }).apiPath, ' C:/Medeia-API ')
  // the new key wins over the legacy one
  assert.equal(normalizeSettings({ audioOnly: true, searchAudioOnly: false }).searchAudioOnly, false)
  // nulls from chrome.storage.get (STORAGE_QUERY) are "not stored"
  assert.equal(normalizeSettings({ quality: null, audioOnly: null, settingsVersion: null }).quality, DEFAULT_QUALITY)
  // garbage is clamped
  const g = normalizeSettings({ quality: '9999p', defaultMode: 'x', volume: 500, rememberVolume: 1 })
  assert.deepEqual([g.quality, g.defaultMode, g.volume, g.rememberVolume], [DEFAULT_QUALITY, 'replace', 130, true])
  assert.equal(normalizeSettings({ quality: 'audio', defaultMode: 'append' }).defaultMode, 'append')
})

test('migrationPatch writes the new keys once and drops the legacy one', () => {
  const p = migrationPatch({ audioOnly: false })
  assert.deepEqual(p.set, { settingsVersion: SETTINGS_VERSION, searchAudioOnly: false, quality: DEFAULT_QUALITY, defaultMode: 'replace' })
  assert.deepEqual(p.remove, ['audioOnly'])
  const done = migrationPatch({ settingsVersion: SETTINGS_VERSION, quality: '720p', defaultMode: 'append', searchAudioOnly: true })
  assert.deepEqual(done, { set: {}, remove: [] })
  // an existing searchAudioOnly is never overwritten by a stale legacy value
  assert.equal(migrationPatch({ audioOnly: true, searchAudioOnly: false, settingsVersion: SETTINGS_VERSION, quality: 'best', defaultMode: 'replace' }).set.searchAudioOnly, undefined)
})

test('audio-only quality turns the Hydrus search filter on by default', () => {
  assert.equal(popupAudioOnlyDefault(normalizeSettings({ searchAudioOnly: false, quality: 'audio' })), true)
  assert.equal(popupAudioOnlyDefault(normalizeSettings({ searchAudioOnly: false })), false)
})

test('play request: format for yt-dlp pages, none for files; start, mode, volume', () => {
  const s = normalizeSettings({ quality: '720p', defaultMode: 'replace', rememberVolume: true, volume: 40 })
  const yt = m.classify('https://www.youtube.com/watch?v=abc&t=90')
  const r = buildPlayRequest({ url: 'https://www.youtube.com/watch?v=abc&t=90', title: 'T', settings: s, classification: yt })
  assert.equal(r.mode, 'replace')
  assert.equal(r.volume, 40)
  assert.deepEqual(r.items[0], { url: 'https://www.youtube.com/watch?v=abc&t=90', title: 'T', resolve: true, start: 90, format: formatFor('720p') })
  const q = buildPlayRequest({ url: 'u', settings: s, classification: yt, quality: 'audio', action: 'queue' })
  assert.equal(q.mode, 'append')
  assert.equal(q.items[0].format, 'bestaudio/best')
  const file = buildPlayRequest({ url: 'https://h/a.mp3', settings: s, classification: m.classify('https://h/a.mp3') })
  assert.equal(file.items[0].resolve, false)
  assert.ok(!('format' in file.items[0]))
  const app = buildPlayRequest({ url: 'u', settings: normalizeSettings({ defaultMode: 'append' }), classification: yt })
  assert.equal(app.mode, 'append')
  assert.ok(!('volume' in app))
})

test('context menu patterns: built-in + cached domains + media extensions; blocked sites excluded', () => {
  const p = urlPatterns(['example-video.net', 'google.com', '1.html'])
  assert.ok(p.includes('*://*.youtube.com/*'))
  assert.ok(p.includes('*://*.example-video.net/*'))
  assert.ok(!p.some((x) => x.includes('google.com/*') && x.startsWith('*://*.google')))
  assert.ok(!p.some((x) => x.includes('.html')))
  assert.ok(p.includes('*://*/*.mp4') && p.includes('*://*/*.mp3?*'))
  assert.ok(p.includes('*://drive.google.com/file/d/*'))
  for (const x of p) assert.match(x, /^\*:\/\/(\*\.)?[a-z0-9.-]+\/|^\*:\/\/\*\/\*\./, x)
  const menu = MENU(p)
  const byId = Object.fromEntries(menu.map((x) => [x.id, x]))
  assert.deepEqual(byId['play-link'].targetUrlPatterns, p)
  assert.deepEqual(byId['queue-page'].documentUrlPatterns, p)
  assert.ok(!byId['send-link'].targetUrlPatterns && !byId['send-page'].documentUrlPatterns, 'Hydrus send stays available everywhere')
  assert.deepEqual(menu.filter((x) => x.targetUrlPatterns).map((x) => x.title), ['Play in mpv', 'Queue in mpv'])
})

test('domain refresh: throttled, cached, sanitized (fake chrome.storage)', async () => {
  const store = {}
  globalThis.chrome = { storage: { local: {
    get: async (q) => Object.fromEntries(Object.entries(typeof q === 'string' ? { [q]: undefined } : q).map(([k, d]) => [k, k in store ? store[k] : d])),
    set: async (o) => { Object.assign(store, o) },
  } }, runtime: {} }
  const dom = await import('../extension/lib/domains.js')
  const calls = []
  const call = async (op) => { calls.push(op); return { ok: true, domains: ['a-site.tv', '1.html', 'co.uk'], ytdlp_version: '2026.1.1' } }
  const r = await dom.refreshDomains('test', call)
  assert.deepEqual([r.ok, r.count], [true, 1])
  assert.deepEqual(calls, ['ytdlp_domains'])
  assert.deepEqual(store.ytdlpDomains, ['a-site.tv'])
  assert.ok((await dom.loadMatcher()).classify('https://a-site.tv/v/1').playable)
  const bad = await dom.refreshDomains('test', async () => ({ ok: false, error: 'native messaging host not found' }))
  assert.equal(bad.ok, false)
  assert.deepEqual(store.ytdlpDomains, ['a-site.tv'], 'a failed refresh keeps the old cache')
  assert.match(store.ytdlpDomainsError, /not found/)
  const now = 10 * 24 * 3600 * 1000
  assert.equal(dom.shouldRefresh({ at: now - 1000, tried: now - 1000, hasDomains: true }, now), false, 'fresh cache')
  assert.equal(dom.shouldRefresh({ at: now - 25 * 3600e3, tried: now - 1000, hasDomains: true }, now), false, 'tried a moment ago')
  assert.equal(dom.shouldRefresh({ at: now - 25 * 3600e3, tried: now - 7 * 3600e3, hasDomains: true }, now), true, 'older than a day')
  assert.equal(dom.shouldRefresh({ at: 0, tried: 0, hasDomains: false }, now), true, 'no cache yet')
  assert.equal(dom.shouldRefresh({ at: 0, tried: now - 60e3, hasDomains: false }, now), false, 'no cache but just tried (host missing): no spawn loop')
  delete globalThis.chrome
})

test('background wires tab events, shortcuts and the matcher without timers or per-tab native calls', () => {
  const bg = readFileSync(join(EXT, 'background.js'), 'utf8')
  for (const needle of ['tabs.onActivated', 'tabs.onUpdated', 'commands.onCommand', 'changeInfo.url', 'action.setIcon', 'setBadgeText', 'setTitle']) assert.ok(bg.includes(needle), needle)
  const onUpdated = bg.split('chrome.tabs.onUpdated.addListener')[1].split('\n})')[0]
  assert.ok(onUpdated.includes('changeInfo.url') && !onUpdated.includes('callOnce'))
  const onActivated = bg.split('chrome.tabs.onActivated.addListener')[1].split('\n})')[0]
  assert.ok(!onActivated.includes('callOnce'), 'tab events never spawn the host directly (only the throttled daily refresh)')
})
