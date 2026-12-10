import { createRouter, createWebHistory } from 'vue-router'
import Hosts from './views/Hosts.vue'
import { SITED, barePath, loadMeta, setSite, sitePath, state } from './store'

// every page that shows one site also lives under /sites/<code>/… (see SITED in store.js)
const withSites = (routes) => routes.flatMap((r) => (SITED.includes(r.path) && !r.redirect
  ? [r, { ...r, path: `/sites/:site${r.path === '/' ? '' : r.path}` }]
  : [r]))

export const router = createRouter({
  history: createWebHistory(),
  routes: withSites([
    { path: '/', component: () => import('./views/Dashboard.vue'), meta: { title: 'Dashboard' } },
    { path: '/hosts', component: Hosts, meta: { title: 'Hosts' } },
    { path: '/hosts/:name', component: () => import('./views/HostEdit.vue'), props: true, meta: { title: 'Host' } },
    { path: '/admin/secrets', redirect: '/vault' }, // 1.18: the global secrets live in the vault (global/…)
    { path: '/vault', component: () => import('./views/Vault.vue'), meta: { title: 'Vault' } },
    { path: '/labels', component: () => import('./views/Labels.vue'), meta: { title: 'Labels' } },
    { path: '/cables', component: () => import('./views/Cables.vue'), meta: { title: 'Cables' } },
    { path: '/racks', component: () => import('./views/Racks.vue'), meta: { title: 'Racks' } },
    { path: '/networks', component: () => import('./views/Networks.vue'), meta: { title: 'Networks' } },
    { path: '/networks/:name', component: () => import('./views/NetworkEdit.vue'), props: true, meta: { title: 'Network' } },
    { path: '/aliases', component: () => import('./views/Aliases.vue'), meta: { title: 'Aliases' } },
    { path: '/services', component: () => import('./views/Services.vue'), meta: { title: 'Services' } },
    { path: '/patches', component: () => import('./views/Patches.vue'), meta: { title: 'Patches' } },
    { path: '/workloads', component: () => import('./views/Workloads.vue'), meta: { title: 'Workloads' } },
    { path: '/agents', component: () => import('./views/Agents.vue'), meta: { title: 'Agents' } },
    { path: '/ssh-keys', component: () => import('./views/SshKeys.vue'), meta: { title: 'SSH keys' } },
    { path: '/dns', component: () => import('./views/Dns.vue'), meta: { title: 'DNS' } },
    { path: '/discovery', component: () => import('./views/Discovery.vue'), meta: { title: 'Discovery' } },
    { path: '/plugins', component: () => import('./views/Plugins.vue'), meta: { title: 'Plugins' } },
    { path: '/plugins/:id', component: () => import('./views/Plugin.vue'), props: true, meta: { title: 'Plugin' } },
    { path: '/integrations', redirect: '/plugins' },
    { path: '/integrations/:name', component: () => import('./views/Integration.vue'), props: true, meta: { title: 'Integration' } },
    { path: '/jobs/:id', component: () => import('./views/Job.vue'), props: true, meta: { title: 'Job' } },
    { path: '/features', component: () => import('./views/Features.vue'), meta: { title: 'Features' } },
    { path: '/m/:integration/:page', redirect: (to) => ({ path: `/integrations/${to.params.integration}`, query: { tab: to.params.page } }) }, // old links
    { path: '/history', component: () => import('./views/History.vue'), meta: { title: 'History' } },
    { path: '/history/:id', component: () => import('./views/HistoryEvent.vue'), props: true, meta: { title: 'Change' } },
    { path: '/changes', component: () => import('./views/Changes.vue'), meta: { title: 'Changes' } },
    { path: '/changesets', component: () => import('./views/ChangeSets.vue'), meta: { title: 'Change sets' } },
    { path: '/lint', component: () => import('./views/Lint.vue'), meta: { title: 'Lint' } },
    { path: '/account/sidebar', component: () => import('./views/Sidebar.vue'), meta: { title: 'Your sidebar' } },
    { path: '/account', component: () => import('./views/Account.vue'), meta: { title: 'Account' } },
    { path: '/topology', component: () => import('./views/Topology.vue'), meta: { title: 'Topology' } },
    { path: '/labels', component: () => import('./views/Labels.vue'), meta: { title: 'Labels' } },
    { path: '/impact', component: () => import('./views/Impact.vue'), meta: { title: 'Impact' } },
    { path: '/zones', component: () => import('./views/Zones.vue'), meta: { title: 'Zones' } },
    { path: '/zones/:id', component: () => import('./views/ZoneView.vue'), props: true, meta: { title: 'Zone' } },
    { path: '/policy', component: () => import('./views/Policy.vue'), meta: { title: 'Zone policy' } },
    { path: '/naming', component: () => import('./views/Naming.vue'), meta: { title: 'Naming' } },
    { path: '/about', component: () => import('./views/About.vue'), meta: { title: 'About' } },
    { path: '/help', component: () => import('./views/Help.vue'), meta: { title: 'Help' } },
    { path: '/admin', redirect: '/admin/general' },
    { path: '/admin/zones', redirect: '/zones' },
    { path: '/admin/naming', redirect: '/naming' },
    { path: '/admin/conventions', redirect: '/admin/general' },
    { path: '/admin/:tab', component: () => import('./views/Admin.vue'), props: true, meta: { title: 'Settings' } },
    { path: '/settings', redirect: '/admin/general' },
    { path: '/exports', redirect: '/plugins/exports' },
    { path: '/:rest(.*)*', redirect: '/' },
  ]),
  // back/forward returns to where you were (list pages are kept alive, so the rows are there)
  scrollBehavior: (to, from, saved) => saved || (to.hash ? { el: to.hash } : { top: 0 }),
})

// The address says which site a page shows: /sites/home/hosts is home, /hosts is every site.
// A link inside the app to a page without one (the Overview's "Show them", Ctrl K) keeps the site
// picked in the switcher; addresses from before sites were in the path (/hosts?site=home) move.
router.beforeEach(async (to, from) => {
  const bare = barePath(to.path)
  if (!SITED.includes(bare)) return true
  if (to.params.site) {
    // a site that doesn't exist (deleted, a typo): every site, before the page asks for it
    if (!state.meta) { try { await loadMeta() } catch { /* signed out: the sign-in form shows */ } }
    if (state.meta && !(state.meta.sites || []).some((x) => x.code === to.params.site)) {
      setSite('')
      return { path: bare, query: to.query, hash: to.hash, replace: true }
    }
    if (state.site !== to.params.site) setSite(to.params.site)
    return true
  }
  if (typeof to.query.site === 'string') {
    const { site, ...query } = to.query
    return { path: sitePath(bare, site), query, hash: to.hash, replace: true }
  }
  // first load: the address wins, except the start page, which opens on the site you used last
  const first = !from.matched.length
  if (first && bare !== '/') {
    if (state.site) setSite('')
    return true
  }
  return state.site ? { path: sitePath(bare), query: to.query, hash: to.hash, replace: first } : true
})

router.afterEach((to) => {
  const name = to.params.name && to.params.name !== 'new' ? `${to.params.name} · ` : ''
  document.title = `${name}${to.meta.title || ''} · labdex`
})
