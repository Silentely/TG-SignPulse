import { describe, expect, it, vi, beforeEach } from 'vitest'
import { effectScope, nextTick, ref } from 'vue'
import { useFormDirtyGuard } from '../composables/useFormDirtyGuard'
import { useConfirm } from '../composables/useConfirm'

describe('useFormDirtyGuard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('非脏状态直接放行关闭且不拦截 beforeunload', async () => {
    const scope = effectScope()
    const isDirty = ref(false)
    const active = ref(true)
    const onClose = vi.fn()

    let guard!: ReturnType<typeof useFormDirtyGuard>
    scope.run(() => {
      guard = useFormDirtyGuard({
        isDirty,
        active,
        getPrompt: () => ({
          title: 'Unsaved',
          message: 'Discard?',
          confirmText: 'Discard',
          cancelText: 'Cancel',
        }),
        guardRouteLeave: false,
      })
    })

    const closed = await guard.requestClose(onClose)
    expect(closed).toBe(true)
    expect(onClose).toHaveBeenCalledTimes(1)

    const ev = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
    window.dispatchEvent(ev)
    expect(ev.defaultPrevented).toBe(false)

    scope.stop()
  })

  it('脏状态拦截 beforeunload 并弹出关闭二次确认，销毁作用域后解绑监听', async () => {
    const scope = effectScope()
    const isDirty = ref(true)
    const active = ref(true)
    const onClose = vi.fn()

    let guard!: ReturnType<typeof useFormDirtyGuard>
    scope.run(() => {
      guard = useFormDirtyGuard({
        isDirty,
        active,
        getPrompt: () => ({
          title: 'Unsaved',
          message: 'Discard?',
          confirmText: 'Discard',
          cancelText: 'Cancel',
        }),
        guardRouteLeave: false,
      })
    })

    await nextTick()
    const ev1 = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
    window.dispatchEvent(ev1)
    expect(ev1.defaultPrevented).toBe(true)

    const { state, cancel, accept } = useConfirm()
    const p1 = guard.requestClose(onClose)
    await nextTick()
    expect(state.value.open).toBe(true)
    cancel()
    expect(await p1).toBe(false)
    expect(onClose).not.toHaveBeenCalled()

    const p2 = guard.requestClose(onClose)
    await nextTick()
    accept()
    expect(await p2).toBe(true)
    expect(onClose).toHaveBeenCalledTimes(1)

    // 销毁作用域后不再拦截 beforeunload
    scope.stop()
    const ev2 = new Event('beforeunload', { cancelable: true }) as BeforeUnloadEvent
    window.dispatchEvent(ev2)
    expect(ev2.defaultPrevented).toBe(false)
  })

  it('requestClose 并发重入时通过锁忽略重复触发，避免冲掉首个确认框', async () => {
    const scope = effectScope()
    const isDirty = ref(true)
    const active = ref(true)
    const onClose = vi.fn()

    let guard!: ReturnType<typeof useFormDirtyGuard>
    scope.run(() => {
      guard = useFormDirtyGuard({
        isDirty,
        active,
        getPrompt: () => ({
          title: 'Unsaved',
          message: 'Discard?',
          confirmText: 'Discard',
          cancelText: 'Cancel',
        }),
        guardBeforeUnload: false,
        guardRouteLeave: false,
      })
    })

    const { accept } = useConfirm()
    const p1 = guard.requestClose(onClose)
    const p2 = guard.requestClose(onClose)
    expect(await p2).toBe(false)

    await nextTick()
    accept()
    expect(await p1).toBe(true)
    expect(onClose).toHaveBeenCalledTimes(1)

    scope.stop()
  })
})
