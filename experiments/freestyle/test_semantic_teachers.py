import json
import math
import unittest
from pathlib import Path

from .challenge import assess, replay, trajectory_metrics
from .kinematics import ROOT
from .runtime import JOINTS
from .semantic_teachers import build_curriculum_splits, demonstration, legacy_sources, source_motion
from .program import compile_motion


class SemanticTeacherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from .neural_pose.goals import STAND_ANGLES_DEG
        cls.state={'joints':{joint:{'model_deg':angle,'home_deg':angle} for joint,angle in zip(JOINTS,STAND_ANGLES_DEG)},
                   'joint_speed_limit_deg_s':180}

    def test_five_claps_have_five_full_symmetric_closures_and_returns(self):
        trace=replay(demonstration('clapping',cycles=5),self.state)
        self.assertEqual(trace['status'],'replayed')
        metrics=trajectory_metrics(trace)
        criteria=[{'metric':f'foot.front_{side}.y.excursions','excursion_mm':sign*19,
                   'return_tolerance_mm':.2,'min':5,'max':5}
                  for side,sign in [('left',-1),('right',1)]]
        self.assertTrue(assess(metrics,criteria,trace)['criteria_passed'])
        self.assertLess(metrics['foot.front_left.return_error'],.05)
        self.assertLess(metrics['foot.front_right.return_error'],.05)

    def test_circle_trace_has_area_and_closes_instead_of_merely_wiggling(self):
        trace=replay(demonstration('hand_circle',side='right',cycles=1),self.state)
        self.assertEqual(trace['status'],'replayed')
        metrics=trajectory_metrics(trace)
        self.assertGreater(abs(metrics['foot.front_right.xy.signed_area']),250)
        self.assertLess(metrics['foot.front_right.return_error'],.05)
        self.assertLess(metrics['foot.front_left.return_error'],.05)

    def test_unspecified_hand_metrics_do_not_assume_the_right_side(self):
        values=[]
        for side in ('left','right'):
            trace=replay(demonstration('tapping',side=side,cycles=1),self.state)
            self.assertEqual(trace['status'],'replayed')
            values.append(trajectory_metrics(trace)['front.any.z.range'])
        self.assertAlmostEqual(values[0],values[1],delta=.05)
        self.assertGreater(min(values),29.9)

    def test_drinking_and_repeated_salutes_reach_head_height_and_return(self):
        for family in ('drinking','saluting'):
            for side in ('left','right'):
                program=demonstration(family,side,cycles=2,observation=self.state)
                trace=replay(program,self.state)
                self.assertEqual(trace['status'],'replayed')
                holds=[i for i,a in enumerate(program) if a['name']=='hold']
                self.assertEqual(len(holds),2 if family=='saluting' else 1)
                for index in holds:
                    sample=next(s for s in trace['samples'] if s['action_index']==index)
                    hand=sample['feet_body_mm']['front_'+side]
                    self.assertAlmostEqual(hand[0],95,delta=.02)
                    self.assertAlmostEqual(hand[1],90 if side=='left' else -90,delta=.02)
                    self.assertAlmostEqual(hand[2],105,delta=.02)
                for leg in ('front_left','front_right','rear_left','rear_right'):
                    self.assertLess(math.dist(trace['samples'][0]['feet_body_mm'][leg],
                                              trace['samples'][-1]['feet_body_mm'][leg]),.05)

    def test_native_motions_export_compact_stages_and_complete_endpoints(self):
        compiler,clips=legacy_sources()
        for name,clip in clips.items():
            taught=source_motion(name)
            self.assertFalse(any(a['name']=='trajectory' for a in taught['program']))
            self.assertLess(len(taught['program']),30)
            state={'joints':{j:{'model_deg':v,'commanded_model_deg':v,'home_deg':0} for j,v in zip(JOINTS,taught['entry_model_deg'])},
                   'joint_speed_limit_deg_s':180}
            planned=None
            for action in taught['program']:
                if action['name'] not in ('face','hold'):planned=compile_motion(action,state,planned)['end']
            for j,value in zip(JOINTS,taught['final_model_deg']):self.assertAlmostEqual(planned[j],value,places=2)

    def test_two_stage_front_arm_stretch_extends_holds_and_finishes_standing(self):
        from .freestyle_curriculum import STAND_ANGLES, prog_full_body_stretch
        from .kinematics import foot_positions
        program=prog_full_body_stretch(50,1.5)
        self.assertEqual(len(program),7)
        state={'joints':{j:{'model_deg':v,'commanded_model_deg':v,'home_deg':0} for j,v in zip(JOINTS,STAND_ANGLES)},'joint_speed_limit_deg_s':180}
        stand_feet=foot_positions(dict(zip(JOINTS,STAND_ANGLES)))
        planned=None;feet=[]
        for action in program:
            if action['name'] not in ('face','hold'):
                planned=compile_motion(action,state,planned)['end'];feet.append(foot_positions(planned))
        self.assertEqual(len(feet),3)
        for leg in ('front_left','front_right'):
            stage1_dx = feet[0][leg][0] - stand_feet[leg][0]
            stage2_dx = feet[1][leg][0] - stand_feet[leg][0]
            self.assertGreater(stage1_dx, 35.0)
            self.assertGreater(stage2_dx, stage1_dx + 30.0)
        for j,value in zip(JOINTS,STAND_ANGLES):self.assertAlmostEqual(planned[j],value,places=2)
        self.assertEqual([a['arguments']['seconds'] for a in program if a['name']=='hold'],[1.5,1.5])

    def test_fresh_snapshot_has_three_natural_requests_per_reference_motion(self):
        from collections import Counter, defaultdict
        from .compact_wire import COMPACT_FORMAT, ProgramEncoding
        from .freestyle_curriculum import SUPERSEDED_LEGACY_MOTIONS, UNIQUE_LEGACY_MOTIONS
        dataset=Path(__file__).with_name('training-data')
        wire=json.loads((dataset/'wire.json').read_text())
        self.assertEqual(wire['format'], COMPACT_FORMAT)
        all_rows=[json.loads(line) for line in (dataset/'train.jsonl').read_text().splitlines() if line]
        self.assertEqual([row for row in all_rows if json.loads(row['query']).get('event') is not None], [])
        self.assertEqual([row for row in all_rows if row.get('family')=='freestyle_walk_locomotion'], [])
        self.assertEqual([row for row in all_rows if row.get('family')=='recorded_input_stand'], [])
        self.assertLess(max(len(row['query']) for row in all_rows), 350)
        req_fams=defaultdict(set)
        for row in all_rows:
            req_fams[(json.loads(row['query']).get('request') or '').strip().lower()].add(row['family'])
        self.assertEqual({k: v for k, v in req_fams.items() if len(v) > 1}, {})
        rows=[row for row in all_rows if row.get('reference_motion')]
        counts=Counter(row['reference_motion'] for row in rows)
        self.assertFalse(set(counts) & SUPERSEDED_LEGACY_MOTIONS)
        self.assertEqual(set(counts), UNIQUE_LEGACY_MOTIONS)
        self.assertEqual(len(rows), len(UNIQUE_LEGACY_MOTIONS) * 3)
        self.assertEqual(set(counts.values()), {3})
        self.assertEqual(len({row['query'] for row in rows}), len(rows))
        encoding=ProgramEncoding(json.loads((dataset/'tools.json').read_text()))
        self.assertNotIn('trajectory',encoding.tools)
        for row in rows:
            query=json.loads(row['query'])
            self.assertIn('request',query)
            self.assertNotIn('degrees',query['request'])
            self.assertNotIn('%',query['request'])
            self.assertFalse(row['physical_qualification'])
            program=encoding.decode(row['answers'])
            self.assertLess(len(program),30)
            state={'joints':{j:{'model_deg':q,'commanded_model_deg':q,'home_deg':0}
                    for j,q in zip(JOINTS,row['reference_entry_model_deg'])},'joint_speed_limit_deg_s':180}
            planned=None
            for action in program:
                if action['name'] in ('pose','move','feet','body','oscillate'):
                    planned=compile_motion(action,state,planned)['end']
            for joint,q in zip(JOINTS,row['reference_final_model_deg']):
                self.assertAlmostEqual(planned[joint],q,places=2)
        held_out=[json.loads(line) for line in (dataset/'evaluation.jsonl').read_text().splitlines() if line]
        self.assertTrue(held_out)
        self.assertEqual([row for row in held_out if row.get('family')=='freestyle_walk_locomotion'], [])
        self.assertFalse(any(row.get('reference_motion') in SUPERSEDED_LEGACY_MOTIONS for row in held_out))
        self.assertFalse({row['id'] for row in held_out}&{row['id'] for row in all_rows})

    def test_crouch_training_matches_legacy_with_operating_band(self):
        fixture=json.loads((ROOT/'tests/fixtures/crouch-mapping.json').read_text())
        original=source_motion('crouch')
        low,high=fixture['pulse_window_us']
        program=original['program']
        self.assertEqual([a['arguments']['seconds'] for a in program if a['name']=='hold'],[2])
        observation={'joint_speed_limit_deg_s':180,'joints':{
            joint:{'model_deg':q,'commanded_model_deg':q,'home_deg':0}
            for joint,q in zip(JOINTS,original['entry_model_deg'])}}
        planned=None
        for action in program:
            if action['name']!='pose':continue
            self.assertEqual(action['arguments']['speed_pct'],50)
            compiled=compile_motion(action,observation,planned);planned=compiled['end']
            for mapping,joint in zip(fixture['joints'],JOINTS):
                pulse=mapping['home_us']+(-1 if mapping['invert'] else 1)*(planned[joint]-mapping['home_cd']/100)*mapping['us_per_degree']
                self.assertGreaterEqual(pulse,low-.1)
                self.assertLessEqual(pulse,high+.1)

    def test_compact_wave_preserves_all_three_source_cycles(self):
        program=source_motion('wave')['program']
        oscillations=[action['arguments'] for action in program if action['name']=='oscillate']
        self.assertEqual(len(oscillations),1)
        self.assertEqual(oscillations[0]['cycles'],3)
        self.assertEqual(oscillations[0]['joint'],JOINTS[6])
        self.assertEqual(oscillations[0]['amplitude_deg'],42)

    def test_native_bow_stretch_holds_and_freaky_semantic_end(self):
        for name,durations in [('bow',[5.,.2]),('stretch',[1.5,1.5])]:
            actual=[a['arguments']['seconds'] for a in source_motion(name)['program'] if a['name']=='hold']
            self.assertEqual(len(actual),len(durations))
            for a,b in zip(actual,durations):self.assertAlmostEqual(a,b,places=8)
        full=json.loads((ROOT/'motions/gestures/freaky/source.json').read_text())
        contract=json.loads((ROOT/'motions/gestures/freaky/execution-contract.json').read_text())
        taught=source_motion('freaky')
        self.assertLess(taught['semantic_end_s'],full['samples'][-1]['time_s'])
        self.assertEqual(taught['semantic_end_s'],contract['completion']['semantic_end_s'])
        expected=[math.degrees(v) for leg in contract['completion']['joint_angles_rad'] for v in leg]
        for a,b in zip(taught['final_model_deg'],expected):self.assertEqual(round(a*100),round(b*100))

    def test_freestyle_curriculum_splits_are_disjoint_bounded_and_preserve_reference_motions(self):
        manifest = json.loads((Path(__file__).with_name('training-data') / 'manifest.json').read_text())
        discarded = {item['id'] for item in manifest.get('discarded_examples', [])}
        train_rows, eval_rows = build_curriculum_splits(discarded_ids=discarded)
        self.assertGreaterEqual(len(train_rows), 450)
        self.assertGreaterEqual(len(eval_rows), 55)
        self.assertGreaterEqual(len({r['curriculum_family'] for r in train_rows}), 60)
        self.assertFalse(any(r.get('reference_motion') for r in (*train_rows, *eval_rows)))
        self.assertFalse({r['id'] for r in train_rows} & {r['id'] for r in eval_rows})
        self.assertFalse({r['query'] for r in train_rows} & {r['query'] for r in eval_rows})
        self.assertFalse(({r['id'] for r in train_rows} | {r['id'] for r in eval_rows}) & discarded)


if __name__=='__main__':unittest.main()
