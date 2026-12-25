'use strict';

const { createHash } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const desktopDir = __dirname;
const APP_DIR_NAME = 'VEIL-win32-x64';
const BACKUP_DIR_NAME = `.${APP_DIR_NAME}.bak`;
const REVISION_FILE = path.join('resources', 'veil-build-revision.txt');

function mirrorOption(name, fallback) {
  const snakeName = name.replace(/([a-z])([A-Z])/g, (_, a, b) => `${a}_${b}`).toLowerCase();
  const candidates = [
    process.env[`npm_config_electron_${name.toLowerCase()}`],
    process.env[`NPM_CONFIG_ELECTRON_${snakeName.toUpperCase()}`],
    process.env[`npm_config_electron_${snakeName}`],
    process.env[`npm_package_config_electron_${name}`],
    process.env[`npm_package_config_electron_${snakeName}`],
    process.env[`ELECTRON_${snakeName.toUpperCase()}`],
  ];
  return candidates.find(Boolean) || fallback;
}

function resolveElectronCache() {
  const electronVersion = require('electron/package.json').version;
  const artifactVersion = mirrorOption('customVersion', electronVersion).replace(/^v?/, 'v');
  const cacheRoot = path.join(
    process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'),
    'electron',
    'Cache',
  );
  const zipName = mirrorOption('customFilename', `electron-${artifactVersion}-win32-x64.zip`);
  const customDir = mirrorOption('customDir', artifactVersion).replace(
    '{{ version }}',
    artifactVersion.replace(/^v/, ''),
  );
  const downloadBase = mirrorOption('mirror', 'https://github.com/electron/electron/releases/download/');
  const downloadUrl = new URL(`${downloadBase}${customDir}/${zipName}`);
  downloadUrl.pathname = path.posix.dirname(downloadUrl.pathname);
  const cacheKey = createHash('sha256').update(downloadUrl.toString()).digest('hex');
  const cachedZipDir = path.join(cacheRoot, cacheKey);
  const cachedZipPath = path.join(cachedZipDir, zipName);
  return { electronVersion, cacheRoot, cachedZipDir, cachedZipPath };
}

function sleepSync(ms) {
  if (ms <= 0) return;
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

function isRetryableFsError(err) {
  return Boolean(err && (err.code === 'EPERM' || err.code === 'EBUSY' || err.code === 'EACCES'));
}

function renameWithRetry(src, dest, { attempts = 6, delayMs = 250, renameFn = fs.renameSync } = {}) {
  let lastErr;
  for (let i = 0; i < attempts; i++) {
    try {
      renameFn(src, dest);
      return;
    } catch (err) {
      lastErr = err;
      if (!isRetryableFsError(err) || i === attempts - 1) break;
      sleepSync(delayMs * (i + 1));
    }
  }
  throw lastErr;
}

function removeBestEffort(targetPath, { rmFn = fs.rmSync } = {}) {
  try {
    if (fs.existsSync(targetPath)) {
      rmFn(targetPath, { recursive: true, force: true, maxRetries: 3, retryDelay: 200 });
    }
    return true;
  } catch {
    return false;
  }
}

function validateBuiltBundle(appDir) {
  const exePath = path.join(appDir, 'VEIL.exe');
  const asarPath = path.join(appDir, 'resources', 'app.asar');
  if (!fs.existsSync(exePath)) {
    throw new Error(`Staged bundle is missing ${exePath}`);
  }
  if (!fs.existsSync(asarPath)) {
    throw new Error(`Staged bundle is missing ${asarPath}`);
  }
}

function buildStamp(appDir, revision, cachedZipPath) {
  const deps = fs.statSync(path.join(desktopDir, 'node_modules', '.package-lock.json'), { throwIfNoEntry: false });
  if (!revision || !deps || process.env.ELECTRON_OVERRIDE_DIST_PATH) return '';
  const archive = fs.readFileSync(path.join(appDir, 'resources', 'app.asar'));
  const hash = createHash('sha256').update(archive).digest('hex');
  return JSON.stringify([revision, process.version, cachedZipPath, deps.mtimeMs, hash]);
}

function recoverInterruptedSwap(distDir, { renameFn = fs.renameSync, rmFn = fs.rmSync, log = console } = {}) {
  const finalAppDir = path.join(distDir, APP_DIR_NAME);
  const backupAppDir = path.join(distDir, BACKUP_DIR_NAME);
  if (!fs.existsSync(backupAppDir)) return;
  if (fs.existsSync(finalAppDir)) {
    try {
      validateBuiltBundle(finalAppDir);
    } catch {
      validateBuiltBundle(backupAppDir);
      if (!removeBestEffort(finalAppDir, { rmFn })) {
        throw new Error(`Cannot remove incomplete desktop build; previous version remains at ${backupAppDir}`);
      }
    }
    if (fs.existsSync(finalAppDir)) {
      removeBestEffort(backupAppDir, { rmFn });
      return;
    }
  }
  log.log(`Recovering previous desktop version from ${backupAppDir}...`);
  renameWithRetry(backupAppDir, finalAppDir, { renameFn });
}

function moveStagedToFinal(stagedAppDir, finalAppDir, { renameFn = fs.renameSync } = {}) {
  if (process.env.VEIL_PACKAGE_SIMULATE_REPLACE_FAIL === '1') {
    const err = new Error('Simulated Windows directory replacement failure');
    err.code = 'EPERM';
    throw err;
  }
  // Staging and dist share the desktop directory. Never copy into the live
  // path: an interrupted copy would leave a partially installed app.
  renameWithRetry(stagedAppDir, finalAppDir, { renameFn });
}

function swapBuiltApp(stagingOutDir, distDir, hooks = {}) {
  const renameFn = hooks.renameFn || fs.renameSync;
  const rmFn = hooks.rmFn || fs.rmSync;
  const log = hooks.log || console;

  const stagedAppDir = path.join(stagingOutDir, APP_DIR_NAME);
  const finalAppDir = path.join(distDir, APP_DIR_NAME);
  const backupAppDir = path.join(distDir, BACKUP_DIR_NAME);

  validateBuiltBundle(stagedAppDir);
  fs.mkdirSync(distDir, { recursive: true });
  recoverInterruptedSwap(distDir, { renameFn, rmFn, log });

  let backupCreated = false;
  if (fs.existsSync(finalAppDir)) {
    if (fs.existsSync(backupAppDir)) {
      rmFn(backupAppDir, { recursive: true, force: true, maxRetries: 3, retryDelay: 200 });
    }
    try {
      renameWithRetry(finalAppDir, backupAppDir, { renameFn });
      backupCreated = true;
    } catch (err) {
      throw new Error(
        `Cannot replace ${finalAppDir} (${err.code || err.message}). Close VEIL or any program holding files in that folder and run the updater again; the previous version is untouched.`
      );
    }
  }

  let promoted = false;
  try {
    moveStagedToFinal(stagedAppDir, finalAppDir, { renameFn });
    promoted = true;
    validateBuiltBundle(finalAppDir);
  } catch (err) {
    if (backupCreated) {
      try {
        if (promoted && !removeBestEffort(finalAppDir, { rmFn })) {
          throw new Error('Cannot remove incomplete desktop build');
        }
        renameWithRetry(backupAppDir, finalAppDir, { renameFn });
      } catch {
        throw new Error(`Cannot restore the previous desktop build yet; it remains at ${backupAppDir}. Close programs holding that folder and retry.`);
      }
      throw new Error(`Failed to install new desktop build (${err.code || err.message}); previous working version was preserved.`);
    }
    throw err;
  }

  if (backupCreated) {
    removeBestEffort(backupAppDir, { rmFn });
  }
  removeBestEffort(stagingOutDir, { rmFn });
  return finalAppDir;
}

function frontendNpm(cwd, args, stdio = 'inherit') {
  const npm = process.env.npm_execpath;
  return npm
    ? spawnSync(process.execPath, [npm, ...args], {cwd, stdio})
    : spawnSync('npm', args, {cwd, stdio, shell: process.platform === 'win32'});
}

function frontendDependencies(cwd = path.join(desktopDir, 'bookkeeping'), verifyTree = false) {
  const stamp = path.join(cwd, 'node_modules', '.veil-lock-hash');
  const lock = createHash('sha256').update(fs.readFileSync(path.join(cwd, 'package-lock.json'))).digest('hex');
  const {dependencies, devDependencies} = JSON.parse(fs.readFileSync(path.join(cwd, 'package.json'), 'utf8'));
  const ready = fs.existsSync(stamp) && fs.readFileSync(stamp, 'utf8') === lock &&
    Object.keys({...dependencies, ...devDependencies}).every(name => fs.existsSync(path.join(cwd, 'node_modules', name, 'package.json'))) &&
    (!verifyTree || frontendNpm(cwd, ['ls', '--all', '--offline', '--silent'], 'ignore').status === 0);
  return { stamp, lock, ready };
}

function buildFrontend(project) {
  const cwd = path.join(desktopDir, project);
  const {stamp, lock, ready} = frontendDependencies(cwd, process.env.VEIL_OFFLINE === '1');
  const run = args => {
    const result = frontendNpm(cwd, args);
    if (result.status !== 0) throw new Error(project + ' build failed: ' + args.join(' '));
  };
  if (!ready) {
    if (process.env.VEIL_OFFLINE === '1') throw new Error(project + ' dependencies are missing or changed; offline packaging cannot install them.');
    run(['ci', '--no-audit', '--no-fund']);
    fs.writeFileSync(stamp, lock);
  }
  run(['run', 'build']);
}

function main() {
  if (process.argv.includes('--frontend-only')) { buildFrontend('bookkeeping'); return buildFrontend('ui'); }
  if (process.argv.includes('--check')) {
    const { cachedZipPath } = resolveElectronCache();
    if (!fs.existsSync(cachedZipPath)) {
      console.error('Electron package is not cached; offline packaging is unavailable.');
      process.exit(2);
    }
    if (!process.argv.includes('--skip-bookkeeping-check') && !frontendDependencies(undefined, true).ready) {
      console.error('Bookkeeping dependencies are missing or changed; offline packaging is unavailable.');
      process.exit(2);
    }
    if (!frontendDependencies(path.join(desktopDir, 'ui'), true).ready) {
      console.error('UI dependencies are missing or changed; offline packaging is unavailable.');
      process.exit(2);
    }
    console.log('Electron package cache is ready.');
    process.exit(0);
  }

  const distDir = path.join(desktopDir, 'dist');
  const buildDir = path.join(desktopDir, '.build');
  const stagingOutDir = path.join(buildDir, 'staging-out');

  recoverInterruptedSwap(distDir);
  const git = args => spawnSync('git', args, { cwd: desktopDir, encoding: 'utf8', windowsHide: true });
  const status = git(['status', '--porcelain', '--untracked-files=all', '--', '.']);
  const revision = status.status === 0 && !status.stdout.trim()
    ? git(['rev-list', '-1', 'HEAD', '--', '.']).stdout?.trim() : '';
  const { electronVersion, cacheRoot, cachedZipDir, cachedZipPath } = resolveElectronCache();
  if (revision && process.argv.includes('--if-stale') && process.env.DESKTOP_DEPS_CHANGED !== '1') {
    const installed = path.join(distDir, APP_DIR_NAME);
    try {
      validateBuiltBundle(installed);
      const stamp = buildStamp(installed, revision, cachedZipPath);
      if (['bookkeeping', 'ui'].every(project => fs.existsSync(path.join(desktopDir, project, 'dist/index.html'))) && stamp && fs.readFileSync(path.join(installed, REVISION_FILE), 'utf8').trim() === stamp) {
        console.log('Desktop app is already current.');
        return;
      }
    } catch {
      // Missing/incomplete bundle or no revision: package a fresh one.
    }
  }
  buildFrontend('bookkeeping');
  buildFrontend('ui');
  removeBestEffort(stagingOutDir);
  fs.mkdirSync(stagingOutDir, { recursive: true });

  const packager = path.join(desktopDir, 'node_modules', '@electron', 'packager', 'bin', 'electron-packager.mjs');
  // Plist 5.0.1 is patched; the Electron packaging libraries still import its old default export.
  const plist = require('node:url').pathToFileURL(require.resolve('plist')).href;
  const compat = 'data:text/javascript,' + encodeURIComponent('import * as plist from ' + JSON.stringify(plist) + '; export default plist;');
  const loader = 'data:text/javascript,' + encodeURIComponent(
    "import { registerHooks } from 'node:module'; registerHooks({resolve(name, context, next) {" +
    "return name === 'plist' && context.parentURL?.includes('/node_modules/@electron/')" +
    " ? {url: " + JSON.stringify(compat) + ", shortCircuit: true} : next(name, context); }});");
  const args = [
    '--import=' + loader,
    packager,
    '.',
    'VEIL',
    '--platform=win32',
    '--arch=x64',
    `--out=${stagingOutDir}`,
    '--no-tmpdir',
    '--overwrite',
    '--ignore=^/tests',
    '--ignore=^/(?:bookkeeping|ui)/(?!dist(?:/|$))',
    '--ignore=^/dist',
    '--ignore=^/README.md',
    '--ignore=^/.npm-cache',
    '--ignore=^/.build',
    '--ignore=^/test-output',
    `--download.cacheRoot=${cacheRoot}`,
  ];

  if (fs.existsSync(cachedZipPath)) {
    console.log(`Using cached Electron ${electronVersion} package.`);
    args.push(`--electron-zip-dir=${cachedZipDir}`);
  } else {
    if (process.env.VEIL_OFFLINE === '1') throw new Error('Electron package is not cached; offline packaging is unavailable.');
    console.log(`Electron ${electronVersion} is not cached yet; the first packaging run will download it.`);
  }

  const result = spawnSync(process.execPath, args, { cwd: desktopDir, stdio: 'inherit' });
  if (result.error) {
    console.error(result.error.message);
    process.exit(1);
  }
  if ((result.status ?? 1) !== 0) {
    process.exit(result.status ?? 1);
  }

  try {
    const staged = path.join(stagingOutDir, APP_DIR_NAME);
    const stamp = buildStamp(staged, revision, cachedZipPath);
    if (stamp) fs.writeFileSync(path.join(staged, REVISION_FILE), stamp + '\n');
    const finalPath = swapBuiltApp(stagingOutDir, distDir);
    console.log(`Desktop app updated at ${finalPath}`);
  } catch (err) {
    console.error(err.message);
    process.exit(1);
  }
}

if (require.main === module) {
  main();
}

module.exports = {
  APP_DIR_NAME,
  BACKUP_DIR_NAME,
  recoverInterruptedSwap,
  swapBuiltApp,
  validateBuiltBundle,
  frontendDependencies,
};
