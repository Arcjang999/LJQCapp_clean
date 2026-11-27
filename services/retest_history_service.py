"""Current Westgard history for explicitly linked retests. Frozen evidence remains addressable by ID."""
from __future__ import annotations

from collections import defaultdict
import json
import math

import pandas as pd


SOURCES = {
    'lj': ('lj_result', 'results', 'lj_result_id'),
    'zscore': ('zscore_run', 'zscore_runs', 'zscore_run_id'),
}
LJ_FIELDS = ('status', 'rule_hits', 'error_type', 'analysis_prompt')


class _Exclusions(dict):
    """Map of affected records with the explicitly selected retests distinguished."""
    def __init__(self, pairs):
        super().__init__()
        self.targets = {point[1] for _, point in pairs}


def _linked_pairs(connection, method, batch_id, override=None):
    """First linked retest in this rule sequence for each failed origin.

    A material lot and an analytical run are distinct identities. A retest in a
    different control batch is valid evidence but cannot share the origin's history.
    """
    kind, table, _ = SOURCES[method]
    rows = connection.execute(f"""
        SELECT e.id, e.source_id, b.id retest_id, datetime(b.test_time) tested
        FROM qc_ooc_events e
        JOIN {table} a ON a.id=e.source_id AND a.batch_id=?
        JOIN qc_ooc_retests l ON l.event_id=e.id AND l.revision_no=e.current_revision_no
        JOIN {table} b ON b.id=l.source_id AND b.batch_id=a.batch_id
        WHERE e.source_type=? AND l.source_type=e.source_type AND e.original_classification='reject'
          AND datetime(b.test_time)>datetime(a.test_time)
          AND json_valid(e.origin_snapshot_json) AND json_valid(l.snapshot_json)
          AND json_extract(e.origin_snapshot_json,'$.source_id')=a.id
          AND json_extract(l.snapshot_json,'$.source_id')=b.id
          AND json_extract(e.origin_snapshot_json,'$.system_id')=json_extract(l.snapshot_json,'$.system_id')
          AND json_extract(e.origin_snapshot_json,'$.system_identity')=json_extract(l.snapshot_json,'$.system_identity')
          AND json_extract(e.origin_snapshot_json,'$.phase')='formal'
          AND json_extract(l.snapshot_json,'$.phase')='formal'
        """, (batch_id, kind))
    pairs = [(r['source_id'], (r['tested'], r['retest_id'])) for r in rows
             if override is None or r['id'] != override[0]]
    if override:
        event_id, selected = override
        origin = connection.execute(f"""SELECT e.source_id,datetime(a.test_time) tested FROM qc_ooc_events e
            JOIN {table} a ON a.id=e.source_id AND a.batch_id=?
            WHERE e.id=? AND e.source_type=? AND e.original_classification='reject'""",
            (batch_id, event_id, kind)).fetchone()
        if origin and selected:
            selected = set(selected)
            for row in connection.execute(f'SELECT id,datetime(test_time) tested FROM {table} WHERE batch_id=?', (batch_id,)):
                if row['id'] in selected and row['tested'] and origin['tested'] and row['tested'] > origin['tested']:
                    pairs.append((origin['source_id'], (row['tested'], row['id'])))
    return pairs


def exclusions_for_results(connection, method, batch_id, *, override=None):
    pairs = _linked_pairs(connection, method, batch_id, override)
    exclusions = _Exclusions(pairs)
    if not pairs:
        return exclusions
    first = {}
    for origin, point in pairs:
        first[origin] = min(first.get(origin, point), point)
    starts = iter(sorted((point, origin) for origin, point in first.items()))
    next_start = next(starts, None)
    table = SOURCES[method][1]
    rows = connection.execute(f'SELECT id,datetime(test_time) tested FROM {table} WHERE batch_id=? ORDER BY tested,id', (batch_id,))
    active = set()
    history = ()
    for row in rows:
        if not row['tested']:
            continue
        point = (row['tested'], row['id'])
        while next_start and next_start[0] <= point:
            active.add(next_start[1])
            history = tuple(sorted(active))
            next_start = next(starts, None)
        if history:
            exclusions[row['id']] = history
    return exclusions


def exclusions_at_time(connection, method, batch_id, test_time):
    when = connection.execute('SELECT datetime(?)', (str(test_time),)).fetchone()[0]
    return {origin for origin, (tested, _) in _linked_pairs(connection, method, batch_id) if tested <= when}


def _saved_lj(connection, batch_id):
    return connection.execute("""SELECT r.id, r.value,r.test_time, x.target_profile_id,
        p.version_no,p.source profile_source,e.evaluation_json
        FROM results r LEFT JOIN qc_result_contexts x ON x.lj_result_id=r.id
        LEFT JOIN qc_target_profiles p ON p.id=x.target_profile_id
        LEFT JOIN qc_result_evaluations e ON e.id=(SELECT MAX(id) FROM qc_result_evaluations WHERE context_id=x.id)
        WHERE r.batch_id=? ORDER BY datetime(r.test_time),r.id""", (batch_id,))


def lj_review_context(connection, batch_id):
    """Only an already recorded R4s can retain the legacy cross-run classification."""
    hits = connection.execute("""SELECT r.id FROM results r JOIN qc_result_contexts x ON x.lj_result_id=r.id
        JOIN qc_result_evaluations e ON e.id=(SELECT MAX(id) FROM qc_result_evaluations WHERE context_id=x.id)
        WHERE r.batch_id=? AND json_valid(e.evaluation_json)
          AND instr(json_extract(e.evaluation_json,'$.result.rule_hits'),'R_4s')>0""", (batch_id,))
    return {row['id'] for row in hits}


def _review_lj(connection, batch_id, exclusions, affected, persist):
    from qc_logic import LJ_FORMAL_PHASE_LABEL, _apply_westgard_rules
    from services.lot_lifecycle_service import append_evaluation
    groups = defaultdict(list)
    stored = {}
    for row in _saved_lj(connection, batch_id):
        try:
            payload = json.loads(row['evaluation_json'] or '{}')
        except (TypeError, ValueError):
            continue
        saved = payload.get('result') if isinstance(payload, dict) else None
        if not isinstance(saved, dict) or saved.get('phase') != LJ_FORMAL_PHASE_LABEL:
            continue
        # A number of older imports lack frozen standardised readings. Never
        # substitute today's parameters or bridge a gap in a history window.
        z = saved.get('z')
        z = float(z) if isinstance(z, (int, float)) and math.isfinite(z) else None
        profile = row['target_profile_id']
        if row['version_no'] == 1 and row['profile_source'] == 'building':
            profile = None
        groups[profile].append(dict(id=row['id'], z=z, analytical_run_id=saved.get('analytical_run_id')))
        stored[row['id']] = payload
    output = {}
    for records in groups.values():
        if not any(r['id'] in affected for r in records):
            continue
        frame = pd.DataFrame(records)
        frame['z'] = pd.to_numeric(frame['z'], errors='coerce').astype(float)
        frame.attrs['retest_exclusions'] = exclusions
        frame.attrs['legacy_r4s_ids'] = {r['id'] for r in records if 'R_4s' in (stored[r['id']]['result'].get('rule_hits') or '')}
        # Unknown historical points can only affect the next nine positions.
        # They remain as NaN sentinels inside rule windows.
        _apply_westgard_rules(frame, pd.Series(True, index=frame.index))
        missing = set(frame.loc[frame['z'].isna(), 'id'])
        history_ids = []
        for row in frame.to_dict('records'):
            ident = row['id']
            previous = []
            for source in reversed(history_ids):
                if source not in exclusions.get(ident, ()):
                    previous.append(source)
                    if len(previous) == 9:
                        break
            history_ids.append(ident)
            if ident not in affected or ident in missing or not missing.isdisjoint(previous):
                continue
            payload = stored[ident]
            prior = payload['result']
            updated = {**prior, **{k: row[k] for k in LJ_FIELDS}}
            old_hits = prior.get('rule_hits') or ''
            if isinstance(old_hits, list):
                old_hits = ', '.join(old_hits)
            if (prior.get('status'), old_hits) == (updated['status'], updated['rule_hits']):
                output[ident] = payload
                continue
            if policy := prior.get('ct_alert_config'):
                from services.ct_alert_service import annotate_lj_frame
                updated = annotate_lj_frame(pd.DataFrame([updated]), policy).iloc[0].to_dict()
            revised = {**payload, 'result': updated}
            output[ident] = revised
            if persist:
                append_evaluation('lj', ident, revised, 'retest_review')
    return output


def review(connection, method, batch_id, exclusions, affected, *, persist=False):
    if not affected:
        return {}
    if method == 'lj':
        return _review_lj(connection, batch_id, exclusions, set(affected), persist)
    from zscore_logic import review_retest_rules
    return review_retest_rules(batch_id, exclusions, affected_result_ids=set(affected), persist=persist)


def current_evaluation(connection, method, result_id, saved_payload, *, batch_id, review_cache):
    if method not in SOURCES:
        return saved_payload
    key = (method, batch_id)
    if key not in review_cache:
        exclusions = exclusions_for_results(connection, method, batch_id)
        review_cache[key] = review(connection, method, batch_id, exclusions, exclusions)
    effective = review_cache[key].get(result_id)
    if effective is None:
        return saved_payload
    if method == 'lj':
        return effective
    if 'run' in saved_payload:
        return {**saved_payload, 'run': {**saved_payload['run'], **effective}}
    return {**saved_payload, **effective}
