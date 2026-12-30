// node page_click.js page.html '["left","same",...]': judges the page and prints what it shows (page_examples.py).
const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  page.on('request', (r) => { if (!/^(file|data):/.test(r.url())) errors.push('request ' + r.url()); });
  await page.goto('file://' + process.argv[2]);
  const choices = JSON.parse(process.argv[3]);
  for (const [i, value] of choices.entries()) {
    const index = { left: 0, right: 1, same: 2 }[value];
    await page.locator(`input[name=pair${i}]`).nth(index).check();
  }
  await page.locator('details').first().evaluate((d) => { d.open = true; });
  await page.waitForTimeout(300);
  await page.locator('#copy').click();
  const unloaded = await page.evaluate(async () => {
    const all = [...document.images];
    await Promise.all(all.map((i) => i.decode().catch(() => {})));
    return all.filter((i) => !i.naturalWidth).length;
  });
  const broken = await page.evaluate(() => [...document.querySelectorAll('.broken')].filter((e) => e.textContent).length);
  const text = await page.locator('#out').inputValue();
  // kept over a reload, and said so; a browser that refuses storage says that instead and still judges
  await page.reload();
  const reloaded = await page.locator('#out').inputValue();
  const said = await page.locator('#saved').textContent();
  const locked = await browser.newPage();
  locked.on('pageerror', (e) => errors.push(String(e)));
  await locked.addInitScript(() => Object.defineProperty(window, 'localStorage', { get() { throw new Error('refused'); } }));
  await locked.goto('file://' + process.argv[2]);
  await locked.locator('input[name=pair0]').first().check();
  const without = { lines: (await locked.locator('#out').inputValue()).split('\n').length, said: await locked.locator('#saved').textContent() };
  console.log(JSON.stringify({ text, errors, unloaded, broken, reloaded, said, without }));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
