"""Issue reproducible online decisions and manage their leases and receipts."""
import json
from hashlib import blake2s

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import editions, events, live_sources, strategy


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS dispatch_receipt(
        seq INTEGER PRIMARY KEY, receipt TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
        segment TEXT NOT NULL, epoch INTEGER NOT NULL REFERENCES transition(epoch),
        at INTEGER NOT NULL, item TEXT, request_hash TEXT NOT NULL, result TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS traffic_lease(
        subject TEXT NOT NULL, family TEXT NOT NULL, scope TEXT NOT NULL,
        started INTEGER NOT NULL, expiry INTEGER NOT NULL,
        PRIMARY KEY(subject,family,started)
    )''')


def assignment_digest(request):
    return f"{request['scope']}:{strategy.assignment_key(request)}"


def evaluate(db, request, active, policy, *, sources=None, evidence=None, bucket=None):
    """Rank candidates for one request.

    Cutover reviews supply prefetched ``sources``/``evidence``/``bucket`` so hundreds
    of conditions can reuse the same live state instead of re-querying each candidate.
    """
    if sources is None:
        sources = {key: live_sources.view(db, request['scope'], key, request['at'], active['ttl'])
                   for key in active['entries']}
    if evidence is None:
        evidence = events.current(db, request['scope'], active['epoch'], request['at'])
    if bucket is None:
        digest = blake2s(assignment_digest(request).encode(), digest_size=8).digest()
        bucket = int.from_bytes(digest, 'big') % 10_000
    ranked = policy.select(active, request['input'], sources, evidence, bucket)
    return {'edition': active['edition'], 'epoch': active['epoch'], 'bucket': bucket,
            'selected': ranked[0]['key'] if ranked else None, 'results': ranked,
            'sources': {key: {k: v for k, v in state.items() if k != 'values'}
                        for key, state in sources.items()}}


def parse(data, policy):
    return {'receipt': editions.identifier(data['receipt'], 'receipt'),
            'scope': editions.identifier(data['scope'], 'scope'), 'at': editions.integer(data['at'], 'at'),
            'input': policy.context(data)}


def lease(db, request, assignment, current, policy):
    details = policy.lease(request, assignment, current)
    if details is None:
        return
    subject, family, lifetime = details
    started = request['at']
    conflicting = db.execute('''SELECT scope FROM traffic_lease WHERE subject=? AND family=?
        AND started<? AND expiry>? AND scope<>? LIMIT 1''',
        (subject, family, started + lifetime, started, request['scope'])).fetchone()
    if conflicting:
        raise ServiceError(409, 'leased_traffic', 'Another surface already holds this experiment family')
    db.execute('INSERT OR IGNORE INTO traffic_lease VALUES(?,?,?,?,?)',
               (subject, family, request['scope'], started, started+lifetime))

def run(db, data, policy):
    request = parse(data, policy)
    active = editions.active(db)
    if request['at'] < active['event_time']:
        raise ServiceError(409, 'request_before_head', 'The request predates the active edition')
    receipt = request['receipt']
    signature = payload_hash(request)
    previous = db.execute('SELECT * FROM dispatch_receipt WHERE receipt=?', (receipt,)).fetchone()
    if previous and previous['request_hash'] != signature:
        raise ServiceError(409, 'receipt_collision', 'Receipt identifier was already used')
    output = evaluate(db, request, active, policy)
    output['receipt'] = receipt
    if previous:
        if output != json.loads(previous['result']):
            raise ServiceError(409, 'receipt_invalidated', 'Live decision changed since this receipt was issued')
        return {**output, 'reused': True}
    lease(db, request, output, active, policy)
    db.execute('''INSERT INTO dispatch_receipt(receipt,scope,segment,epoch,at,item,request_hash,result)
        VALUES(?,?,?,?,?,?,?,?)''', (receipt, request['scope'], policy.segment(request['input']), active['epoch'],
                                    request['at'], output['selected'], signature, encode(output)))
    return {**output, 'reused': False}


def review(db, data):
    identifier = editions.identifier(data['receipt'], 'receipt')
    row = db.execute('SELECT * FROM dispatch_receipt WHERE receipt=?', (identifier,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    active = editions.active(db)
    return {'receipt': json.loads(row['result']), 'is_active_epoch': row['epoch'] == active['epoch']}


def changes_since_receipt(db, data):
    identifier = editions.identifier(data['receipt'], 'receipt')
    receipt = db.execute('SELECT * FROM dispatch_receipt WHERE receipt=?', (identifier,)).fetchone()
    if receipt is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    active = editions.active(db)
    at = editions.integer(data['at'], 'at', receipt['at'])
    result = json.loads(receipt['result'])
    old = result['sources']
    latest = {key: live_sources.view(db, receipt['scope'], key, at, active['ttl']) for key in active['entries']}
    changed = sorted(key for key in old.keys() | latest.keys()
                     if old.get(key) != {field: val for field, val in latest.get(key, {}).items() if field != 'values'})
    return {'repeatable_inputs': not changed and receipt['epoch'] == active['epoch'],
            'affected_candidates': changed, 'old_epoch': receipt['epoch'], 'current_epoch': active['epoch']}
