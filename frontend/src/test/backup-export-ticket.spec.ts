import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

describe('exportBackupArchive streaming ticket delivery', () => {
  const originalFetch = globalThis.fetch

  beforeEach(() => {
    vi.restoreAllMocks()
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
  })

  it('uses one-time ticket URL for local download without buffering Blob, keeping password in body', async () => {
    const clicked: Array<{ href: string; download: string }> = []
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push({ href: this.getAttribute('href') || '', download: this.download })
      })
    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL')

    let capturedUrl = ''
    let capturedInit: RequestInit | undefined
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      capturedUrl = String(input)
      capturedInit = init
      return new Response(
        JSON.stringify({
          success: true,
          mode: 'download',
          download_ticket: 'tk-abc-123',
          download_url: '/api/ops/backup/download/tk-abc-123',
          filename: 'tg-signpulse-backup-20261201.spbak',
          size_bytes: 104857600,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      )
    }) as typeof fetch

    const { exportBackupArchive } = await import('../lib/api/ops')
    const res = await exportBackupArchive('jwt-token', 'download', {
      format: 'spbak',
      password: 'my-body-password',
    })

    expect(res).toEqual({
      mode: 'download',
      filename: 'tg-signpulse-backup-20261201.spbak',
    })
    expect(capturedUrl).toContain('delivery=ticket')
    expect(capturedUrl).not.toContain('my-body-password')
    expect(capturedInit?.body).toBeInstanceOf(FormData)
    expect((capturedInit?.body as FormData).get('password')).toBe('my-body-password')
    expect(clickSpy).toHaveBeenCalledTimes(1)
    expect(clicked[0]).toEqual({
      href: '/api/ops/backup/download/tk-abc-123',
      download: 'tg-signpulse-backup-20261201.spbak',
    })
    // Must NOT allocate an in-memory Blob URL
    expect(createObjectUrlSpy).not.toHaveBeenCalled()
  })

  it('preserves WebDAV JSON response without triggering browser download', async () => {
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    globalThis.fetch = vi.fn(async () =>
      new Response(
        JSON.stringify({
          success: true,
          mode: 'webdav',
          message: 'uploaded',
          remote_url: 'https://dav.example.com/a.spbak',
          filename: 'a.spbak',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    ) as typeof fetch

    const { exportBackupArchive } = await import('../lib/api/ops')
    const res = await exportBackupArchive('jwt-token', 'webdav')
    expect(res.mode).toBe('webdav')
    expect(res.filename).toBe('a.spbak')
    expect(clickSpy).not.toHaveBeenCalled()
  })

  it('falls back to blob download when legacy backend streams binary directly', async () => {
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const createObjectUrlSpy = vi
      .spyOn(URL, 'createObjectURL')
      .mockReturnValue('blob:legacy-backup')
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})

    globalThis.fetch = vi.fn(async () =>
      new Response(new Uint8Array([1, 2, 3, 4]), {
        status: 200,
        headers: {
          'Content-Type': 'application/gzip',
          'Content-Disposition': 'attachment; filename="legacy.tar.gz"',
        },
      }),
    ) as typeof fetch

    const { exportBackupArchive } = await import('../lib/api/ops')
    const res = await exportBackupArchive('jwt-token', 'download')
    expect(res).toEqual({ mode: 'download', filename: 'legacy.tar.gz' })
    expect(createObjectUrlSpy).toHaveBeenCalledTimes(1)
    expect(clickSpy).toHaveBeenCalledTimes(1)
  })

  it('supports external AbortSignal cancellation', async () => {
    const controller = new AbortController()
    globalThis.fetch = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener(
          'abort',
          () => reject(new DOMException('Aborted', 'AbortError')),
          { once: true },
        )
      }),
    ) as typeof fetch

    const { exportBackupArchive } = await import('../lib/api/ops')
    const promise = exportBackupArchive('jwt-token', 'download', {
      signal: controller.signal,
    })
    controller.abort()
    await expect(promise).rejects.toMatchObject({ code: 'NETWORK_ABORTED' })
  })
})
