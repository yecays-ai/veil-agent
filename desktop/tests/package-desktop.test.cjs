'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  APP_DIR_NAME,
  BACKUP_DIR_NAME,
  recoverInterruptedSwap,
  swapBuiltApp,
} = require('../package-desktop.cjs');

function makeFakeBundle(appDir, versionMarker) {
  fs.mkdirSync(path.join(appDir, 'resources'), { recursive: true });
  fs.writeFileSync(path.join(appDir, 'VEIL.exe'), `exe-${versionMarker}`);
  fs.writeFileSync(path.join(appDir, 'resources', 'app.asar'), `asar-${versionMarker}`);
}

test('package-desktop stages outside dist and uses --no-tmpdir', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'package-desktop.cjs'), 'utf8');
  assert.doesNotMatch(src, /'--out=dist'/);
  assert.doesNotMatch(src, /'--tmpdir=\.build'/);
  assert.match(src, /'--no-tmpdir'/);
  assert.match(src, /staging-out/);
});

test('swapBuiltApp replaces existing app and removes staging & backup', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-pkg-swap-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));

  const stagingOut = path.join(root, 'staging-out');
  const distDir = path.join(root, 'dist');
  makeFakeBundle(path.join(distDir, APP_DIR_NAME), 'old-v1');
  makeFakeBundle(path.join(stagingOut, APP_DIR_NAME), 'new-v2');

  const result = swapBuiltApp(stagingOut, distDir, { log: { log() {} } });
  assert.equal(result, path.join(distDir, APP_DIR_NAME));
  assert.equal(fs.readFileSync(path.join(distDir, APP_DIR_NAME, 'VEIL.exe'), 'utf8'), 'exe-new-v2');
  assert.equal(fs.existsSync(path.join(distDir, BACKUP_DIR_NAME)), false);
  assert.equal(fs.existsSync(stagingOut), false);
});

test('swapBuiltApp keeps old app intact if old dir cannot be moved', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-pkg-lock-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));

  const stagingOut = path.join(root, 'staging-out');
  const distDir = path.join(root, 'dist');
  makeFakeBundle(path.join(distDir, APP_DIR_NAME), 'old-v1');
  makeFakeBundle(path.join(stagingOut, APP_DIR_NAME), 'new-v2');

  assert.throws(
    () => swapBuiltApp(stagingOut, distDir, {
      renameFn: () => {
        const err = new Error('locked');
        err.code = 'EPERM';
        throw err;
      },
      log: { log() {} },
    }),
    /previous version is untouched/i,
  );
  assert.equal(fs.readFileSync(path.join(distDir, APP_DIR_NAME, 'VEIL.exe'), 'utf8'), 'exe-old-v1');
});

test('swapBuiltApp rolls back backup if moving staged build fails, and next update succeeds', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-pkg-rollback-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));

  const stagingOut = path.join(root, 'staging-out');
  const distDir = path.join(root, 'dist');
  makeFakeBundle(path.join(distDir, APP_DIR_NAME), 'old-v1');
  makeFakeBundle(path.join(stagingOut, APP_DIR_NAME), 'new-v2');

  process.env.VEIL_PACKAGE_SIMULATE_REPLACE_FAIL = '1';
  try {
    assert.throws(
      () => swapBuiltApp(stagingOut, distDir, { log: { log() {} } }),
      /previous working version was preserved/i,
    );
  } finally {
    delete process.env.VEIL_PACKAGE_SIMULATE_REPLACE_FAIL;
  }

  assert.equal(fs.readFileSync(path.join(distDir, APP_DIR_NAME, 'VEIL.exe'), 'utf8'), 'exe-old-v1');
  assert.equal(fs.existsSync(path.join(distDir, BACKUP_DIR_NAME)), false);

  // Retry succeeds cleanly
  swapBuiltApp(stagingOut, distDir, { log: { log() {} } });
  assert.equal(fs.readFileSync(path.join(distDir, APP_DIR_NAME, 'VEIL.exe'), 'utf8'), 'exe-new-v2');
});

test('recoverInterruptedSwap restores old version when previous swap crashed mid-way', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-pkg-recover-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));

  const distDir = path.join(root, 'dist');
  makeFakeBundle(path.join(distDir, BACKUP_DIR_NAME), 'old-v1');

  recoverInterruptedSwap(distDir, { log: { log() {} } });
  assert.equal(fs.readFileSync(path.join(distDir, APP_DIR_NAME, 'VEIL.exe'), 'utf8'), 'exe-old-v1');
  assert.equal(fs.existsSync(path.join(distDir, BACKUP_DIR_NAME)), false);
});
