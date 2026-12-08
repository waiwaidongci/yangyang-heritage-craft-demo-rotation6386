"""Cutover review: compare the active rotation against a staged edition before promotion.

A review replays the same party conditions under the active (old) edition and the
candidate (new) edition, records one immutable evidence row per condition, and only
allows the new edition to go live when the evidence covers enough distinct streets
without an unproven stall stealing the regular exposure of a mature candidate.

Retries of the same review run never create a second set of evidence: the stored run
and its rows are returned unchanged. A failed promotion leaves the old edition active,
so previously issued receipts keep their original number and edition and remain
queryable through the ordinary receipt actions.
"""
import json
from hashlib import blake2s

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import dispatch, editions, events, live_sources
from .editions import identifier, integer


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS cutover_review(
        run TEXT PRIMARY KEY, edition INTEGER NOT NULL REFERENCES edition(number),
        epoch INTEGER NOT NULL REFERENCES transition(epoch), reviewed_at INTEGER NOT NULL,
        source_hash TEXT NOT NULL, passed INTEGER NOT NULL CHECK(passed IN (0,1)),
        conditions INTEGER NOT NULL, coverage INTEGER NOT NULL, unsafe INTEGER NOT NULL,
        result TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS cutover_evidence(
        run TEXT NOT NULL REFERENCES cutover_review(run), position INTEGER NOT NULL,
        receipt TEXT NOT NULL, scope TEXT NOT NULL, coverage_key TEXT NOT NULL,
        source_hash TEXT NOT NULL, comparison TEXT NOT NULL,
        PRIMARY KEY(run, position), UNIQUE(run, receipt)
    )''')


def _bucket(request):
    digest = blake2s(dispatch.assignment_digest(request).encode(), digest_size=8).digest()
    return int.from_bytes(digest, 'big') % 10_000


def _parse_conditions(data, policy):
    raw = data.get('conditions')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 200:
        raise ValueError('conditions must contain 1–200 review groups')
    parsed, receipts = [], set()
    for position, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError('Each condition must be an object')
        receipt = identifier(item['receipt'], 'receipt')
        if receipt in receipts:
            raise ValueError('Review receipts must be unique within a run')
        receipts.add(receipt)
        parsed.append({'position': position, 'receipt': receipt,
                       'scope': identifier(item['scope'], 'scope'),
                       'at': integer(item['at'], 'at'), 'input': policy.context(item)})
    return parsed


def _prefetch(db, conditions, old, new, reviewed_at):
    """Load every distinct live view and feedback sample once, so 200 conditions stay cheap.

    Live inputs are evaluated at each condition's own time, while maturity reflects the
    feedback already collected when the review runs (``reviewed_at``).
    """
    scopes = {condition['scope'] for condition in conditions}
    view_times = {(condition['scope'], condition['at']) for condition in conditions}
    cache = {}

    def view(scope, key, at, ttl):
        mark = (scope, key, at)
        if mark not in cache:
            cache[mark] = live_sources.view(db, scope, key, at, ttl)
        return cache[mark]

    views = {}
    for scope, at in view_times:
        for edition in (old, new):
            views[(scope, at, edition['edition'])] = {
                key: view(scope, key, at, edition['ttl']) for key in edition['entries']}
    history = {scope: events.current(db, scope, old['epoch'],
                                     max(at for scope_name, at in view_times if scope_name == scope))
               for scope in scopes}
    maturity = {scope: events.maturity(db, scope, reviewed_at) for scope in scopes}
    return views, history, maturity


def compare(policy, request, old, new, views, history, matured):
    """Explain how one party's continuation moves between the two editions."""
    bucket = _bucket(request)
    new_active = {**new, 'epoch': old['epoch']}
    old_sources = views[(request['scope'], request['at'], old['edition'])]
    new_sources = views[(request['scope'], request['at'], new['edition'])]
    old_eval = dispatch.evaluate(db=None, request=request, active=old, policy=policy,
                                 sources=old_sources,
                                 evidence=history[request['scope']], bucket=bucket)
    new_eval = dispatch.evaluate(db=None, request=request, active=new_active, policy=policy,
                                 sources=new_sources,
                                 evidence=history[request['scope']], bucket=bucket)
    old_pick, new_pick = old_eval['selected'], new_eval['selected']
    old_keys = set(old['entries'])
    new_keys = set(new['entries'])
    old_rank = {row['key']: order for order, row in enumerate(old_eval['results'], 1)}
    new_rank = {row['key']: order for order, row in enumerate(new_eval['results'], 1)}

    if old_pick is None:
        reason = 'no_exposure' if new_pick is None else 'new_exposure'
    elif new_pick is None:
        reason = 'exposure_lost'
    elif new_pick == old_pick:
        reason = 'same_stop'
    else:
        reason = 'moved_to_mature' if new_pick in old_keys else 'moved_to_new'

    # A newly introduced stall only receives regular traffic once it has been covered
    # by this review; before that it must not overtake an admissible mature candidate.
    exploration = bucket < old['settings']['holdout_bp']
    scope_maturity = matured[request['scope']]
    mature_candidates = [row['key'] for row in old_eval['results']
                         if row['key'] in old_keys and scope_maturity.get(row['key'], 0) > 0]
    unsafe = bool(not exploration and new_pick is not None and new_pick not in old_keys
                  and mature_candidates)
    if unsafe:
        reason = 'unproven_new_overtakes_mature'
    return {'coverage_key': policy.coverage_key(request), 'bucket': bucket,
            'old_selected': old_pick, 'new_selected': new_pick,
            'old_rank': old_rank, 'new_rank': new_rank,
            'added': sorted(new_keys - old_keys), 'removed': sorted(old_keys - new_keys),
            'reason': reason, 'unsafe': unsafe,
            'old_edition': old['edition'], 'new_edition': new['edition']}


def run_review(db, data, policy):
    run = identifier(data['run'], 'run')
    version = integer(data['edition'], 'edition', 1)
    expected_epoch = integer(data['epoch'], 'epoch')
    at = integer(data['at'], 'at')
    current = editions.active(db)
    if expected_epoch != current['epoch']:
        raise ServiceError(409, 'stale_review_epoch', 'Refresh the active publication epoch')
    if at < current['event_time']:
        raise ServiceError(409, 'review_before_head', 'The review predates the active edition')
    candidate = editions.get(db, version)
    if version <= current['edition']:
        raise ServiceError(409, 'review_requires_future_edition',
                           'Review a staged edition newer than the active one')
    conditions = _parse_conditions(data, policy)

    existing = db.execute('SELECT * FROM cutover_review WHERE run=?', (run,)).fetchone()
    if existing is not None:
        if (existing['edition'], existing['epoch'], existing['conditions']) != \
                (version, expected_epoch, len(conditions)):
            raise ServiceError(409, 'review_run_conflict',
                               'The run identifier already belongs to a different review')
        return {**json.loads(existing['result']), 'replayed': True}

    views, history, matured = _prefetch(db, conditions, current, candidate, at)
    scopes = {condition['scope'] for condition in conditions}
    watermarks = {scope: live_sources.watermark(db, scope) for scope in scopes}
    rows, covered, unsafe_total, reasons = [], set(), 0, {}
    for condition in conditions:
        record = compare(policy, condition, current, candidate, views, history, matured)
        covered.add(record['coverage_key'])
        unsafe_total += int(record['unsafe'])
        reasons[record['reason']] = reasons.get(record['reason'], 0) + 1
        rows.append((run, condition['position'], condition['receipt'], condition['scope'],
                     record['coverage_key'], watermarks[condition['scope']], encode(record)))

    scope_floor = candidate['settings']['scope_floor']
    passed = not unsafe_total and len(covered) >= scope_floor
    result = {'run': run, 'edition': version, 'epoch': expected_epoch, 'reviewed_at': at,
              'passed': passed, 'conditions': len(conditions), 'coverage_cells': len(covered),
              'unsafe': unsafe_total, 'scope_floor': scope_floor, 'reasons': dict(sorted(reasons.items())),
              'decision': 'promotable' if passed else 'blocked'}
    db.execute('''INSERT INTO cutover_review VALUES(?,?,?,?,?,?,?,?,?,?)''',
               (run, version, expected_epoch, at,
                payload_hash({scope: mark for scope, mark in watermarks.items()}),
                int(passed), len(conditions), len(covered), unsafe_total, encode(result)))
    db.executemany('INSERT INTO cutover_evidence VALUES(?,?,?,?,?,?,?)', rows)
    return {**result, 'replayed': False}


def gate(db, candidate, current, at):
    """Publish gate: the only promotion path; the old edition stays active on failure."""
    row = db.execute('''SELECT * FROM cutover_review WHERE edition=? AND epoch=? AND passed=1
        ORDER BY reviewed_at DESC LIMIT 1''', (candidate['edition'], current['epoch'])).fetchone()
    if row is None:
        raise ServiceError(409, 'missing_cutover_review',
                           'Run and pass a cutover review before publishing the new edition')
    if row['reviewed_at'] > at:
        raise ServiceError(409, 'stale_transition', 'Refresh the active publication and event time')
    stored_marks = dict(db.execute(
        'SELECT scope, source_hash FROM cutover_evidence WHERE run=? GROUP BY scope',
        (row['run'],)).fetchall())
    stale = sorted(scope for scope, mark in stored_marks.items()
                   if live_sources.watermark(db, scope) != mark)
    if stale:
        raise ServiceError(409, 'review_evidence_stale',
                           f'Live inputs changed for {stale}; rerun the review')
    if row['coverage'] < candidate['settings']['scope_floor'] or row['unsafe']:
        raise ServiceError(409, 'insufficient_cutover_evidence',
                           f"{row['coverage']} coverage cells and {row['unsafe']} unsafe continuations")


def read_review(db, data):
    run = identifier(data['run'], 'run')
    row = db.execute('SELECT * FROM cutover_review WHERE run=?', (run,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_review', 'The cutover review run does not exist')
    limit = integer(data.get('limit', 50), 'limit', 1, 200)
    evidence = db.execute('SELECT position,receipt,scope,coverage_key,comparison FROM cutover_evidence '
                          'WHERE run=? ORDER BY position LIMIT ?', (run, limit)).fetchall()
    return {**json.loads(row['result']),
            'evidence': [{'position': item['position'], 'receipt': item['receipt'], 'scope': item['scope'],
                          'coverage_key': item['coverage_key'],
                          'comparison': json.loads(item['comparison'])} for item in evidence],
            'evidence_truncated': limit < row['conditions']}
