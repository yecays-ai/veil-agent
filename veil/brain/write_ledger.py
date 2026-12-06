"""Repair the durable local write-claim ledger when a role is opened (G1 S1).

A claim is made durable before the request can reach the store.  A claim with no submitted
event therefore proves that no request was sent and may be discarded after a restart.  A
submitted claim is treated as unknown unless Brain's own committed write journal proves its
body was stored; unknown results are intentionally never replayed.
"""
from veil.brain.storage import brain_writer


def reconcile(memory):
    rows = memory.store.read(memory.write_reconciliation)
    submitted = {row.get('operation_id') for row in rows if row.get('status') == 'submitted'}
    pending = {row['operation_id']: row for row in memory.pending_writes
               if row.get('submitted', True) or row['operation_id'] in submitted}
    for row in rows:
        operation_id = row.get('operation_id')
        if row.get('status') == 'submitted' and isinstance(row.get('fingerprint'), str):
            pending[operation_id] = {'operation_id': operation_id,
                                     'fingerprint': row['fingerprint'], 'submitted': True,
                                     'tool': row.get('tool'),
                                     'body_sha256': row.get('body_sha256'),
                                     'time': row.get('time')}
        elif row.get('status') in {'confirmed', 'not_submitted'}:
            pending.pop(operation_id, None)
    db_path = getattr(getattr(memory, 'brain_authority', None), 'db_path', None)
    verified = []
    for operation_id, row in list(pending.items()):
        if db_path is None or not brain_writer.committed_write_claim(db_path, row):
            continue
        try:
            memory.finish_write(operation_id, 'confirmed')
        except Exception:
            continue  # Cannot record the proof now (for example a frozen store): stay fail-closed.
        pending.pop(operation_id, None)
        verified.append(operation_id)
    memory.pending_writes = list(pending.values())
    # Remove the old embedded guard once.  Future state snapshots stay bounded; the
    # append-only operation ledger is its sole durable home.
    if 'pending_writes' in memory.state:
        memory.state.pop('pending_writes', None)
        memory.persist()
    if verified and not memory.pending_writes and getattr(memory, 'runtime_monitor', None) is not None:
        # Only a proof for the original claim clears the fault state; another write's later
        # success can never wash an unknown operation away.
        try:
            memory.runtime_monitor.observe_memory({'code': 'memory_operation_verified'})
        except Exception:
            pass
