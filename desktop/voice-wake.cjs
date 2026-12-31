'use strict';

const path = require('node:path');
const defaultFs = require('node:fs/promises');
const { randomUUID: defaultRandomUUID } = require('node:crypto');
const { spawn: defaultSpawn } = require('node:child_process');
const { createInterface: defaultCreateInterface } = require('node:readline');

function createVoiceWake({
  getEndpoint,
  getAgentRoot,
  getCharacterName,
  isQuitting,
  runtimeDataPath,
  endpointRequest,
  onStateChange,
  dialog: injectedDialog = null,
  fs = defaultFs,
  spawn = defaultSpawn,
  createInterface = defaultCreateInterface,
  randomUUID = defaultRandomUUID,
  env = process.env,
}) {
  let child = null;
  let stopping = false;
  let pending = false;
  let status = '语音唤醒已关闭';

  const getDialog = () => injectedDialog || require('electron').dialog;
  const isActive = candidate => child === candidate && !stopping && !isQuitting();

  function stop() {
    const active = child;
    if (!active) return;
    stopping = true;
    active.stdin.end();
    active.kill();
    status = '语音唤醒已关闭';
    onStateChange();
  }

  async function sendWakeVoice(activeChild, event, listeningText) {
    if (!isActive(activeChild)) return;
    const clientId = 'voice-wake-' + randomUUID();
    const endpoint = getEndpoint();
    if (!endpoint) return;
    const abortedBeforeSend = () => {
      // Explicit stop, app quit, or child exit must never replay a cancelled voice turn.
      if (!isActive(activeChild)) return true;
      // If the backend reconnected/switched mid-upload, never send to the new session and surface the interruption.
      if (getEndpoint() !== endpoint) {
        status = '连接已断开，上次语音未发送';
        return true;
      }
      return false;
    };
    try {
      await endpointRequest('/api/composing', 'POST', { composing: true, client_id: clientId }, true);
      if (abortedBeforeSend()) return;
      const uploaded = await endpointRequest('/api/voice', 'POST', {
        mime: 'audio/wav',
        data: event.data,
        name: 'voice-wake.wav',
        duration: event.duration,
        send_first: true,
      }, true, endpoint);
      if (abortedBeforeSend()) {
        await endpointRequest('/api/message/action', 'POST', {
          action: 'delete', media_id: uploaded.media.id,
        }, false, endpoint).catch(() => {
          status = '上次语音未发送，未能确认草稿已清理';
        });
        return;
      }
      const result = await endpointRequest('/api/send', 'POST', {
        text: '[voice message]',
        request_id: 'voice-send-' + uploaded.media.id,
        media: { id: uploaded.media.id },
      }, true);
      if (isActive(activeChild)) {
        status = result.delivery_rejected ? '语音消息被拒收' : listeningText + '（上次已提交，结果见聊天）';
      }
    } catch {
      if (isActive(activeChild)) status = '语音发送结果未确认，请先查看聊天记录';
    } finally {
      if (getEndpoint() === endpoint) {
        await endpointRequest('/api/composing', 'POST', { composing: false, client_id: clientId }, true).catch(() => {});
      }
      onStateChange();
    }
  }

  async function start(mode) {
    const endpoint = getEndpoint();
    if (pending || child || isQuitting() || !endpoint || env.VEIL_AGENT_DATA) return;
    pending = true;
    onStateChange();
    try {
      const dialog = getDialog();
      const root = getAgentRoot();
      const profile = path.join(runtimeDataPath, 'voice-wake-profile.json');
      const python = path.join(root, '.deps', 'voice-wake', 'Scripts', 'python.exe');
      try {
        await fs.access(python);
      } catch {
        dialog.showErrorBox('语音唤醒', '请在 VEIL 根目录用 Python 3.12 或更高版本安装，例如 py -3.12 scripts\\setup_voice_wake.py');
        return;
      }
      if (mode === 'listen') {
        try {
          await fs.access(profile);
        } catch {
          dialog.showErrorBox('语音唤醒', '请先从托盘录入你的声纹。');
          return;
        }
      } else {
        const answer = await dialog.showMessageBox({
          type: 'info',
          buttons: ['开始录入', '取消'],
          cancelId: 1,
          title: '录入声纹',
          message: '使用电脑默认麦克风。录入状态显示 0/3 后，分别说三句 3–5 秒的自然语句，句间停顿。',
          detail: '录入只保存本地声纹向量，不保存音频。录入中可以通过托盘停止。',
        });
        if (answer.response !== 0) return;
      }
      if (isQuitting() || getEndpoint() !== endpoint) return;

      const name = getCharacterName();
      const spawned = spawn(
        python,
        ['-m', 'veil.server.voice_wake', mode, '--name', name, '--root', root, '--profile', profile, '--parent-pipe'],
        { cwd: root, windowsHide: true, stdio: ['pipe', 'pipe', 'ignore'], env: { ...env, PYTHONUTF8: '1' } },
      );
      child = spawned;
      stopping = false;
      spawned.stdin.on('error', () => {});
      status = '语音唤醒启动中';
      let enrolled = false;
      let sendTail = Promise.resolve();
      const listeningText = '监听中 · Hey ' + name;
      const lines = createInterface({ input: spawned.stdout });
      lines.on('line', line => {
        if (!isActive(spawned)) return;
        let event;
        try { event = JSON.parse(line); } catch { return; }
        if (event.kind === 'status') status = String(event.text);
        if (event.kind === 'enrolled' && mode === 'enroll') {
          enrolled = true;
          status = '声纹已录入，点击开启';
          void dialog.showMessageBox({ type: 'info', title: '语音唤醒', message: status });
        }
        if (event.kind === 'error') dialog.showErrorBox('语音唤醒', String(event.text));
        if (event.kind === 'voice' && mode === 'listen' && typeof event.data === 'string' && event.data) {
          status = '已唤醒，正在发送语音';
          sendTail = sendTail.then(() => sendWakeVoice(spawned, event, listeningText));
        }
        onStateChange();
      });
      const finished = () => {
        if (child === spawned) {
          child = null;
          stopping = false;
          status = enrolled ? '声纹已录入，点击开启' : '语音唤醒已关闭';
          onStateChange();
        }
      };
      spawned.once('error', () => {
        dialog.showErrorBox('语音唤醒', '启动失败。');
        finished();
      });
      spawned.once('exit', finished);
    } finally {
      pending = false;
      onStateChange();
    }
  }

  async function forget() {
    if (pending || child || isQuitting()) return;
    pending = true;
    onStateChange();
    try {
      const dialog = getDialog();
      const reply = await dialog.showMessageBox({
        type: 'question',
        title: '删除声纹',
        message: '删除本机唤醒声纹？',
        buttons: ['删除', '取消'],
        cancelId: 1,
        defaultId: 1,
      });
      if (reply.response !== 0 || isQuitting()) return;
      try {
        await fs.rm(path.join(runtimeDataPath, 'voice-wake-profile.json'), { force: true });
      } catch {
        dialog.showErrorBox('语音唤醒', '声纹删除失败。');
        return;
      }
      status = '声纹已删除';
    } finally {
      pending = false;
      onStateChange();
    }
  }

  return {
    start,
    stop,
    forget,
    getState: () => ({
      status,
      running: Boolean(child),
      pending,
      disabled: Boolean(env.VEIL_AGENT_DATA),
    }),
  };
}

module.exports = { createVoiceWake };
