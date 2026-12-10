<script setup>
// Two-factor sign-in: scan a QR code into an authenticator app, confirm one code, keep the
// recovery codes. Used by the sign-in gate (administrators must) and the account page.
import { ref } from 'vue'
import { api, ApiError } from '../api'
import Copy from './Copy.vue'
import Field from './Field.vue'
import QrCode from './QrCode.vue'

const emit = defineEmits(['done'])
const setup = ref(null) // { secret, uri }
const code = ref('')
const error = ref('')
const busy = ref(false)
const recovery = ref(null)

async function start() {
  error.value = ''
  busy.value = true
  try { setup.value = await api.post('/api/auth/mfa/setup') } catch (e) { error.value = e.message } finally { busy.value = false }
}

async function enable() {
  error.value = ''
  busy.value = true
  try {
    recovery.value = (await api.post('/api/auth/mfa/enable', { code: code.value })).recovery_codes
  } catch (e) {
    error.value = e instanceof ApiError && e.errors.length ? e.fields.code || e.message : e.message
  } finally { busy.value = false }
}

const grouped = (s) => s.replace(/(.{4})/g, '$1 ').trim()
</script>

<template>
  <div class="mfa">
    <div v-if="error" class="errbox mb-3" role="alert">{{ error }}</div>
    <template v-if="recovery">
      <p class="m-0"><b>Two-factor sign-in is on.</b> Keep these recovery codes somewhere safe, like your password manager.
        Each works once, in place of a code, if you lose your phone.</p>
      <ul class="codes mono">
        <li v-for="c in recovery" :key="c">{{ c }}</li>
      </ul>
      <Copy :text="recovery.join('\n')" />
      <button class="btn primary mt-3" @click="emit('done')">I saved them</button>
    </template>
    <template v-else-if="setup">
      <div class="scan">
        <div class="qr"><QrCode :text="setup.uri" /></div>
        <div>
          <p class="m-0">Scan this with an authenticator app (Aegis, 2FAS, Google Authenticator, 1Password …), or type the key:</p>
          <p class="mono key">{{ grouped(setup.secret) }}</p>
          <form @submit.prevent="enable">
            <Field label="The 6-digit code it shows">
              <input v-model.trim="code" inputmode="numeric" autocomplete="one-time-code" maxlength="8" required autofocus class="mono">
            </Field>
            <button class="btn primary" :disabled="busy || code.length < 6">{{ busy ? 'Checking…' : 'Turn on' }}</button>
          </form>
        </div>
      </div>
    </template>
    <button v-else class="btn primary" :disabled="busy" @click="start">Set up two-factor sign-in</button>
  </div>
</template>

<style scoped>
.scan { display: grid; grid-template-columns: 180px minmax(0, 1fr); gap: 18px; align-items: start; }
.qr { background: #fff; padding: 6px; border-radius: var(--r-box); width: 180px; }
.key { font-size: calc(15px * var(--text)); letter-spacing: .04em; word-break: break-all; }
.codes { columns: 2; list-style: none; padding: 0; margin: 14px 0; }
.codes li { padding: 2px 0; }
@media (max-width: 600px) { .scan { grid-template-columns: minmax(0, 1fr); } }
</style>
