import type { Page } from '@playwright/test';
import { ADMIN_PASSWORD, expect, loginViaUI, test } from './fixtures';

async function openPasskeyTab(page: Page) {
  await page.getByTestId('user-profile-btn').click();
  await page.getByTestId('profile-passkey-tab').click();
}

test.describe('Passkey on a local WebAuthn origin', () => {
  // For the isolated local E2E services, set APP_PASSKEY_ENABLED=1,
  // APP_PASSKEY_RP_ID=localhost, and APP_PASSKEY_ORIGINS=http://localhost:5173.
  // Set PLAYWRIGHT_PASSKEY_E2E=1 and PLAYWRIGHT_BASE_URL=http://localhost:5173 on the test runner.
  test.skip(process.env.PLAYWRIGHT_PASSKEY_E2E !== '1', 'Requires a local server with Passkey enabled');

  test('registers, signs in, and revokes using a Chromium virtual authenticator', async ({ context, page, baseURL }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium', 'Exercises the desktop Chromium UI via CDP');
    expect(new URL(baseURL ?? '').hostname).toBe('localhost');

    const cdp = await context.newCDPSession(page);
    await cdp.send('WebAuthn.enable');
    await cdp.send('WebAuthn.addVirtualAuthenticator', {
      options: {
        protocol: 'ctap2',
        transport: 'internal',
        hasResidentKey: true,
        hasUserVerification: true,
        isUserVerified: true,
      },
    });

    try {
      const name = 'Chromium E2E Passkey';
      const renamed = `${name} (renamed)`;
      const list = page.getByTestId('passkey-list');
      const loginButton = page.getByRole('button', { name: /使用通行密钥登录|Sign in with a passkey/i });

      await test.step('Register and rename a passkey after password sign-in', async () => {
        await loginViaUI(page);
        await openPasskeyTab(page);
        await page.getByTestId('add-passkey').click();
        await page.locator('#profile-passkey-name').fill(name);
        await page.locator('#profile-passkey-password').fill(ADMIN_PASSWORD);
        await page.getByTestId('submit-passkey-action').click();
        await expect(list.getByText(name, { exact: true })).toBeVisible();
        await list.getByRole('listitem').filter({ hasText: name }).getByTestId('rename-passkey').click();
        await page.locator('#profile-passkey-name').fill(renamed);
        await page.getByTestId('submit-passkey-action').click();
        await expect(list.getByText(renamed, { exact: true })).toBeVisible();
        await page.getByRole('button', { name: /^(退出登录|Sign Out)$/i }).click();
        await expect(page).toHaveURL(/\/login$/);
      });

      await test.step('Sign in without filling the password form', async () => {
        await loginButton.click();
        await expect(page).toHaveURL(/\/dashboard$/);
      });

      await test.step('Revoke the credential and invalidate the active session', async () => {
        const token = await page.evaluate(() => localStorage.getItem('tg-signer-token'));
        expect(token).toBeTruthy();
        const headers = { Authorization: `Bearer ${token}` };
        expect((await page.request.get('/api/auth/me', { headers })).status()).toBe(200);

        await openPasskeyTab(page);
        await list.getByRole('listitem').filter({ hasText: renamed }).getByTestId('revoke-passkey').click();
        const password = page.locator('#profile-passkey-password');
        const submit = page.getByTestId('submit-passkey-action');
        await password.fill(`${ADMIN_PASSWORD}-incorrect`);
        await submit.click();
        await expect(page.getByRole('tabpanel').getByRole('alert')).toContainText(/验证失败|Verification failed/i);
        await expect(page).toHaveURL(/\/dashboard$/);
        expect(await page.evaluate(() => localStorage.getItem('tg-signer-token'))).toBe(token);

        await password.fill(ADMIN_PASSWORD);
        await submit.click();
        await expect(page).toHaveURL(/\/login$/);
        expect(await page.evaluate(() => localStorage.getItem('tg-signer-token'))).toBeNull();
        expect((await page.request.get('/api/auth/me', { headers })).status()).toBe(401);
      });

      await test.step('Confirm the password fallback still works and the credential is gone', async () => {
        const rejected = page.waitForResponse((response) =>
          new URL(response.url()).pathname === '/api/auth/passkey/verify',
        );
        await loginButton.click();
        expect((await rejected).status()).toBe(401);
        await expect(page.getByRole('alert')).toContainText(/无法验证此通行密钥|This passkey could not be verified/i);
        await expect(page).toHaveURL(/\/login$/);

        await loginViaUI(page);
        await openPasskeyTab(page);
        const credentials = await page.request.get('/api/user/passkeys', {
          headers: { Authorization: `Bearer ${await page.evaluate(() => localStorage.getItem('tg-signer-token'))}` },
        });
        expect(credentials.ok()).toBe(true);
        expect(await credentials.json()).toEqual([]);
      });
    } finally {
      await cdp.send('WebAuthn.disable');
      await cdp.detach();
    }
  });
});
