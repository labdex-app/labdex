<script setup>
// Every host agent at a glance: linked or not, what it may do, its certificate, its latest metrics.
// One host's agent, its jobs and its discovery are on the host's Agent tab (HostAgent.vue).
import { computed, ref } from 'vue'
import { Antenna } from 'lucide-vue-next'
import { useQuery } from '../query'
import { ago, siteApi, stamp, toast } from '../store'
import Pager from '../components/Pager.vue'
import { usePaged } from '../paged'

const query = useQuery(() => siteApi('/api/agents'), { onError: (e) => toast(e.message, 'error') })
// hosts with no agent yet: the next ones to enrol
const hostsQ = useQuery(() => siteApi('/api/hosts?fields=name,status,kind'), { onError: () => {} })
const without = computed(() => {
  const have = new Set(agents.value.map((a) => a.host))
  const all = hostsQ.data.value?.hosts || hostsQ.data.value || []
  return (Array.isArray(all) ? all : []).filter((h) => !have.has(h.name) && h.status !== 'offline' && h.kind !== 'vip')
})
const agents = computed(() => query.data.value?.agents || [])
const q = ref('')
const filter = ref('')

const writes = (a) => (a.capabilities || []).filter((c) => (a.host_allow || []).includes(c))
const certState = (a) => {
  const c = a.cert || {}
  if (!c.mode || c.mode === 'off') return ''
  if (!c.issued) return 'none'
  if (c.not_after && new Date(c.not_after) - Date.now() < 14 * 86400e3) return 'expiring'
  return a.linked ? (c.on_link ? 'used' : 'unused') : 'issued'
}
// post-quantum key exchange on the link, as the agent saw it: true, false, or null (can't tell)
const pq = (a) => (a.linked && a.tls ? a.tls.pq ?? null : null)
const tlsLine = (a) => [a.tls?.version, a.tls?.group].filter(Boolean).join(' · ')
const pct = (used, total) => (total ? Math.round((100 * used) / total) : null)

// the cards: key, label, test, the colour of the number, the line under it
const TILES = [
  ['linked', 'Linked', (a) => a.linked, 'ok', 'connected now'],
  ['offline', 'Not linked', (a) => !a.linked, 'warn', 'enrolled, no connection'],
  ['writes', 'Writes on', (a) => writes(a).length > 0, '', 'may change their host'],
  ['root', 'Run as root', (a) => a.root, '', 'not as labdex-agent'],
  ['nocert', 'No certificate', (a) => a.linked && ['unused', 'none'].includes(certState(a)), 'warn', 'linked without one'],
  ['nopq', 'Not post-quantum', (a) => a.linked && pq(a) !== true, 'warn', 'classical key exchange, or unknown'],
]
const BAR = { ok: 'var(--ok)', warn: 'var(--warn)', '': 'var(--accent)' }
const counts = computed(() => Object.fromEntries(TILES.map(([k, , f]) => [k, agents.value.filter(f).length])))
const rows = computed(() => {
  const n = q.value.trim().toLowerCase()
  const f = TILES.find(([k]) => k === filter.value)?.[2]
  return agents.value
    .filter((a) => (!f || f(a)) && (!n || [a.host, a.hostname, a.version, a.facts?.os].join(' ').toLowerCase().includes(n)))
    .sort((a, b) => Number(a.linked) - Number(b.linked) || a.host.localeCompare(b.host))
})
const { page, rows: paged } = usePaged(rows, { resetOn: [q, filter] })
const certUntil = (a) => (a.cert?.not_after ? new Date(a.cert.not_after) : null)
const certDays = (a) => (certUntil(a) ? Math.floor((certUntil(a) - Date.now()) / 86400e3) : null)
const mode = computed(() => query.data.value?.mtls?.mode || agents.value[0]?.cert?.mode || '')
// what a stolen agent key could still do here: link without a certificate, or jobs signed with a plain key file
const noCert = computed(() => agents.value.filter((a) => a.linked && ['unused', 'none'].includes(certState(a))))
const signing = computed(() => query.data.value?.signing || null)
</script>

<template>
  <div class="page">
    <div class="page-head">
      <h1>Agents</h1>
      <span class="h-tag">{{ counts.linked }}/{{ agents.length }} linked</span>
      <span class="grow"></span>
      <input v-model="q" type="search" placeholder="Search hosts, OS, version" aria-label="Search agents">
    </div>

    <p v-if="mode && mode !== 'required' && agents.length" class="warnbox small mb-3">
      Client certificates are <b class="mono">{{ mode }}</b>, so a stolen agent key can link without one<template v-if="noCert.length">:
      {{ noCert.length }} linked {{ noCert.length === 1 ? 'agent presents' : 'agents present' }} no certificate</template>.
      An agent that linked with its certificate once must present it every time. Set
      <a href="https://labdex-app.github.io/labdex/guide/agent/#client-certificates" target="_blank" rel="noopener">LABDEX_AGENT_MTLS=required</a>
      once every agent shows <i>used</i>.
    </p>
    <p v-if="signing && signing.store === 'plain'" class="warnbox small mb-3">
      The job-signing key, which decides what every agent runs, is a plain file in the data folder.
      <RouterLink to="/vault">Set up the vault</RouterLink> and unseal it: labdex moves the key in and removes the file.
    </p>
    <p v-else-if="signing && !signing.ready" class="warnbox small mb-3">
      The vault is sealed, so labdex can't sign agent jobs: they wait until an administrator
      <RouterLink to="/vault">unseals it</RouterLink>.
    </p>

    <div class="kpis">
      <button v-for="[k, label, , tone, sub] in TILES" :key="k" class="kpi" :class="[k, tone && `t-${tone}`, { on: filter === k }]" :aria-pressed="filter === k" @click="filter = filter === k ? '' : k">
        <span class="label">{{ label }}</span>
        <b>{{ counts[k] }}</b>
        <div class="bar"><div :style="{ width: `${pct(counts[k], agents.length) || 0}%`, background: BAR[tone] }"></div></div>
        <span class="small muted">{{ sub }}</span>
      </button>
      <button class="kpi" :class="{ on: filter === 'none' }" :aria-pressed="filter === 'none'" @click="filter = filter === 'none' ? '' : 'none'">
        <span class="label">No agent</span>
        <b>{{ without.length }}</b>
        <div class="bar"><div :style="{ width: `${pct(without.length, without.length + agents.length) || 0}%`, background: 'var(--line-strong)' }"></div></div>
        <span class="small muted">hosts to enrol</span>
      </button>
    </div>

    <div v-if="filter === 'none'" class="card flush">
      <div class="table-wrap"><table>
        <thead><tr><th>Host</th><th class="r">Agent</th></tr></thead>
        <tbody>
          <tr v-for="h in without" :key="h.name"><td><RouterLink :to="`/hosts/${h.name}`" class="mono">{{ h.name }}</RouterLink></td>
            <td class="r"><RouterLink :to="{ path: `/hosts/${h.name}`, query: { tab: 'agent' } }" class="btn small">Enrol</RouterLink></td></tr>
          <tr v-if="!without.length"><td colspan="2" class="empty">Every host has an agent.</td></tr>
        </tbody>
      </table></div>
    </div>

    <div v-else class="card flush">
      <div class="table-wrap">
        <table>
          <thead><tr><th>Host</th><th>Link</th><th>Runs as</th><th>Writes</th><th>Certificate</th><th class="num">CPU</th><th class="num">Memory</th><th class="num">/</th><th>Version</th></tr></thead>
          <tbody>
            <tr v-for="a in paged" :key="a.id">
              <td><RouterLink :to="{ path: `/hosts/${a.host}`, query: { tab: 'agent' } }" class="mono">{{ a.host }}</RouterLink>
                <div v-if="a.facts?.os" class="small faint">{{ a.facts.os }}</div></td>
              <td>
                <span class="st" :class="a.linked ? 'ok' : 'bad'">{{ a.linked ? 'linked' : 'not linked' }}</span>
                <div class="small faint" :title="stamp(a.last_seen)">{{ a.last_seen ? `seen ${ago(a.last_seen)}` : 'never seen' }}</div>
                <div v-if="a.linked" class="small mono" :class="pq(a) === true ? 'ok' : 'warn'"
                  :title="pq(a) === true ? 'post-quantum hybrid key exchange' : 'not post-quantum (or the agent can’t tell)'">
                  {{ tlsLine(a) || 'TLS unknown' }}</div>
              </td>
              <td><span :class="{ warn: a.root }">{{ a.root ? 'root' : 'labdex-agent' }}</span></td>
              <td><span v-if="writes(a).length" class="mono small">{{ writes(a).join(', ') }}</span><span v-else class="faint small">read-only</span></td>
              <td class="small" :title="a.cert?.sha256 || ''">
                <span v-if="certState(a) === 'used'" class="ok">used</span>
                <span v-else-if="certState(a) === 'unused'" class="warn">not on the link</span>
                <span v-else-if="certState(a) === 'none'" class="warn">none</span>
                <span v-else-if="certState(a) === 'expiring'" class="warn">runs out soon</span>
                <span v-else-if="certState(a) === 'issued'" class="faint">issued</span>
                <span v-else class="faint">—</span>
                <div v-if="certUntil(a)" :class="certDays(a) < 30 ? 'warn' : 'faint'">until {{ certUntil(a).toLocaleDateString() }}</div>
              </td>
              <td class="num mono">{{ a.linked && a.metrics?.cpu_percent != null ? `${Math.round(a.metrics.cpu_percent)} %` : '—' }}</td>
              <td class="num mono">{{ a.linked && pct(a.metrics?.mem_total - a.metrics?.mem_available, a.metrics?.mem_total) != null ? `${pct(a.metrics.mem_total - a.metrics.mem_available, a.metrics.mem_total)} %` : '—' }}</td>
              <td class="num mono">{{ a.linked && pct(a.metrics?.root_used, a.metrics?.root_total) != null ? `${pct(a.metrics.root_used, a.metrics.root_total)} %` : '—' }}</td>
              <td class="small mono">{{ a.version || '—' }}</td>
            </tr>
            <tr v-if="!rows.length"><td colspan="9" class="empty">
              <template v-if="agents.length">Nothing matches.</template>
              <template v-else>
                <div class="e-ic"><Antenna :size="18" /></div>
                <div class="e-t">No agents yet</div>
                <p>An agent keeps one outgoing connection to labdex, so a host needs no open port. Enrol one on a host's Agent tab.</p>
                <div class="e-acts"><RouterLink to="/hosts" class="btn">Pick a host</RouterLink>
                  <a href="https://labdex-app.github.io/labdex/guide/agent/" target="_blank" rel="noopener" class="btn ghost">How agents work</a></div>
              </template></td></tr>
          </tbody>
        </table>
      </div>
      <Pager v-model="page" :total="rows.length" unit="agents" />
    </div>
    <p class="hint mt-3">
      Enrol an agent on a host's <b>Agent</b> tab. Client certificates: <span class="mono">{{ mode || '—' }}</span>
      (<a href="https://labdex-app.github.io/labdex/guide/agent/#client-certificates" target="_blank" rel="noopener">LABDEX_AGENT_MTLS</a>).
      Metrics for VictoriaMetrics: <span class="mono">/api/agents/metrics</span>.
    </p>
  </div>
</template>

<style scoped>
.num { text-align: right; font-variant-numeric: tabular-nums; }
.r { text-align: right; }
.st { font-size: 12px; padding: 0 8px; border-radius: 999px; border: 1px solid currentColor; white-space: nowrap; }
.ok { color: var(--ok); }
.bad { color: var(--err); }
.warn { color: var(--warn); }
</style>
