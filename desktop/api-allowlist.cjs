'use strict';

const BRAIN = ['brain-home', 'brain-health', 'brain-recall', 'brain-cognition', 'workspace-events'];
const MEMORY = ['memory', ...BRAIN];
const PROFILE = ['peter', 'my-profile'];
const CONFIG = ['diagnostics', 'instructions'];
const DIAGNOSTICS = [...CONFIG, ...BRAIN];
const LEDGER = ['bookkeeping', 'me'];
const SETTINGS = ['more', ...CONFIG];
const BUDGET = [...SETTINGS, ...LEDGER];
const routes = (views, paths) => paths.map(path => [`/api/${path}`, views]);

const READ = new Map([
  ...routes(['activity', 'context', 'mcp', 'life', 'more', ...PROFILE, ...MEMORY, ...CONFIG, ...LEDGER], ['events']),
  ...routes(['life'], ['life']),
  ...routes(LEDGER, ['wallet', 'bookkeeping']),
  ...routes(['activity', ...CONFIG], ['pending-approvals']),
  ...routes(['life', ...PROFILE], ['chat/together']),
  ...routes(MEMORY, ['memory/events', 'memory/event', 'memory/library', 'memory/read', 'brain/overview', 'brain/health/archive']),
  ...routes(BRAIN, ['brain/growth', 'brain/day-changes', 'brain/growth-report', 'brain/recall-turns', 'brain/recall-report', 'brain/health', 'brain/health/export']),
  ...routes(DIAGNOSTICS, ['diagnostics/overview', 'diagnostics/trace', 'diagnostics/report']),
  ...routes(['context', ...DIAGNOSTICS], ['request-snapshot', 'request-snapshots']),
  ...routes(SETTINGS, ['config/overview']),
  ...routes(BUDGET, ['budget/summary']),
  ...routes(CONFIG, ['instructions']),
]);

const WRITE = new Map([
  ...routes(['activity'], ['activity', 'glance', 'quiet-hours']),
  ...routes(['activity', ...CONFIG], ['pending-approvals']),
  ...routes(CONFIG, ['instructions']),
  ...routes(['mcp', ...CONFIG], ['mcp']),
  ...routes(SETTINGS, ['models/use', 'models/fetch']),
  ...routes(BUDGET, ['models', 'budget/category']),
  ...routes(['more'], ['exit']),
  ...routes(['life'], ['life', 'chat/together']),
  ...routes(LEDGER, ['wallet', 'bookkeeping']),
  ...routes(MEMORY, ['brain/health/archive', 'memory/edit', 'memory/delete', 'memory/versions', 'memory/restore-version',
    'memory/archive', 'memory/unarchive', 'memory/lock', 'memory/seen', 'memory/event/split', 'memory/event/move', 'work-checkpoint']),
  ...routes(BRAIN, ['brain/health/scan', 'brain/health/settings', 'brain/layer-toggle', 'brain/consolidation/run', 'brain/consolidation/settings']),
]);

function allowedDetachedRequest(view, { pathname, searchParams }, body) {
  if (!view || view === 'chat') return true;
  if (pathname === '/api/character-page' || pathname === '/api/peter-page') {
    if (!body && searchParams.has('view')) return BRAIN.includes(view);
    return PROFILE.includes(view) || BRAIN.includes(view);
  }
  if (body && pathname === '/api/message/action') {
    return PROFILE.includes(view) && ['relationship_state', 'block', 'remark', 'signature', 'pat_text', 'pat'].includes(body.action);
  }
  if (!body && pathname === '/api/chat/search') {
    return view === 'memory' && searchParams.has('id') && [...searchParams.keys()].every(k => k === 'id' || k === 'offset');
  }
  if (!body && pathname === '/api/mcp') return view === 'mcp' || (!searchParams.has('retry') && CONFIG.includes(view));
  return (body ? WRITE : READ).get(pathname)?.includes(view) ?? false;
}

module.exports = { allowedDetachedRequest };
