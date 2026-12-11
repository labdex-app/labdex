import { reactive } from 'vue'
import { api } from './api'
import { clearQueries, invalidate } from './query'

export const state = reactive({
  auth: null, // /api/auth/status
  meta: null,
  nav: null, // /api/nav: tree, modules, what to show
  lint: null, // { error, warning, info }
  pending: 0, // plans waiting for review
  pendingSites: {}, // the same per site ('' for integrations without one), for the site switcher
  toast: null, // { text, kind, sub?, to? }
  live: false, // the event stream is open: the status bar's "live"
  bar: null, // /api/statusbar: git sync per site, agents, vault
  site: readSite(), // the site switcher: '' is every site
  sidebar: { pins: [], hidden: [], order: [], from_default: true }, // /api/me/sidebar: only for this user
})

export async function loadSidebar() {
  try { state.sidebar = await api.get('/api/me/sidebar') } catch { /* an API token has no sidebar */ }
}
export async function saveSidebar(next) {
  const before = state.sidebar
  // changing pages makes them yours; changing pins alone keeps following the default pages
  state.sidebar = { ...before, ...next, from_default: 'hidden' in next || 'order' in next ? false : before.from_default } // at once; put back if the server says no
  try { state.sidebar = await api.put('/api/me/sidebar', state.sidebar) } catch (e) { state.sidebar = before; toast(e.message, 'error') }
}
export const isPinned = (to) => state.sidebar.pins.some((p) => p.to === to)
export function togglePin(pin) {
  const pins = isPinned(pin.to) ? state.sidebar.pins.filter((p) => p.to !== pin.to) : [...state.sidebar.pins, pin]
  return saveSidebar({ pins })
}

function readSite() { try { return localStorage.getItem('labdex-site') || '' } catch { return '' } }
export function setSite(code) {
  state.site = code || ''
  try { localStorage.setItem('labdex-site', state.site) } catch { /* */ }
}

// Pages that show one site under /sites/<code>/…, like a tenant; without the prefix they show every
// site. Everything else (a host, settings, zones, features) is the same for every site.
export const SITED = ['/', '/lint', '/discovery', '/hosts', '/networks', '/services', '/topology', '/aliases', '/dns',
  '/patches', '/agents', '/workloads', '/changes', '/history']
// the API answers the same way: /api/sites/<code>/hosts (backend/labdex/sites.py SITE_PATHS)
const SITE_API = new Set(['agents', 'aliases', 'dashboard', 'discovery', 'dns', 'history', 'hosts', 'integrations', 'jobs',
  'lint', 'nav', 'networks', 'patches', 'search', 'services', 'topology', 'workloads'])

const SITE_PREFIX = /^\/sites\/([^/]+)/
// /sites/home/hosts → /hosts
export const barePath = (path) => path.replace(SITE_PREFIX, '') || '/'
// /hosts → /sites/home/hosts on a site's page; pages that aren't per site stay as they are
export function sitePath(path, site = state.site) {
  const bare = barePath(path)
  if (!site || !SITED.includes(bare)) return bare
  return `/sites/${encodeURIComponent(site)}${bare === '/' ? '' : bare}`
}
// /api/hosts?x=1 → /api/sites/home/hosts?x=1 while a site is picked
export function siteApi(path, site = state.site) {
  const m = /^\/api\/([a-z-]+)(.*)$/.exec(path)
  if (!site || !m || !SITE_API.has(m[1])) return path
  return `/api/sites/${encodeURIComponent(site)}/${m[1]}${m[2]}`
}

export async function refreshBar() {
  try { state.bar = await api.get('/api/statusbar') } catch { /* keep the last one */ }
}

export async function loadAuth() {
  state.auth = await api.get('/api/auth/status')
  return state.auth
}

export async function loadMeta() {
  state.meta = await api.get('/api/meta')
  return state.meta
}

export async function refreshLint() {
  try {
    state.lint = (await api.get(siteApi('/api/lint'))).summary
  } catch {
    state.lint = null
  }
}

export async function refreshPending() {
  try {
    const jobs = can('integration', 'view') ? await api.get('/api/jobs?status=planned&limit=200') : []
    const sites = {}
    for (const j of jobs) sites[j.site || ''] = (sites[j.site || ''] || 0) + 1
    state.pending = jobs.length
    state.pendingSites = sites
  } catch {
    state.pending = 0
    state.pendingSites = {}
  }
}

// plans waiting in the site picked in the switcher; plans of integrations without a site count everywhere
export function pendingHere() {
  if (!state.site) return state.pending
  return (state.pendingSites[state.site] || 0) + (state.pendingSites[''] || 0)
}

export async function loadNav() {
  try { state.nav = await api.get('/api/nav') } catch { /* keep the old one */ }
}

// One Server-Sent Events stream per tab: plan count always, a job's output when a page watches one.
let es = null
let watched = null // { id, onJob, onLog }
let lastRev = null
function openStream() {
  if (es) es.close()
  if (typeof EventSource === 'undefined') return
  es = new EventSource(watched ? `/api/events?job=${watched.id}` : '/api/events')
  es.onopen = () => { state.live = true }
  es.addEventListener('pending', (e) => {
    const { count: n, sites = {} } = JSON.parse(e.data)
    state.pendingSites = sites
    if (n !== state.pending) { state.pending = n; loadNav() }
  })
  es.addEventListener('revision', (e) => {
    const rev = JSON.parse(e.data).rev
    if (lastRev !== null && rev !== lastRev) { invalidate(); refreshLint(); loadNav(); refreshBar() }
    lastRev = rev
  })
  es.addEventListener('job', (e) => watched?.onJob(JSON.parse(e.data)))
  es.addEventListener('log', (e) => watched?.onLog(JSON.parse(e.data).text))
  es.addEventListener('bye', () => { es.close(); setTimeout(openStream, 200) })
  es.onerror = () => { state.live = false; es.close(); es = null; setTimeout(() => { if (!es && state.auth?.user) openStream() }, 3000) }
}
export function startEvents() { if (!es) openStream() }
export function stopEvents() { es?.close(); es = null; state.live = false; lastRev = null; clearQueries() }
export function watchJob(id, onJob, onLog) { watched = { id, onJob, onLog }; openStream() }
export function unwatchJob(id) { if (watched?.id === id) { watched = null; openStream() } }

// What the signed-in user may do somewhere in the inventory. The server decides
// per object; this only hides buttons that can never work.
export function can(type, action) {
  return Boolean(state.meta?.permissions?.[type]?.includes(action))
}

export const me = () => state.auth?.user

let timer
export function toast(text, kind = 'ok', more = {}) {
  state.toast = { text, kind, ...more }
  clearTimeout(timer)
  timer = setTimeout(() => { state.toast = null }, kind === 'error' ? 5000 : 2200)
}

export async function copy(text) {
  try {
    await navigator.clipboard.writeText(text)
    toast(`Copied ${text.length > 60 ? text.slice(0, 57) + '…' : text}`)
  } catch {
    toast('Copy failed: the browser blocked clipboard access', 'error')
  }
}

// Called after every successful write so counts, lint and hook plans stay current.
export async function changed() {
  invalidate()
  await Promise.all([loadMeta(), refreshLint(), loadNav()])
}

export function tagColour(name) {
  return state.meta?.tags?.find((t) => t.name === name)?.colour || ''
}

export function zoneHex(code) {
  return state.meta?.zones.find((x) => x.code === code)?.hex || 'var(--c-white)'
}

export function zoneLong(code) {
  return state.meta?.zones.find((x) => x.code === code)?.long || code
}

export function ago(iso) {
  if (!iso) return '—'
  const s = (Date.now() - new Date(iso).getTime()) / 1000
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  if (s < 86400 * 14) return `${Math.floor(s / 86400)} d ago`
  return new Date(iso).toLocaleDateString()
}

export const stamp = (iso) => (iso ? new Date(iso).toLocaleString() : '—')
