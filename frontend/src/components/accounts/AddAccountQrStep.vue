<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import {
  startQrLogin,
  getQrLoginStatus,
  submitQrPassword,
  cancelQrLogin,
} from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'
import { startChainPoll, type ChainPollHandle } from '../../lib/chain-poll'
import { getLocalizedErrorMessage } from '../../lib/types'
import { devLog } from '../../lib/devLog'

const props = defineProps<{
  accountName: string
  password: string
  proxy: string
  loading: boolean
  ensureApiCredentialsValid: () => boolean
  getApiCredentialPayload: () => { api_id?: string; api_hash?: string }
  onLoginSuccess: (token: string) => Promise<void>
}>()

const emit = defineEmits<{
  (e: 'update:loading', value: boolean): void
  (e: 'update:error', value: string): void
}>()

const { t } = useI18n()

const qrImage = ref('')
const loginId = ref('')
/** 二维码加载失败/已过期：清空图片后展示错误占位与重新获取入口 */
const qrLoadFailed = ref(false)
let pollHandle: ChainPollHandle | null = null
let qrRequestSeq = 0
let unmounted = false

const handleQrImageError = () => {
  qrImage.value = ''
  qrLoadFailed.value = true
}

const cancelPendingLogin = () => {
  qrRequestSeq += 1
  pollHandle?.stop()
  pollHandle = null
  if (loginId.value) {
    const token = getAuthToken()
    const pendingLoginId = loginId.value
    loginId.value = ''
    // 取消请求走后台：保持 reset 同步，避免登录方式切换时表单被迟到响应二次清空
    if (token) {
      void cancelQrLogin(token, pendingLoginId).catch((e: unknown) => {
        devLog.warn('cancelQrLogin failed:', getLocalizedErrorMessage(e, t))
      })
    }
  }
}

const reset = () => {
  cancelPendingLogin()
  qrImage.value = ''
  qrLoadFailed.value = false
  loginId.value = ''
}

const pollStatus = async (token: string, lid: string) => {
  try {
    const res = await getQrLoginStatus(token, lid)
    if (unmounted || lid !== loginId.value) return
    if (res.status === 'success') {
      pollHandle?.stop()
      pollHandle = null
      loginId.value = ''
      await props.onLoginSuccess(token)
    } else if (res.status === 'waiting_for_password' || res.status === 'password_required') {
      // 如果已经填了密码，自动提交
      if (props.password) {
        pollHandle?.stop()
        pollHandle = null
        await handleQrPasswordSubmit(token, lid)
      } else {
        emit('update:error', t('addAccount.needPassword'))
        pollHandle?.stop()
        pollHandle = null
        emit('update:loading', false)
      }
    } else if (res.status === 'failed' || res.status === 'expired') {
      pollHandle?.stop()
      pollHandle = null
      // 二维码已失效：清空图片避免用户继续扫描无意义的旧码
      qrImage.value = ''
      emit(
        'update:error',
        res.status === 'expired'
          ? t('addAccount.qrExpired')
          : (res.message || t('addAccount.qrFailed')),
      )
      emit('update:loading', false)
    }
  } catch (e) {
    devLog.error('QR Poll error', e)
  }
}

const handleQrPasswordSubmit = async (token: string, lid: string) => {
  emit('update:loading', true)
  emit('update:error', '')
  try {
    const res = await submitQrPassword(token, {
      login_id: lid,
      password: props.password,
    })
    // 如果后端直接返回 success，说明登录已完成，无需再轮询
    if (res.success) {
      loginId.value = ''
      await props.onLoginSuccess(token)
      return
    }
    // 否则继续轮询等待最终状态
    pollHandle?.stop()
    pollHandle = startChainPoll(() => pollStatus(token, lid), { intervalMs: 3000 })
  } catch (e: unknown) {
    emit('update:error', getLocalizedErrorMessage(e, t, t('addAccount.passwordFailed')))
    emit('update:loading', false)
  }
}

const handleGetQr = async () => {
  if (!props.accountName) {
    emit('update:error', t('addAccount.nameRequired'))
    return
  }
  if (!props.ensureApiCredentialsValid()) return
  const token = getAuthToken()
  if (!token) return

  const seq = ++qrRequestSeq
  emit('update:loading', true)
  emit('update:error', '')
  try {
    const res = await startQrLogin(token, {
      account_name: props.accountName,
      proxy: props.proxy || undefined,
      ...props.getApiCredentialPayload(),
    })
    // 若等待期间弹窗被关闭、切换登录方式或触发了新的取码请求，立即取消过期 login_id，避免泄漏轮询
    if (unmounted || seq !== qrRequestSeq) {
      if (res.login_id) {
        void cancelQrLogin(token, res.login_id).catch((e: unknown) => {
          devLog.warn('cancelQrLogin failed:', getLocalizedErrorMessage(e, t))
        })
      }
      return
    }
    loginId.value = res.login_id
    qrImage.value = res.qr_image || ''
    qrLoadFailed.value = false

    pollHandle?.stop()
    pollHandle = startChainPoll(() => pollStatus(token, res.login_id), { intervalMs: 3000 })
  } catch (e: unknown) {
    if (!unmounted && seq === qrRequestSeq) {
      emit('update:error', getLocalizedErrorMessage(e, t, t('addAccount.getQrFailed')))
    }
  } finally {
    if (!unmounted && seq === qrRequestSeq) {
      emit('update:loading', false)
    }
  }
}

const submit = async (token: string) => {
  if (!loginId.value) {
    emit('update:error', t('addAccount.scanFirst'))
    emit('update:loading', false)
    return
  }
  if (props.password) {
    // handleQrPasswordSubmit 自行管理 loading：提交失败需复位，重启轮询则保持禁用
    await handleQrPasswordSubmit(token, loginId.value)
  } else if (pollHandle?.active) {
    // 没有密码但轮询仍在运行：保留轮询等待扫码完成，
    // 停掉后扫码完成不会再被 pollStatus 检测到
    emit('update:loading', false)
    emit('update:error', t('addAccount.waitScan'))
  } else {
    pollHandle = null
    emit('update:error', t('addAccount.enterPasswordOrWait'))
    emit('update:loading', false)
  }
}

onUnmounted(() => {
  unmounted = true
  cancelPendingLogin()
})

defineExpose({ submit, reset })
</script>

<template>
  <div class="ui-form-section mt-2">
    <div class="flex justify-between items-center mb-4">
      <span class="text-sm text-[var(--sp-text-secondary)] font-medium">{{ t('addAccount.qrHint') }}</span>
      <button
        type="button"
        @click="handleGetQr"
        :disabled="loading"
        class="ui-btn-secondary !px-3 !py-1.5 !text-xs cursor-pointer"
      >
        {{ t('addAccount.getQr') }}
      </button>
    </div>
    <div class="flex justify-center items-center h-48 w-full bg-[var(--sp-surface)] rounded-[var(--sp-radius)] border border-[var(--sp-border)]">
      <img v-if="qrImage" :src="qrImage" class="w-40 h-40" alt="" @error="handleQrImageError" />
      <div v-else class="flex flex-col items-center gap-2">
        <span class="text-sm text-[var(--sp-text-muted)]">{{ qrLoadFailed ? t('addAccount.qrLoadFailed') : t('addAccount.qrArea') }}</span>
        <button
          v-if="qrLoadFailed"
          type="button"
          class="text-xs text-[var(--sp-info-text)] hover:underline cursor-pointer"
          :disabled="loading"
          @click="handleGetQr"
        >
          {{ t('addAccount.retry') }}
        </button>
      </div>
    </div>
  </div>
</template>
