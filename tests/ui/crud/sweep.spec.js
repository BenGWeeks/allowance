const {test, expect} = require('@playwright/test');
const {login, getConfig} = require('../auth-helper');

// The browser is in El Salvador; the sweep is scheduled in London time.
// LNbits registers a service worker; requests it serves would bypass page.route.
test.use({timezoneId: 'America/El_Salvador', viewport: {width: 1280, height: 1100}, serviceWorkers: 'block'});

test('creates a sweep in a chosen time zone and reads it back', async ({page}, testInfo) => {
  await login(page);
  const source = {id: 'synthetic-allowance-wallet', name: 'Allowance A', adminkey: 'synthetic-key-a', inkey: 'synthetic-key-a'};
  const fund = {id: 'synthetic-fund-wallet', name: 'Fund', adminkey: 'synthetic-key-f', inkey: 'synthetic-key-f'};
  const rows = [];
  let created;
  let edited;
  await page.route('**/allowance/api/v1/**', async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    let body;
    let status = 200;
    if (request.method() === 'POST' && pathname.endsWith('/allowance')) {
      created = request.postDataJSON();
      body = {
        ...created, id: 'synthetic-sweep', wallet: source.id, revision: 0, lightning_address: '',
        next_payment_date: created.start_datetime, end_datetime: null, pending_payment_hash: null
      };
      rows.push(body);
      status = 201;
    } else if (request.method() === 'PUT') {
      edited = request.postDataJSON();
      body = {...rows[0], ...edited};
    } else if (request.method() !== 'GET') return route.abort();
    else if (pathname.endsWith('/health')) body = {scheduler_ok: true, overdue: 0, pending: 0};
    else if (pathname.endsWith('/allowance')) body = rows;
    else return route.continue();
    return route.fulfill({status, contentType: 'application/json', body: JSON.stringify(body)});
  });
  await page.goto(getConfig().baseUrl + '/allowance/');
  await page.waitForLoadState('networkidle');
  const notice = page.getByRole('button', {name: /I understand/i});
  if (await notice.isVisible()) await notice.click();
  const setForm = values => page.evaluate(({source, fund, values}) => {
    const root = document.querySelector('[data-cy="allowance-extension"]');
    const vm = [window.app, window.app?._instance?.proxy, window.app?._container?._vnode?.component?.proxy, root.__vueParentComponent?.proxy].find(value => typeof value?.getAllowances === 'function');
    vm.g.user.wallets = [source, fund];
    Object.assign(vm.formDialog.data, values || {});
  }, {source, fund, values});
  await setForm();

  const dialog = page.getByRole('dialog');
  await page.getByRole('button', {name: /New Allowance/i}).click();
  await dialog.getByLabel('Type *', {exact: true}).click();
  await page.getByRole('option', {name: 'Sweep remaining balance', exact: true}).click();
  await expect(dialog.getByLabel('Recipient lightning address *', {exact: true})).toHaveCount(0);
  await expect(dialog.getByText('Wallet to sweep from *', {exact: true})).toBeVisible();
  await dialog.getByLabel('Allowance description *', {exact: true}).fill('sweep:0123456789ab');
  await dialog.getByLabel('Sweep into *', {exact: true}).click();
  // The source wallet is never offered as its own destination.
  await expect(page.getByRole('option', {name: 'Allowance A', exact: true})).toHaveCount(0);
  await page.getByRole('option', {name: 'Fund', exact: true}).click();
  await dialog.getByLabel('Message (optional)', {exact: true}).fill('Unspent allowance returned to Fund');
  await dialog.getByLabel('Sweep at most (sats) *', {exact: true}).fill('100000');
  await dialog.getByLabel('Leave sats received in the last N minutes', {exact: true}).fill('180');
  await dialog.getByLabel('Time zone *', {exact: true}).fill('London');
  await page.getByRole('option', {name: 'Europe/London', exact: true}).click();
  // 08:55 on a Monday, London time (GMT in January).
  await setForm({start_datetime: '2090-01-02 08:55'});
  await expect(dialog.getByLabel('Start date & time *', {exact: true})).toHaveValue('2090-01-02 08:55');
  await dialog.locator('.q-card').screenshot({animations: 'disabled', path: testInfo.outputPath('sweep-create.png')});
  const saved = page.waitForResponse(response => response.request().method() === 'POST');
  await dialog.getByRole('button', {name: 'Create Allowance', exact: true}).click();
  expect((await saved).status()).toBe(201);
  expect(created).toMatchObject({
    kind: 'sweep', wallet: source.id, sweep_wallet: fund.id, sweep_protect_minutes: 180,
    amount: 100000, currency: 'sats', timezone_name: 'Europe/London',
    start_datetime: '2090-01-02T08:55:00.000Z'
  });
  expect(created).not.toHaveProperty('lightning_address');

  const row = page.getByRole('row').filter({hasText: 'sweep:0123456789ab'});
  await expect(row.getByText('Sweep', {exact: true})).toBeVisible();
  await expect(row).toContainText('to wallet Fund');
  await expect(row).toContainText('up to 100000 sats');

  await row.getByRole('button', {name: 'Edit allowance', exact: true}).click();
  await expect(dialog.locator('.q-select').filter({hasText: 'Type *'})).toHaveClass(/disabled/);
  await expect(dialog.locator('.q-select').filter({hasText: 'Sweep into *'})).toContainText('Fund');
  await expect(dialog.getByLabel('Start date & time *', {exact: true})).toHaveValue('2090-01-02 08:55');
  await dialog.getByLabel('Leave sats received in the last N minutes', {exact: true}).fill('30');
  const updated = page.waitForResponse(response => response.request().method() === 'PUT');
  await dialog.getByRole('button', {name: 'Update Allowance', exact: true}).click();
  expect((await updated).status()).toBe(200);
  expect(edited).toMatchObject({sweep_wallet: fund.id, sweep_protect_minutes: 30, currency: 'sats'});
  expect(edited).not.toHaveProperty('lightning_address');
  expect(edited).not.toHaveProperty('kind');
});
