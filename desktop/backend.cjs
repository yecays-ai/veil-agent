'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const { spawn } = require('node:child_process');

function pythonPath(root) {
  return process.env.VEIL_PYTHON || path.join(root, '.venv/Scripts/python.exe');
}

async function hasPackageLayout(root) {
  try {
    await Promise.all([
      path.join(root, 'veil', 'server', 'web_launcher.py'),
      path.join(root, 'veil', 'server', 'web_agent.py'),
    ].map(file => fs.access(file)));
    return true;
  } catch { return false; }
}

async function hasLegacyLayout(root) {
  try {
    await Promise.all(['web_launcher.py', 'web_agent.py'].map(file => fs.access(path.join(root, file))));
    return true;
  } catch { return false; }
}

async function validRoot(root) {
  if (typeof root !== 'string' || !path.isAbsolute(root)) return false;
  try {
    await fs.access(pythonPath(root));
    return (await hasPackageLayout(root)) || (await hasLegacyLayout(root));
  } catch { return false; }
}

const roleIdValid = value => typeof value === 'string' && /^[a-z0-9][a-z0-9_-]*$/.test(value);
const endpointFile = root => path.join(process.env.VEIL_AGENT_DATA || path.join(root, 'data'), 'web_service.json');

async function availableRoles(root) {
  const folder = path.join(root, 'characters');
  const roles = [];
  for (const entry of await fs.readdir(folder, { withFileTypes: true }).catch(() => [])) {
    if (!entry.isDirectory() || !roleIdValid(entry.name)) continue;
    if (await fs.stat(path.join(folder, entry.name, 'character.toml')).then(s => s.isFile()).catch(() => false)) roles.push(entry.name);
  }
  return roles.sort();
}

async function readEndpoint(root, { requireReady = true } = {}) {
  try {
    const value = JSON.parse(await fs.readFile(endpointFile(root), 'utf8'));
    if (!Number.isInteger(value.port) || value.port < 1 || value.port > 65535 ||
        typeof value.token !== 'string' || !/^[A-Za-z0-9_-]{16,256}$/.test(value.token)) return null;
    const origin = `http://127.0.0.1:${value.port}`;
    const response = await fetch(`${origin}/api/health`, {
      headers: { 'X-Token': value.token }, signal: AbortSignal.timeout(1500), redirect: 'error'
    });
    if (!response.ok) return null;
    const state = await response.json();
    if (state.stopped !== false || (requireReady && (state.ready !== true || state.stopping))) return null;
    return { url: `${origin}/?t=${encodeURIComponent(value.token)}`, origin, name: state.name, character_name: state.character_name || state.name, user_name: state.user_name, ready: state.ready, stopping: state.stopping, role_id: state.role_id || (state.ready !== true ? value.role_id : null) };
  } catch { return null; }
}

async function launchArgs(root, roleId) {
  if (roleId != null && !roleIdValid(roleId)) throw new Error('角色编号无效。');
  const args = (await hasPackageLayout(root))
    ? ['-m', 'veil.server.web_launcher', '--no-browser']
    : [path.join(root, 'web_launcher.py'), '--no-browser'];
  return roleId == null ? args : [...args, '--character', roleId];
}

async function launch(root, roleId) {
  const args = await launchArgs(root, roleId);
  return new Promise((resolve, reject) => {
    const child = spawn(pythonPath(root), args, {
        cwd: root, windowsHide: true, stdio: 'ignore', shell: false,
        env: { ...process.env, PYTHONUTF8: '1' }
      });
    child.once('error', reject);
    child.once('exit', code => code === 0 ? resolve() : reject(new Error('Agent 启动失败，请先确认原网页聊天可正常启动。')));
  });
}

async function connect(root, launcher = launch, roleId) {
  if (roleId != null && !roleIdValid(roleId)) throw new Error('角色编号无效。');
  if (!await validRoot(root)) throw new Error('请选择已经完成 setup.bat 安装的 VEIL Agent 文件夹。');
  let endpoint = await readEndpoint(root, { requireReady: false });
  if (endpoint?.stopping) throw new Error('当前角色仍在退出，请稍后重新打开聊天。');
  if (endpoint?.ready !== true) {
    if (process.env.VEIL_AGENT_DATA) {
      // An acceptance window must never fall back to a normal Agent with production data.
      throw new Error('验收实例的后端未运行；不会启动普通 Agent。');
    }
    await launcher(root, roleId);
    endpoint = await readEndpoint(root);
  }
  if (!endpoint) throw new Error('Agent 尚未就绪，请稍后重试。');
  if (roleId != null && endpoint.role_id !== roleId) throw new Error('电脑正在运行另一个角色，请从托盘明确切换角色。');
  return endpoint;
}

async function waitForEndpointRemoval(root, endpoint, timeoutMs = 30000) {
  const token = new URL(endpoint.url).searchParams.get('t');
  const deadline = Date.now() + timeoutMs;
  do {
    try {
      const saved = JSON.parse(await fs.readFile(endpointFile(root), 'utf8'));
      if (saved.token !== token) return;
    } catch (error) {
      if (error.code === 'ENOENT') return;
    }
    await new Promise(resolve => setTimeout(resolve, 200));
  } while (Date.now() < deadline);
  throw new Error('当前角色仍在退出，未启动其他角色。请稍后再试。');
}

module.exports = { validRoot, readEndpoint, connect, launchArgs, availableRoles, waitForEndpointRemoval };
