<script setup>
import { confirm } from '../confirm'
import { computed, onMounted, reactive, ref } from 'vue'
import { api, ApiError } from '../api'
import Copy from '../components/Copy.vue'
import Field from '../components/Field.vue'
import MfaSetup from '../components/MfaSetup.vue'
import { ago, loadAuth, state, toast } from '../store'

const user = computed(() => state.auth.user)
const pw = reactive({ current: '', new: '', again: '' })
const pwErrors = ref({})
const tokens = ref([])
const tok = reactive({ name: '', read_only: false, secrets: false, expires_days: 90 })
const created = ref(null)
const sessions = ref([])
const mfaCode = ref('')
const mfaError = ref('')
const recovery = ref(null)
const settingUp = ref(false)

async function loadTokens() { tokens.value = await api.get('/api/auth/tokens') }
async function loadSessions() { sessions.value = await api.get('/api/auth/sessions').catch(() => []) }
onMounted(() => { loadTokens(); loadSessions() })

async function signOutOthers() {
  const r = await api.del('/api/auth/sessions')
  toast(r.ended ? `Signed out ${r.ended} other session${r.ended === 1 ? '' : 's'}` : 'No other sessions')
  await loadSessions()
}
async function endSession(s) {
  await api.del(`/api/auth/sessions/${s.id}`)
  await loadSessions()
}

async function mfaAction(path) {
  mfaError.value = ''
  try {
    const r = await api.post(path, { code: mfaCode.value })
    mfaCode.value = ''
    if (r?.recovery_codes) recovery.value = r.recovery_codes
    else toast('Two-factor sign-in is off')
    await loadAuth()
  } catch (e) { mfaError.value = e instanceof ApiError && e.errors.length ? e.fields.code || e.message : e.message }
}
async function mfaDone() { settingUp.value = false; await loadAuth() }

async function changePassword() {
  pwErrors.value = {}
  if (pw.new !== pw.again) { pwErrors.value = { again: "Doesn't match" }; return }
  try {
    await api.post('/api/auth/password', { current: pw.current, new: pw.new })
    Object.assign(pw, { current: '', new: '', again: '' })
    toast('Password changed; other sessions are signed out')
    await loadAuth()
  } catch (e) {
    if (e instanceof ApiError && e.errors.length) pwErrors.value = e.fields
    else toast(e.message, 'error')
  }
}

async function createToken() {
  try {
    created.value = await api.post('/api/auth/tokens', { ...tok })
    tok.name = ''
    await loadTokens()
  } catch (e) { toast(e.message, 'error') }
}

async function revoke(t) {
  if (!(await confirm({ title: `Revoke the token “${t.name}”?`, body: `Anything using it stops working.`, action: 'Revoke', danger: true }))) return
  await api.del(`/api/auth/tokens/${t.id}`)
  await loadTokens()
  toast('Token revoked')
}

const PERM_LABEL = { host: 'Hosts', network: 'Networks', alias: 'Aliases', integration: 'Plugins', discovery: 'Discovery', audit: 'History' }
</script>

<template>
  <div class="page">
    <div class="page-head"><h1>{{ user.display_name }}</h1><span v-if="user.username !== user.display_name" class="h-tag">{{ user.username }}</span></div>
    <div class="split">
      <div>
        <div class="card">
          <h2>API tokens</h2>
          <p class="muted small mt-0">For scripts, Ansible and Prometheus. Send as <code>Authorization: Bearer ldx_…</code>. A token acts as you, with your permissions; a read-only token can never change anything. Tokens expire, and only reveal vault secrets when you tick that.</p>
          <div v-if="created" class="warnbox mb-4">
            <div class="small mb-2"><b>Copy “{{ created.name }}” now.</b> It isn't shown again.</div>
            <Copy :text="created.token" />
          </div>
          <div class="table-wrap" v-if="tokens.length">
            <table>
              <thead><tr><th>Name</th><th>Token</th><th>Access</th><th>Expires</th><th>Last used</th><th></th></tr></thead>
              <tbody>
                <tr v-for="t in tokens" :key="t.id">
                  <td>{{ t.name }}</td><td class="mono faint">{{ t.prefix }}</td>
                  <td>{{ t.read_only ? 'read-only' : 'read & write' }}{{ t.secrets ? ', reveals secrets' : '' }}</td>
                  <td class="small">{{ t.expires_at ? new Date(t.expires_at).toLocaleDateString() : 'never' }}</td>
                  <td class="small">{{ ago(t.last_used_at) }}</td>
                  <td class="right"><button class="btn small danger" @click="revoke(t)">Revoke</button></td>
                </tr>
              </tbody>
            </table>
          </div>
          <form class="row mt-4" @submit.prevent="createToken">
            <input v-model.trim="tok.name" type="text" placeholder="Name, e.g. prometheus" style="flex: 1; min-width: 180px" required>
            <select v-model.number="tok.expires_days" class="auto">
              <option :value="30">30 days</option><option :value="90">90 days</option><option :value="365">1 year</option>
            </select>
            <label class="check small"><input v-model="tok.read_only" type="checkbox"> read-only</label>
            <label v-if="!tok.read_only" class="check small"><input v-model="tok.secrets" type="checkbox"> may reveal secrets</label>
            <button class="btn primary">Create token</button>
          </form>
        </div>

        <form v-if="user.has_password && user.via === 'session'" class="card" @submit.prevent="changePassword">
          <h2>Password</h2>
          <div class="grid3">
            <Field label="Current" :error="pwErrors.current"><input v-model="pw.current" type="password" autocomplete="current-password" required></Field>
            <Field label="New" :error="pwErrors.new" hint="10+ characters, not an example from the docs"><input v-model="pw.new" type="password" autocomplete="new-password" required></Field>
            <Field label="New again" :error="pwErrors.again"><input v-model="pw.again" type="password" autocomplete="new-password" required></Field>
          </div>
          <button class="btn primary mt-3">Change password</button>
        </form>

        <div v-if="user.via !== 'token'" class="card">
          <h2>Two-factor sign-in</h2>
          <template v-if="recovery">
            <p class="small mt-0"><b>New recovery codes.</b> The old ones no longer work. Each works once.</p>
            <ul class="codes mono"><li v-for="c in recovery" :key="c">{{ c }}</li></ul>
            <Copy :text="recovery.join('\n')" />
            <button class="btn mt-3" @click="recovery = null">Done</button>
          </template>
          <template v-else-if="user.mfa.enabled">
            <p class="small mt-0">On: signing in with your password also asks for a code from your authenticator.
              {{ user.mfa.recovery_left }} recovery code{{ user.mfa.recovery_left === 1 ? '' : 's' }} left.</p>
            <div v-if="mfaError" class="errbox small">{{ mfaError }}</div>
            <form class="row" @submit.prevent="mfaAction('/api/auth/mfa/recovery')">
              <input v-model.trim="mfaCode" inputmode="numeric" autocomplete="one-time-code" placeholder="Code" class="mono auto" required>
              <button class="btn">New recovery codes</button>
              <button v-if="!user.mfa.required" type="button" class="btn danger" :disabled="!mfaCode" @click="mfaAction('/api/auth/mfa/disable')">Turn off</button>
            </form>
            <p v-if="user.mfa.required" class="hint">Administrators keep it on. Lost your phone? Use a recovery code, or ask another administrator to reset it.</p>
          </template>
          <template v-else>
            <p class="small mt-0">Off. {{ user.has_password ? 'Add a code from your phone to your password.' : 'Single sign-on users can still use it to confirm who they are before revealing a secret.' }}</p>
            <MfaSetup v-if="settingUp" @done="mfaDone" />
            <button v-else class="btn" @click="settingUp = true">Set up</button>
          </template>
        </div>

        <div v-if="user.via === 'session'" class="card">
          <h2>Where you're signed in</h2>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Browser</th><th>From</th><th>Signed in</th><th>Last seen</th><th></th></tr></thead>
              <tbody>
                <tr v-for="s in sessions" :key="s.id">
                  <td class="small ellip" :title="s.agent">{{ s.agent || '—' }}<span v-if="s.via === 'oidc'" class="h-tag">SSO</span></td>
                  <td class="mono small">{{ s.ip }}</td>
                  <td class="small">{{ ago(s.created_at) }}</td><td class="small">{{ ago(s.last_seen_at) }}</td>
                  <td class="right"><span v-if="s.current" class="small faint">this browser</span>
                    <button v-else class="btn small" @click="endSession(s)">Sign out</button></td>
                </tr>
              </tbody>
            </table>
          </div>
          <button class="btn mt-3" :disabled="sessions.length < 2" @click="signOutOthers">Sign out everywhere else</button>
        </div>
      </div>
      <aside class="card">
        <h3>What you can do</h3>
        <p v-if="user.is_admin" class="small">Administrator: everything.</p>
        <dl v-else class="kv">
          <template v-for="(acts, type) in user.permissions" :key="type">
            <dt>{{ PERM_LABEL[type] || type }}</dt>
            <dd class="small">{{ acts.length ? acts.join(', ') : '—' }}</dd>
          </template>
        </dl>
        <p class="hint">Somewhere in the inventory, at least. Roles can be limited to zones, networks, tags or names, so some objects may still be read-only. Groups: {{ user.groups.join(', ') || 'none' }}.</p>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.codes { columns: 2; list-style: none; padding: 0; margin: 10px 0; }
.ellip { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
