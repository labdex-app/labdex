<script setup>
// What a session must do before labdex opens: change the initial password (the administrator
// from LABDEX_ADMIN_PASSWORD), then, for administrators, set up two-factor sign-in.
import { reactive, ref } from 'vue'
import { api, ApiError } from '../api'
import mark from '../assets/mark.svg'
import Field from './Field.vue'
import MfaSetup from './MfaSetup.vue'
import { state } from '../store'

const props = defineProps({ done: { type: Function, required: true }, logout: { type: Function, required: true } })
const pw = reactive({ current: '', new: '', again: '' })
const errors = ref({})
const message = ref('')
const busy = ref(false)

async function changePassword() {
  errors.value = {}
  message.value = ''
  if (pw.new !== pw.again) { errors.value = { again: "Doesn't match" }; return }
  busy.value = true
  try {
    await api.post('/api/auth/password', { current: pw.current, new: pw.new })
    await props.done()
  } catch (e) {
    if (e instanceof ApiError && e.errors.length) errors.value = e.fields
    else message.value = e.message
  } finally { busy.value = false }
}

async function finished() {
  try { await props.done() } catch (e) { message.value = e.message }
}
</script>

<template>
  <main class="gate">
    <div class="card box">
      <div class="brand"><img :src="mark" alt="" width="22" height="22"><span>labdex</span></div>
      <div v-if="message" class="errbox mb-3" role="alert">{{ message }}</div>
      <form v-if="state.auth.user.pending === 'password_change'" @submit.prevent="changePassword">
        <h1>Choose your own password</h1>
        <p class="muted">This account was made with a password from the server's settings. Pick one only you know.</p>
        <Field label="Current password" :error="errors.current"><input v-model="pw.current" type="password" autocomplete="current-password" required autofocus></Field>
        <Field label="New password" :error="errors.new" hint="At least 10 characters, not an example from the docs">
          <input v-model="pw.new" type="password" autocomplete="new-password" required></Field>
        <Field label="New password again" :error="errors.again"><input v-model="pw.again" type="password" autocomplete="new-password" required></Field>
        <button class="btn primary mt-3" :disabled="busy">{{ busy ? 'Saving…' : 'Change password' }}</button>
      </form>
      <template v-else>
        <h1>Set up two-factor sign-in</h1>
        <p class="muted">Administrators sign in with a password and a code from their phone. Set it up once; labdex opens right after.</p>
        <MfaSetup @done="finished" />
      </template>
      <p class="small mt-4"><button class="linkish" @click="logout">Sign out</button></p>
    </div>
  </main>
</template>

<style scoped>
.gate { min-height: 100vh; display: grid; place-items: center; padding: 16px;
  background-color: var(--bg); background-image: radial-gradient(var(--dot) 1px, transparent 1.2px); background-size: 22px 22px; }
.box { width: min(620px, 100%); padding: 28px 30px; }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 600; margin-bottom: 18px; }
.brand img { border-radius: 6px; }
h1 { font-size: calc(22px * var(--text)); margin: 0 0 6px; }
.linkish { background: none; border: 0; padding: 0; color: var(--accent-soft); cursor: pointer; font: inherit; }
</style>
