'use strict';
const { execFileSync } = require('node:child_process');
const { mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const path = require('node:path');
const electron = require('electron');

// Chromium keeps the profile open until Electron exits, including on test failure.
const temp = mkdtempSync(path.join(tmpdir(), 'veil-windows-'));
try {
  for (const suite of ['react-smoke', 'react-chat-flows', 'react-chat-pet', 'react-phone-appearance']) {
    execFileSync(electron, [path.join(__dirname, suite + '.cjs')], {
      stdio: 'inherit', env: { ...process.env, TEMP: temp, TMP: temp },
    });
  }
} finally {
  rmSync(temp, { recursive: true, force: true, maxRetries: 3 });
}
