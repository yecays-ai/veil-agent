'use strict';

// Memory page actions the renderer may post (ticket 363 added versions, archive, lock and seen).
const MEMORY_POSTS = [
  '/api/memory/edit', '/api/memory/delete', '/api/memory/versions', '/api/memory/restore-version',
  '/api/memory/archive', '/api/memory/unarchive', '/api/memory/lock', '/api/memory/seen',
  '/api/memory/event/split', '/api/memory/event/move', '/api/work-checkpoint',
];

const BRAIN_VIEWS = ['brain-home', 'brain-health', 'brain-recall', 'brain-cognition', 'workspace-events'];
const CONFIG_VIEWS = ['diagnostics', 'instructions'];
const SNAPSHOT_VIEWS = ['context', ...BRAIN_VIEWS, ...CONFIG_VIEWS];
const EVENT_VIEWS = [
  'activity', 'context', 'mcp', 'memory', 'life', 'more', 'peter', 'bookkeeping', 'me', 'my-profile',
  ...BRAIN_VIEWS, ...CONFIG_VIEWS,
];
const SETTINGS_VIEWS = ['more', ...CONFIG_VIEWS];
const MAIN_ONLY = [];

const noQuery = (_params, keys) => keys.length === 0;
const onlyKeys = (...allowed) => (_params, keys) => keys.every(key => allowed.includes(key));
const optional = (params, key, pattern) => !params.has(key) || pattern.test(params.get(key));
const itemId = /^[A-Za-z0-9_-]{1,80}$/;

// Each path declares its query contract and where detached renderers may reach it.
const CHAT_GET = new Map([
  ['/api/events', [(p, keys) => {
    const order = keys.join(',');
    return /^[0-9]+$/.test(p.get('after')) && (
      order === 'after'
      || (order === 'after,compact' && p.get('compact') === '1')
      || (order === 'after,context' && ['none', 'voice'].includes(p.get('context')))
    );
  }, EVENT_VIEWS]],
  ['/api/health', [noQuery, MAIN_ONLY]],
  ['/api/life', [noQuery, ['life']]],
  ['/api/wallet', [noQuery, ['bookkeeping', 'me']]],
  ['/api/bookkeeping', [noQuery, ['bookkeeping', 'me']]],
  ['/api/stickers', [noQuery, MAIN_ONLY]],
  ['/api/windows-apps', [noQuery, SETTINGS_VIEWS]],
  ['/api/peter-page', [
    (params, keys) => noQuery(params, keys) || (keys.length === 1 && params.get('view') === 'cognition'),
    params => (params.has('view') ? BRAIN_VIEWS : ['peter', 'my-profile', ...BRAIN_VIEWS]),
  ]],
  ['/api/peter-page/versions', [noQuery, ['peter', 'my-profile', ...BRAIN_VIEWS]]],
  ['/api/pending-approvals', [noQuery, ['activity', ...CONFIG_VIEWS]]],
  ['/api/chat/together', [noQuery, ['life']]],
  ['/api/chat/search', [
    (p, keys) => onlyKeys('q', 'id', 'offset', 'day', 'favorites', 'favorite_owner', 'kind', 'sender')(p, keys)
      && optional(p, 'kind', /^(all|media|files|links|keepsakes)$/)
      && optional(p, 'sender', /^(user|assistant)$/),
    MAIN_ONLY,
  ]],
  ['/api/memory/events', [noQuery, ['memory', ...BRAIN_VIEWS]]],
  ['/api/memory/event', [
    (p, keys) => keys.length === 1 && keys[0] === 'id' && itemId.test(p.get('id') || ''),
    ['memory', ...BRAIN_VIEWS],
  ]],
  ['/api/config/overview', [noQuery, SETTINGS_VIEWS]],
  ['/api/budget/summary', [noQuery, [...SETTINGS_VIEWS, 'bookkeeping', 'me']]],
  ['/api/brain/overview', [noQuery, ['memory', ...BRAIN_VIEWS]]],
  ['/api/brain/consolidation', [
    (p, keys) => onlyKeys('limit', 'experience_page', 'experience_limit')(p, keys)
      && optional(p, 'limit', /^[0-9]{1,2}$/)
      && optional(p, 'experience_page', /^[0-9]{1,4}$/)
      && optional(p, 'experience_limit', /^[0-9]{1,3}$/),
    BRAIN_VIEWS,
  ]],
  ['/api/memory/library', [
    (p, keys) => (keys.length === 1 && keys[0] === 'id' && /^[A-Za-z0-9_-]{1,100}$/.test(p.get('id') || ''))
      || (onlyKeys('q', 'status', 'kind', 'source', 'sort', 'limit', 'offset')(p, keys)
        && (p.get('q') || '').length <= 200
        && optional(p, 'limit', /^[0-9]{1,3}$/)
        && optional(p, 'offset', /^[0-9]{1,6}$/)),
    ['memory', ...BRAIN_VIEWS],
  ]],
  ['/api/brain/growth', [onlyKeys('range', 'from_date', 'to_date'), BRAIN_VIEWS]],
  ['/api/brain/day-changes', [onlyKeys('date'), BRAIN_VIEWS]],
  ['/api/brain/growth-report', [onlyKeys('from_date', 'to_date', 'include_content', 'include_health', 'format'), BRAIN_VIEWS]],
  ['/api/brain/recall-turns', [onlyKeys('page', 'limit', 'date', 'purpose', 'model', 'status'), BRAIN_VIEWS]],
  ['/api/brain/recall-report', [onlyKeys('request_id'), BRAIN_VIEWS]],
  ['/api/brain/health', [
    (p, keys) => onlyKeys('from', 'to', 'format')(p, keys)
      && ['from', 'to'].every(key => optional(p, key, /^[0-9]{4}-[0-9]{2}-[0-9]{2}$|^$/))
      && optional(p, 'format', /^markdown$/),
    BRAIN_VIEWS,
  ]],
  ['/api/brain/health/export', [
    (p, keys) => onlyKeys('format')(p, keys)
      && (!p.has('format') || ['markdown', 'json'].includes(p.get('format'))),
    BRAIN_VIEWS,
  ]],
  ['/api/instructions', [noQuery, CONFIG_VIEWS]],
  ['/api/request-snapshots', [
    (p, keys) => keys.length <= 1 && onlyKeys('limit')(p, keys) && optional(p, 'limit', /^[0-9]{1,2}$/),
    SNAPSHOT_VIEWS,
  ]],
  ['/api/request-snapshot', [
    (p, keys) => keys.length === 1 && ['id', 'message_id'].includes(keys[0]) && itemId.test(p.get(keys[0]) || ''),
    SNAPSHOT_VIEWS,
  ]],
  ['/api/diagnostics/overview', [
    (p, keys) => noQuery(p, keys) || (keys.length === 1 && p.get('failures') === '1'),
    [...BRAIN_VIEWS, ...CONFIG_VIEWS],
  ]],
  ['/api/diagnostics/memory-review', [noQuery, ['diagnostics', 'brain-health']]],
  ['/api/diagnostics/issues', [
    (p, keys) => onlyKeys('hours', 'module', 'limit', 'failures')(p, keys)
      && p.getAll('failures').length <= 1
      && optional(p, 'failures', /^1$/)
      && optional(p, 'hours', /^[0-9]{1,3}$/)
      && optional(p, 'module', /^[a-z_]{1,24}$/)
      && optional(p, 'limit', /^[0-9]{1,3}$/),
    [...BRAIN_VIEWS, ...CONFIG_VIEWS],
  ]],
  ['/api/diagnostics/trace', [
    (p, keys) => keys.length === 1 && ['request_id', 'run_id', 'call_id'].includes(keys[0])
      && /^[A-Za-z0-9_:.+-]{1,120}$/.test(p.get(keys[0]) || ''),
    [...BRAIN_VIEWS, ...CONFIG_VIEWS],
  ]],
  ['/api/diagnostics/report', [
    (p, keys) => onlyKeys('scope', 'id', 'hours', 'failures')(p, keys)
      && (!p.has('failures') || (p.getAll('failures').length === 1 && p.get('failures') === '1'))
      && (p.get('scope') === 'overview'
        ? !p.has('id')
        : p.get('scope') === 'issue' && /^[A-Za-z0-9_.-]{1,120}$/.test(p.get('id') || ''))
      && optional(p, 'hours', /^[0-9]{1,3}$/),
    [...BRAIN_VIEWS, ...CONFIG_VIEWS],
  ]],
  ['/api/mcp', [
    (p, keys) => noQuery(p, keys) || (keys.length === 1 && keys[0] === 'retry' && p.get('retry') === '1'),
    p => (p.has('retry') ? ['mcp'] : ['mcp', ...CONFIG_VIEWS]),
  ]],
  ['/api/memory/read', [
    (p, keys) => keys.includes('id')
      && keys.length === new Set(keys).size
      && onlyKeys('id', 'offset', 'version')(p, keys)
      && /^[A-Za-z0-9_-]{1,100}$/.test(p.get('id') || '')
      && optional(p, 'offset', /^[0-9]{1,8}$/)
      && optional(p, 'version', /^[a-f0-9]{64}$/),
    ['memory', ...BRAIN_VIEWS],
  ]],
]);

const posts = (paths, views) => paths.map(route => [route, views]);

const CHAT_POST = new Map([
  ...posts([
    '/api/send', '/api/media', '/api/voice', '/api/voice/retry', '/api/approve', '/api/message/action',
    '/api/chat/translate', '/api/chat/together', '/api/stop', '/api/composing', '/api/request-reply',
    '/api/stickers', '/api/stickers/upload', '/api/voice-style',
  ], MAIN_ONLY),
  ...posts(['/api/activity', '/api/glance', '/api/quiet-hours'], ['activity']),
  ...posts(MEMORY_POSTS, ['memory', ...BRAIN_VIEWS]),
  ...posts(['/api/diagnostics/memory-review'], ['diagnostics', 'brain-health']),
  ...posts(['/api/models/use', '/api/models/fetch', '/api/windows-apps'], SETTINGS_VIEWS),
  ...posts(['/api/models', '/api/budget/category'], [...SETTINGS_VIEWS, 'bookkeeping', 'me']),
  ...posts(['/api/exit'], ['more']),
  ...posts(['/api/experience-memory'], ['memory', ...BRAIN_VIEWS, ...SETTINGS_VIEWS, 'bookkeeping', 'me']),
  ...posts(['/api/pending-approvals'], ['activity', ...CONFIG_VIEWS]),
  ...posts(['/api/instructions'], CONFIG_VIEWS),
  ...posts(['/api/mcp'], ['mcp', ...CONFIG_VIEWS]),
  ...posts(['/api/life'], ['life']),
  ...posts(['/api/wallet', '/api/bookkeeping'], ['bookkeeping', 'me']),
  ...posts(['/api/peter-page'], ['peter', 'my-profile', ...BRAIN_VIEWS]),
  ...posts(['/api/brain/health/scan', '/api/brain/health/settings', '/api/brain/layer-toggle', '/api/brain/consolidation/run'], BRAIN_VIEWS),
  ...posts(['/api/brain/consolidation/settings'], [...BRAIN_VIEWS, ...SETTINGS_VIEWS, 'bookkeeping', 'me']),
]);

function allowedChatRequest(pathname, method, detachedView, body) {
  const allChat = !detachedView || detachedView === 'chat';
  if (method === 'POST') {
    if (['peter', 'my-profile'].includes(detachedView) && pathname === '/api/message/action') {
      return ['relationship_state', 'block', 'remark', 'signature', 'pat_text', 'pat'].includes(body?.action);
    }
    const authorized = CHAT_POST.get(pathname);
    return Boolean(authorized && (allChat || authorized.includes(detachedView)));
  }
  if (method !== 'GET') return false;
  let url;
  try { url = new URL(pathname, 'http://127.0.0.1'); } catch { return false; }
  const route = CHAT_GET.get(url.pathname);
  if (!route || !route[0](url.searchParams, [...url.searchParams.keys()])) return false;
  if (detachedView && url.pathname === '/api/health') return false;
  if (allChat) return true;
  // A detached page uses canonical same-service routes; fragments or path aliases grant nothing.
  if (pathname !== url.pathname + url.search) return false;
  const views = typeof route[1] === 'function' ? route[1](url.searchParams) : route[1];
  return views.includes(detachedView);
}

module.exports = {
  MEMORY_POSTS,
  CHAT_GET,
  CHAT_POST,
  allowedChatRequest,
};
