"""Retest workflow regression, using an isolated database and frozen LJ evidence."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import pandas as pd

import database as db
from qc_logic import _apply_westgard_rules, calculate_qc_results
from services import out_of_control_service as service
from tests.out_of_control_service_smoke_test import seed_engineering_sources


class LJRetestHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, db, 'DB_PATH', db.DB_PATH)
        db.DB_PATH = Path(self.tmp.name) / 'qc.db'
        db.init_db()
        self.sources = seed_engineering_sources()
        self.names = ('before', 'lj', 'later', 'later_reject', 'changed', 'warning', 'same_time', 'other')
        self.ids = [self.sources[name][1] for name in self.names]

    def setup_sequence(self, readings, old_hits):
        with db.get_connection() as c:
            self.batch = c.execute('SELECT batch_id FROM results WHERE id=?', (self.ids[0],)).fetchone()[0]
            pid = c.execute("""INSERT INTO qc_target_profiles(qc_method,batch_id,version_no,effective_at,source,
                levels_json,evidence,confirmed_by) VALUES('lj',?,1,'2026-08-01','manual',?,'测试','测试')""",
                (self.batch, json.dumps([{'level_id':'Level 1','mean':10,'sd':1}]))).lastrowid
            for index, ident in enumerate(self.ids):
                z = readings[index] if index < len(readings) else 0
                hits = old_hits.get(index, '')
                status = '失控' if hits and hits != '1_2s' else '警告' if hits else '符合质控'
                c.execute('UPDATE results SET value=?,test_time=? WHERE id=?', (10+z, f'2026-09-01 08:{index:02d}:00', ident))
                c.execute('UPDATE qc_result_contexts SET target_profile_id=? WHERE lj_result_id=?', (pid, ident))
                c.execute("""UPDATE qc_result_evaluations SET evaluation_json=? WHERE context_id=(
                    SELECT id FROM qc_result_contexts WHERE lj_result_id=?)""", (json.dumps({
                    'result': {'id':ident, 'phase':'正式数据','status':status,'rule_hits':hits,'value':10+z,'z':z},
                    'target_mean':10,'target_sd':1}), ident))

    def save_refs(self, event, ids, request):
        refs = [dict(source_type='lj_result',source_id=i,difference_reason='核对原始记录') for i in ids]
        return service.save_handling(event['event_id'], event['revision_no'], request, 'save_draft',
            {**event['content'], 'retest_refs':refs}, '检测员', change_reason='核对复测关联')

    def snapshot(self):
        with db.get_connection() as c:
            return tuple(c.iterdump())

    def chart(self):
        frame, _ = calculate_qc_results(db.get_results(self.batch), 5)
        return frame.set_index('id')['status'].to_dict()

    def test_legacy_r4s_preview_saved_effect_and_frozen_case(self):
        self.setup_sequence([0,4.2,-.1,3.5], {1:'1_3s, R_4s',2:'R_4s',3:'1_3s'})
        origin, retest, genuine = self.ids[1:4]
        event = service.open_event('lj_result', origin, 'open', '检测员')
        old_case = service.open_event('lj_result', retest, 'old-case', '检测员')
        unhandled = self.snapshot()
        self.assertEqual('accept', service.preview_retests(event['event_id'], [retest])[retest]['classification'])
        self.assertEqual(unhandled, self.snapshot())
        self.assertEqual('失控', self.chart()[retest])
        saved = self.save_refs(event, [retest], 'link')
        self.assertEqual('accept', saved['retest_refs'][0]['snapshot']['classification'])
        self.assertEqual('符合质控', self.chart()[retest])
        self.assertEqual('reject', service.read_source('lj_result', genuine)['classification'])
        self.assertEqual(event['origin_snapshot'], service.get_event(event['event_id'])['origin_snapshot'])
        self.assertEqual('reject', service.get_event(old_case['event_id'])['original_classification'])
        self.assertEqual('accept', service.get_event(old_case['event_id'])['current_classification'])
        self.assertEqual('pending', service.get_event(old_case['event_id'])['status'])
        with db.get_connection() as c:
            records = c.execute('''SELECT previous_id,reason FROM qc_result_evaluations WHERE context_id=(
                SELECT id FROM qc_result_contexts WHERE lj_result_id=?) ORDER BY id''', (retest,)).fetchall()
        self.assertEqual(2, len(records))
        self.assertEqual('retest_review', records[-1]['reason'])
        previous = self.snapshot()
        self.save_refs(event, [retest], 'link')
        self.assertEqual(previous, self.snapshot())

    def test_chain_removal_and_real_retest_rejection(self):
        self.setup_sequence([0,4.2,3.2,2.3], {1:'1_3s',2:'1_3s, 2_2s',3:'1_2s, 2_2s'})
        a,b,c = self.ids[1:4]
        first = service.open_event('lj_result', a, 'first', '甲')
        second = service.open_event('lj_result', b, 'second', '乙')
        self.save_refs(first, [b], 'first-link')
        self.assertEqual('reject', service.read_source('lj_result', b)['classification'])
        linked = self.save_refs(second, [c], 'second-link')
        self.assertEqual('warning', service.read_source('lj_result', c)['classification'])
        self.assertEqual('警告', self.chart()[c])
        self.save_refs(linked, [], 'unlink')
        self.assertEqual('reject', service.read_source('lj_result', c)['classification'])
        self.assertEqual('失控', self.chart()[c])
        self.assertEqual('warning', service.get_event(linked['event_id'], linked['revision_no'])['retest_refs'][0]['snapshot']['classification'])

    def test_existing_link_updates_current_view_without_writing_history(self):
        self.setup_sequence([0,4.2,-.1,3.3], {1:'1_3s, R_4s',2:'R_4s',3:'1_3s'})
        a,b,c = self.ids[1:4]
        event = service.open_event('lj_result', a, 'open-old', '甲')
        frozen = service.read_source('lj_result', b)
        with db.get_connection() as conn:
            # Recreate the record layout of the previous release, which froze the
            # old verdict and stored no reviewed evaluation for the retest.
            content = {**event['content'], 'retest_refs':[dict(source_type='lj_result',source_id=b,difference_reason='已核对')]}
            conn.execute("""INSERT INTO qc_ooc_revisions(event_id,revision_no,previous_revision_no,status,action,
                content_json,saved_by,saved_at) VALUES(?,2,1,'in_progress','save_draft',?,'甲','2026-09-01')""",
                (event['event_id'], json.dumps(content)))
            conn.execute("""INSERT INTO qc_ooc_retests(event_id,revision_no,source_type,source_id,origin_context_id,
                origin_evaluation_id,snapshot_json,differences_json) VALUES(?,2,'lj_result',?,?,?,?,'[]')""",
                (event['event_id'],b,frozen['origin_context_id'],frozen['origin_evaluation_id'],json.dumps(frozen)))
            conn.execute('UPDATE qc_ooc_events SET current_revision_no=2 WHERE id=?', (event['event_id'],))
        before = self.snapshot()
        old = service.get_event(event['event_id'],2)
        self.assertEqual('reject',old['retest_refs'][0]['snapshot']['classification'])
        self.assertEqual('accept',service.read_source('lj_result',b)['classification'])
        self.assertEqual('符合质控',self.chart()[b])
        self.assertEqual(before,self.snapshot())
        changed = self.save_refs(old,[c],'replace')
        self.assertEqual(c, changed['retest_refs'][0]['source_id'])
        self.assertEqual('reject',changed['retest_refs'][0]['snapshot']['classification'])
        self.assertEqual('reject',service.get_event(event['event_id'],2)['retest_refs'][0]['snapshot']['classification'])

    def test_verified_analysis_run_boundary(self):
        for known, expected in [(None,False), (['a','b'],False), (['a','a'],True)]:
            with self.subTest(known=known):
                frame = pd.DataFrame({'id':[1,2], 'z':[2.4,-2.4]})
                if known:
                    frame['analytical_run_id'] = known
                _apply_westgard_rules(frame, pd.Series(True, index=frame.index))
                self.assertEqual(expected, 'R_4s' in frame.loc[1,'rule_hits'])


if __name__=='__main__':
    unittest.main()
