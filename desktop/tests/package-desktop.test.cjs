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
  bookkeepingDependencies,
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

test('a failed promotion and rollback leave the complete backup for the next update', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-pkg-retry-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const staging = path.join(root, 'staging-out');
  const dist = path.join(root, 'dist');
  const final = path.join(dist, APP_DIR_NAME);
  const backup = path.join(dist, BACKUP_DIR_NAME);
  makeFakeBundle(final, 'old');
  makeFakeBundle(path.join(staging, APP_DIR_NAME), 'new');

  assert.throws(() => swapBuiltApp(staging, dist, {
    renameFn(src, dest) {
      if (dest === final) throw Object.assign(new Error('rename failed'), { code: 'EXDEV' });
      fs.renameSync(src, dest);
    },
  }), /previous desktop build yet/);
  assert.equal(fs.existsSync(final), false);
  assert.equal(fs.readFileSync(path.join(backup, 'resources', 'app.asar'), 'utf8'), 'asar-old');
  recoverInterruptedSwap(dist, { log: { log() {} } });
  assert.equal(fs.readFileSync(path.join(final, 'VEIL.exe'), 'utf8'), 'exe-old');
});

test('recoverInterruptedSwap restores old version when previous swap crashed mid-way', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-pkg-recover-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));

  const distDir = path.join(root, 'dist');
  makeFakeBundle(path.join(distDir, BACKUP_DIR_NAME), 'old-v1');
  const incomplete = path.join(distDir, APP_DIR_NAME);
  fs.mkdirSync(incomplete);
  fs.writeFileSync(path.join(incomplete, 'VEIL.exe'), 'partial-exe');

  recoverInterruptedSwap(distDir, { log: { log() {} } });
  assert.equal(fs.readFileSync(path.join(distDir, APP_DIR_NAME, 'VEIL.exe'), 'utf8'), 'exe-old-v1');
  assert.equal(fs.existsSync(path.join(distDir, BACKUP_DIR_NAME)), false);
});

test('offline bookkeeping preflight requires a matching lock stamp and installed direct dependencies', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-bookkeeping-deps-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  fs.writeFileSync(path.join(root, 'package-lock.json'), '{}');
  fs.writeFileSync(path.join(root, 'package.json'), JSON.stringify({dependencies:{vite:'1'},devDependencies:{typescript:'1'}}));
  const {stamp,lock,ready} = bookkeepingDependencies(root);
  assert.equal(ready,false);
  for(const name of ['vite','typescript']) {
    const dir=path.join(root,'node_modules',name);
    fs.mkdirSync(dir,{recursive:true});
    fs.writeFileSync(path.join(dir,'package.json'),'{}');
  }
  fs.writeFileSync(stamp,lock);
  assert.equal(bookkeepingDependencies(root).ready,true);
  fs.unlinkSync(path.join(root,'node_modules','vite','package.json'));
  assert.equal(bookkeepingDependencies(root).ready,false);
  fs.writeFileSync(path.join(root,'node_modules','vite','package.json'),'{}');
  fs.writeFileSync(path.join(root,'package-lock.json'),'{"changed":true}');
  assert.equal(bookkeepingDependencies(root).ready,false);
});

test('offline bookkeeping preflight rejects a missing required transitive dependency', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'veil-bookkeeping-tree-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  const pkg = (dir, name, dependencies = {}) => {
    fs.mkdirSync(dir, {recursive: true});
    fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({name, version: '1.0.0', dependencies}));
  };
  pkg(root, 'fixture', {parent:'1.0.0'});
  fs.writeFileSync(path.join(root, 'package-lock.json'), '{}');
  pkg(path.join(root, 'node_modules', 'parent'), 'parent', {child:'1.0.0'});
  const {stamp, lock} = bookkeepingDependencies(root);
  fs.writeFileSync(stamp, lock);
  assert.equal(bookkeepingDependencies(root).ready, true);
  assert.equal(bookkeepingDependencies(root, true).ready, false);
  pkg(path.join(root, 'node_modules', 'child'), 'child');
  assert.equal(bookkeepingDependencies(root, true).ready, true);
});
