import { describe, expect, it, vi } from 'vitest'
import { fetchFreshQuery, invalidateQueryDomain, queryClient } from '../lib/query-client'

describe('query-client helpers', () => {
  it('bypasses completed cache on subsequent fetchFreshQuery calls', async () => {
    const key = ['test', 'fresh'] as const
    const fetcher = vi.fn().mockResolvedValueOnce('first').mockResolvedValueOnce('second')

    const first = await fetchFreshQuery(key, fetcher)
    const second = await fetchFreshQuery(key, fetcher)

    expect(first).toBe('first')
    expect(second).toBe('second')
    expect(fetcher).toHaveBeenCalledTimes(2)
  })

  it('starts a fresh request when a newer fetchFreshQuery supersedes an in-flight one', async () => {
    const key = ['test', 'supersede'] as const
    let resolveStale: ((value: string) => void) | undefined
    const staleFetcher = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          resolveStale = resolve
        }),
    )
    const freshFetcher = vi.fn().mockResolvedValue('fresh-result')

    const pStale = fetchFreshQuery(key, staleFetcher)
    const pFresh = fetchFreshQuery(key, freshFetcher)

    expect(staleFetcher).toHaveBeenCalledTimes(1)
    expect(freshFetcher).toHaveBeenCalledTimes(1)
    expect(await pFresh).toBe('fresh-result')

    resolveStale?.('stale-result')
    expect(await pStale).toBe('stale-result')
  })

  it('invalidates matching domain queries', async () => {
    const key = ['test', 'domain', 'list'] as const
    queryClient.setQueryData(key, ['a'])
    await invalidateQueryDomain(['test', 'domain'])
    const state = queryClient.getQueryState(key)
    expect(state?.isInvalidated).toBe(true)
  })
})
