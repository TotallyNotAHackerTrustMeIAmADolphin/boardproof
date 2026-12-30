// node shot.js jobs.json: each svg of the list into its png, at its own size (pictures.py).
const { chromium } = require('playwright');
const fs = require('fs');

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ deviceScaleFactor: 1 });
  for (const job of JSON.parse(fs.readFileSync(process.argv[2], 'utf8'))) {
    await page.setViewportSize({ width: job.width, height: job.height });
    const data = fs.readFileSync(job.svg).toString('base64');
    await page.setContent(`<body style="margin:0;background:#fff"><img src="data:image/svg+xml;base64,${data}" width="${job.width}" height="${job.height}">`);
    await page.locator('img').evaluate((img) => img.decode());
    await page.screenshot({ path: job.png });
  }
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
