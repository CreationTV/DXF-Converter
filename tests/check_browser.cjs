// Optional Edge test. Run via tests/check_exe.py with Playwright on NODE_PATH.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const dir = path.resolve('.qa');
fs.mkdirSync(dir, { recursive: true });

async function test(browser) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', req => {
    if (/^https?:/.test(req.url()) && !req.url().startsWith(process.env.DXF_TEST_URL + '/'))
      errors.push('External request ' + req.url());
  });
  page.setDefaultTimeout(15000);
  await page.goto(process.env.DXF_TEST_URL);
  const shot = name => page.screenshot({ path: path.join(dir, name + '.png') });
  const ready = () => page.waitForSelector('#btnExport:enabled');
  const getTrace = async action => {
    const response = page.waitForResponse(r => r.url().endsWith('/api/trace'));
    await action();
    const data = await (await response).json();
    assert.ok(data.paths, JSON.stringify(data).slice(0, 100));
    await ready();
    return data;
  };
  async function download(name, uniform) {
    const [download, req] = await Promise.all([
      page.waitForEvent('download'), page.waitForRequest(r => r.url().endsWith('/api/export')),
      page.click('#btnExport')
    ]);
    assert.ok(download.suggestedFilename().endsWith('.dxf'));
    const file = path.join(dir, name + '.dxf');
    await download.saveAs(file);
    const { width, height } = req.postDataJSON();
    execFileSync(path.resolve('.venv/Scripts/python.exe'), ['-c', [
      'import ezdxf, sys',
      'from ezdxf import bbox',
      'doc=ezdxf.readfile(sys.argv[1])',
      'audit=doc.audit()',
      'assert doc.units==4 and not audit.errors and not audit.fixes',
      'model=doc.modelspace()',
      'assert len(model)==7 and all(p.closed for p in model)',
      'arcs=sum(bool(p.has_arc) for p in model)',
      'box=bbox.extents(model)',
      'print("DXF",sys.argv[1],"bbox",box.size,"paths with arcs",arcs)',
      'assert bool(arcs)==(sys.argv[4]=="true")',
      'assert abs(box.size.x-float(sys.argv[2]))<0.02 and abs(box.size.y-float(sys.argv[3]))<0.02',
    ].join('\n'), file, String(width), String(height), String(uniform)], {stdio: 'inherit'});
    return {width, height};
  }
  await shot('start');
  const sample = await getTrace(() => page.click('#btnEmptySample'));
  const [x0,y0,x1,y1] = sample.bounds;
  const ratio = (y1-y0)/(x1-x0);
  assert.equal(sample.paths.length, 7);
  assert.ok(sample.paths.every(p => p.closed));
  await page.waitForTimeout(2600);
  await shot('sample');
  for (const mode of ['source', 'overlay', 'vector']) {
    const button = page.locator('[data-view="' + mode + '"]');
    await button.click();
    assert.equal(await button.getAttribute('aria-checked'), 'true');
    await page.waitForTimeout(100);
    if (mode === 'overlay') await shot('overlay');
  }
  const first = await download('flange', true);
  assert.ok(Math.abs(first.height - 100 * ratio) < 1e-8);
  await page.fill('#dimW', '137.25');
  await page.locator('#dimW').blur();
  const scaled = await download('scaled', true);
  assert.equal(scaled.width, 137.25);
  assert.ok(Math.abs(scaled.height - scaled.width * ratio) < 1e-8);
  await page.click('#btnLock');
  await page.fill('#dimH', '60.125');
  await page.locator('#dimH').blur();
  assert.deepEqual(await download('stretched', false), {width:137.25, height:60.125});
  await page.waitForTimeout(700);
  await shot('stretched');
  const input = await page.evaluate(() => {
    const c = document.createElement('canvas');
    c.width = 640; c.height = 400;
    const g = c.getContext('2d');
    g.fillStyle = 'black';
    g.fillRect(20,80,240,21);
    g.fillRect(264,80,260,21);
    g.fillRect(20,330,550,21);
    return c.toDataURL().split(',')[1];
  });
  const drawn = await getTrace(() => page.setInputFiles('#fileInput', {
    name: '断笔测试.png', mimeType: 'image/png', buffer: Buffer.from(input, 'base64')
  }));
  assert.equal(drawn.paths.length, 2);
  await page.click('#statOpen');
  assert.equal(await page.getAttribute('#statOpen','aria-pressed'), 'true');
  await page.waitForTimeout(300);
  await shot('endpoints');
  for (const preset of ['fine','outline','color','line']) {
    const data = await getTrace(() => page.click('[data-preset="' + preset + '"]'));
    assert.ok(data.paths.length);
    assert.equal(await page.isEnabled('#param-colors-num'), preset === 'color');
    assert.equal(await page.isEnabled('#param-gap-num'), ['fine', 'line'].includes(preset));
    console.log(preset, data.paths.length, 'paths');
  }
  const tif = execFileSync(path.resolve('.venv/Scripts/python.exe'), ['-c',
    'from PIL import Image, ImageDraw; import io,sys; b=io.BytesIO(); a=Image.new("RGB",(400,300),"white"); ImageDraw.Draw(a).ellipse((50,30,290,270),outline="black",width=12); a.save(b,"TIFF"); sys.stdout.buffer.write(b.getvalue())']);
  const ring = await getTrace(() => page.setInputFiles('#fileInput', {
    name: '扫描件.tif', mimeType: 'application/octet-stream', buffer: tif
  }));
  assert.equal(ring.paths.length, 1);
  assert.ok(ring.paths[0].closed);
  assert.deepEqual(errors, []);
  console.log('Edge workflow passed');
}
(async () => {
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try { await test(browser); } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
