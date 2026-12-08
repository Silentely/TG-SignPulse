import { test, expect, loginViaUI } from './fixtures'

for (const theme of ['light', 'dark'] as const) {
  test(`runtime diagnostics works in ${theme} theme`, async ({ page }) => {
    await page.addInitScript((value) => {
      localStorage.setItem('theme', value)
    }, theme)
    await loginViaUI(page)
    await page.goto('/settings')
    const panel = page.locator('#runtime-diagnostics')
    await panel.locator('summary').click()

    await expect(page.locator('html')).toHaveClass(theme === 'dark' ? /\bdark\b/ : /^(?!.*\bdark\b)/)
    await expect(panel.getByText(/^(持久执行 Worker|Persistent execution worker)$/)).toBeVisible()

    const view = panel.locator('#runtime-view')
    await view.selectOption('storage')
    await expect(panel.getByText(/^(任务配置权威来源|Task configuration source of truth) json$/)).toBeVisible()
    await expect.poll(() => panel.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1)

    const storage = '**/api/runtime/storage'
    await page.route(storage, (route) => route.fulfill({ status: 503, json: { detail: 'Unavailable' } }), { times: 1 })
    await panel.getByRole('button', { name: /^(刷新|Refresh)$/i }).click()
    await expect(panel.getByRole('alert')).toBeVisible()
    await panel.getByRole('button', { name: /^(重试|Retry)$/i }).click()
    await expect(panel.getByRole('alert')).toBeHidden()
    await expect(panel.getByText(/^(任务配置权威来源|Task configuration source of truth) json$/)).toBeVisible()
  })
}
