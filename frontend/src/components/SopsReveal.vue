<script setup>
// Break-glass values from SOPS files in a site's repository (LABDEX_SOPS_REVEAL). Administrators
// only; one value at a time, each reveal written to the history, a shown value hides itself again
// after 30 seconds. Before the first reveal: the password again, or (single sign-on without a
// labdex password) a fresh sign-in at the provider.
import { Copy as CopyIcon, Eye, EyeOff, FileLock } from 'lucide-vue-next'
import { onBeforeUnmount, ref } from 'vue'
import { api, ApiError } from '../api'
import Field from './Field.vue'
import Modal from './Modal.vue'
import { toast } from '../store'

defineProps({ sealed: Boolean })
const st = ref(null)
const shown = ref({}) // 'site:path#key' -> value, while visible
const timers = {}
const pw = ref(null) // { password, error, then }
const signIn = ref(false)

async function load() {
  try { st.value = await api.get('/api/sops') } catch { st.value = null } // not an administrator: nothing to show
}
load()
onBeforeUnmount(() => Object.values(timers).forEach(clearTimeout))

const id = (f, key) => `${f.site}:${f.path}#${JSON.stringify(key)}`
const label = (key) => key.join('.')

async function fetchValue(f, key) {
  try {
    return (await api.post('/api/sops/reveal', { site: f.site, path: f.path, key })).value
  } catch (x) {
    const how = x instanceof ApiError && x.status === 403 ? x.fields?.step_up : null
    if (how === 'password') {
      return new Promise((resolve) => { pw.value = { password: '', error: '', then: async () => resolve(await fetchValue(f, key)) } })
    }
    if (how === 'sign-in') { signIn.value = true; return null }
    toast(x.message, 'error')
    return null
  }
}
async function reveal(f, key) {
  const k = id(f, key)
  if (shown.value[k] != null) { hide(k); return }
  const v = await fetchValue(f, key)
  if (v == null) return
  shown.value = { ...shown.value, [k]: v }
  clearTimeout(timers[k])
  timers[k] = setTimeout(() => hide(k), 30000)
}
function hide(k) { const s = { ...shown.value }; delete s[k]; shown.value = s }
async function copy(f, key) {
  const v = shown.value[id(f, key)] ?? (await fetchValue(f, key))
  if (v == null) return
  try { await navigator.clipboard.writeText(v); toast(`${label(key)} copied`) } catch { toast('The browser doesn’t allow copying here', 'error') }
}
async function sendPassword() {
  try {
    await api.post('/api/auth/confirm', { password: pw.value.password })
    const then = pw.value.then
    pw.value = null
    then()
  } catch (x) { pw.value.error = x.fields?.password || x.message }
}
const freshSignIn = () => { window.location.href = '/api/auth/oidc/login?fresh=1&next=/vault' }
</script>

<template>
  <section v-if="st?.enabled" class="card sops">
    <h2><FileLock :size="16" /> SOPS files in git</h2>
    <p class="small muted m-0">Break-glass values from the repository, opened with the age key at
      <span class="mono">{{ st.key_ref }}</span>. Every reveal and copy is written to the history.</p>
    <p v-if="sealed" class="hint">The vault is sealed: the age key can’t be read until an administrator unseals it.</p>
    <div v-for="f in st.files" :key="`${f.site}:${f.path}`" class="file">
      <div class="row small" style="gap: 8px">
        <span class="mono">{{ f.path }}</span>
        <span class="muted">site {{ f.site }}<template v-if="f.commit"> · {{ f.commit.slice(0, 10) }}</template></span>
      </div>
      <p v-if="f.error" class="err small m-0">{{ f.error }}</p>
      <div v-else class="fields">
        <div v-for="key in f.keys" :key="id(f, key)" class="fld">
          <span class="mono fname">{{ label(key) }}</span>
          <span class="mono fval" :class="{ hidden: shown[id(f, key)] == null }">{{ shown[id(f, key)] ?? '••••••••••••' }}</span>
          <button class="btn icon" :disabled="sealed" :title="shown[id(f, key)] != null ? 'Hide' : 'Reveal (written to the history)'"
                  :aria-label="`${shown[id(f, key)] != null ? 'Hide' : 'Reveal'} ${label(key)}`" @click="reveal(f, key)">
            <component :is="shown[id(f, key)] != null ? EyeOff : Eye" :size="15" /></button>
          <button class="btn icon" :disabled="sealed" title="Copy (written to the history)" :aria-label="`Copy ${label(key)}`" @click="copy(f, key)"><CopyIcon :size="15" /></button>
        </div>
      </div>
    </div>
  </section>

  <Modal v-if="pw" title="Confirm your password" @close="pw = null">
    <p class="small muted m-0">Revealing a secret asks again every few minutes.</p>
    <Field label="Password" :error="pw.error"><input v-model="pw.password" type="password" autocomplete="current-password" @keydown.enter="sendPassword"></Field>
    <template #foot>
      <button class="btn" @click="pw = null">Cancel</button>
      <button class="btn primary" :disabled="!pw.password" @click="sendPassword">Confirm</button>
    </template>
  </Modal>

  <Modal v-if="signIn" title="Sign in again" @close="signIn = false">
    <p class="small muted m-0">Revealing a SOPS value needs a sign-in from the last 5 minutes. Your provider asks for your password or passkey again, then you come back here.</p>
    <template #foot>
      <button class="btn" @click="signIn = false">Cancel</button>
      <button class="btn primary" @click="freshSignIn">Sign in again</button>
    </template>
  </Modal>
</template>

<style scoped>
.sops { margin-top: 16px; display: flex; flex-direction: column; gap: 10px; }
.sops h2 { margin: 0; font-size: calc(16px * var(--text)); display: flex; align-items: center; gap: 6px; }
.file { display: flex; flex-direction: column; gap: 6px; }
.fields { display: flex; flex-direction: column; border: 1px solid var(--line); border-radius: var(--r-box); }
.fld { display: grid; grid-template-columns: 200px minmax(0, 1fr) auto auto; gap: 8px; align-items: center; padding: 8px 12px; border-top: 1px solid var(--line); }
.fld:first-child { border-top: 0; }
.fname { color: var(--muted); overflow-wrap: anywhere; }
.fval { overflow-wrap: anywhere; user-select: all; }
.fval.hidden { color: var(--faint); user-select: none; letter-spacing: 1px; }
@media (max-width: 640px) {
  .fld { grid-template-columns: minmax(0, 1fr) auto auto; }
  .fname { grid-column: 1 / -1; }
}
</style>
