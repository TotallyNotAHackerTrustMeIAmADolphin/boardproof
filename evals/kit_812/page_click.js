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
  console.log(JSON.stringify({ text: await page.locator('#out').inputValue(), errors, unloaded, broken }));
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
