// Regenerates ad5x_monitor/icon.png and logo.png from the SVG sources in this folder.
// Usage (needs Node and Playwright): node design/render.js
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

(async () => {
  const root = path.resolve(__dirname, '..');
  const browser = await chromium.launch();
  for (const [src, out, w, h] of [['icon.svg', 'icon.png', 256, 256], ['logo.svg', 'logo.png', 500, 200]]) {
    const svg = fs.readFileSync(path.join(__dirname, src), 'utf8');
    const page = await (await browser.newContext({ viewport: { width: w, height: h } })).newPage();
    await page.setContent(`<html><body style="margin:0;background:transparent">${svg}</body></html>`);
    await page.screenshot({ path: path.join(root, 'ad5x_monitor', out), omitBackground: true, clip: { x: 0, y: 0, width: w, height: h } });
  }
  await browser.close();
})();
