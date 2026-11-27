"""Sheet-only scope, reference selection, cancellation and atomic batch regressions."""
import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import hamdan_sheet_dimensions as sut
from test_dimension_creation import FRAME, record


class SheetDimensionTests(unittest.TestCase):
    def test_settings_reject_nonfinite_offsets_and_unknown_profiles(self):
        for value in (float('inf'), float('nan'), -1, 0, 51):
            with self.assertRaises(ValueError): sut.options_for({'offset_mm': value})
        for overrides in ({'extra': 1}, {'profile': 'Invented'}, {'include_generic_models': 'yes'}, {'end_detail_mm': 251}):
            with self.assertRaises(ValueError): sut.options_for(overrides)
        self.assertEqual(0, sut.options_for({'end_detail_mm': 0})['end_detail_mm'])

    def test_trim_band_preserves_middle_shelf_thickness_and_actual_sample_heights(self):
        records = [record(mm/304.8, axis='Vertical') for mm in (0, 25, 900, 925, 1525, 2500)]
        trimmed = sut.omit_end_details(records, 50)
        self.assertEqual([0, 900, 925, 1525, 2500], [round(r['position']*304.8) for r in trimmed])
        self.assertEqual(records, sut.omit_end_details(records, 0))

    def fixture(self, count=3, cabinet=False):
        class Id:
            def __init__(self, value): self.Value = value
        port_ids = [Id(1), Id(2)]
        class Sheet:
            IsPlaceholder = False
            UniqueId, SheetNumber = 'sheet', 'A-01'
            def GetAllViewports(self): return port_ids
        class Style:
            StyleType, UniqueId = 'Linear', 'style'
        class Grid: pass
        views = [NS(UniqueId='view'+str(i), Id=i+10, Name='View '+str(i), ViewType='Section' if cabinet else 'Plan') for i in (1, 2)]
        ports = [NS(UniqueId='port'+str(i), Id=i, ViewId=i+10, Rotation='None') for i in (1, 2)]
        source = NS(UniqueId='cabinet', Id=NS(Value=50), Name='Cabinet') if cabinet else Grid()
        if not cabinet:
            source.UniqueId, source.Id, source.Name = 'grid', NS(Value=50), 'A'
        elements = {'sheet': Sheet(), 'style': Style(), 'grid': source, 'cabinet': source}
        elements.update((v.Id, v) for v in views)
        elements.update((v.Id, v) for v in ports)
        doc = NS(GetElement=lambda key: elements.get(key.Value if isinstance(key, Id) else key))
        db = NS(ViewSheet=Sheet, DimensionType=Style, DimensionStyleType=NS(Linear='Linear'), Grid=Grid,
                ViewType=NS(FloorPlan='Plan', CeilingPlan='Ceiling', EngineeringPlan='Engineering'))
        records = [dict(record(i*5, '{}{}'.format(axis, i), axis), owner=source.UniqueId) for axis in ('Horizontal', 'Vertical') for i in range(count)]
        return db, doc, elements['sheet'], source, records

    def plan(self, count=3, cabinet=False, tick=lambda: None):
        db, doc, sheet, source, records = self.fixture(count, cabinet)
        with patch.object(sut, 'view_frame', return_value=FRAME), \
             patch.object(sut, 'source_elements', return_value=[source]), \
             patch.object(sut, '_read_geometry', return_value=({source.UniqueId: records}, {source.UniqueId: [0, 0, 10, 10]}, [])), \
             patch.object(sut, '_existing', return_value=({}, set())):
            return sut.collect_sheet_plan(db, doc, sheet, 'style', tick=tick)

    def test_every_viewport_planned_read_only_with_grid_chain_and_overall(self):
        plan = self.plan()
        self.assertEqual(2, len(plan['jobs']))
        self.assertEqual([4, 4], [len(j['groups']) for j in plan['jobs']])
        self.assertEqual([3, 3, 2, 2], [len(g['records']) for g in plan['jobs'][0]['groups']])
        self.assertNotEqual(plan['jobs'][0]['viewport'], plan['jobs'][1]['viewport'])

    def test_two_grid_references_do_not_add_redundant_overall_row(self):
        plan = self.plan(count=2)
        self.assertEqual([2, 2], [len(j['groups']) for j in plan['jobs']])

    def test_cabinet_profile_creates_width_overall_and_height_chain(self):
        plan = self.plan(cabinet=True)
        self.assertEqual([2, 3], [len(g['records']) for g in plan['jobs'][0]['groups']])
        self.assertEqual('Cabinet width + height chain', plan['jobs'][0]['rule'])

    def test_unsupported_views_report_skip_instead_of_aborting_other_views(self):
        db, doc, sheet, _, _ = self.fixture()
        with patch.object(sut, 'view_frame', side_effect=ValueError('3D is unsupported')):
            plan = sut.collect_sheet_plan(db, doc, sheet, 'style')
        self.assertEqual(['Skipped', 'Skipped'], [j['status'] for j in plan['jobs']])
        self.assertIn('3D', plan['jobs'][0]['notes'][0])

    def test_geometry_scan_cancellation_propagates_and_is_not_a_skipped_view(self):
        db, doc, sheet, _, _ = self.fixture()
        with patch.object(sut, 'view_frame', return_value=FRAME), patch.object(sut, 'source_elements', return_value=[]), \
             patch.object(sut, '_read_geometry', side_effect=sut.SheetDimensionCancelled('Stop')):
            with self.assertRaises(sut.SheetDimensionCancelled): sut.collect_sheet_plan(db, doc, sheet, 'style')

    def test_equivalent_geometry_dimension_is_existing_even_for_different_face_edge_refs(self):
        db, doc, sheet, source, records = self.fixture(count=2, cabinet=True)
        from hamdan_dimensioning import reference_groups
        groups, _ = reference_groups(records, FRAME, [0, 0, 10, 10], ['Horizontal'], 'Overall', 5, 'AboveLeft')
        semantic = {sut._semantic_key('Horizontal', groups[0]['records'])}
        job = sut._job('job', NS(UniqueId='v', Name='View'), NS(UniqueId='vp'), 'style', FRAME, groups,
                       [source.UniqueId], [], 'Cabinet', (db, doc, 'Cabinet', 'sig'), {}, semantic, set())
        self.assertEqual('Existing', job['status'])
        self.assertEqual([], job['groups'])
        self.assertEqual(1, job['existing_count'])

    def test_batch_revalidates_all_views_before_writes_and_only_applies_selected(self):
        batch = self.plan()
        document = NS(GetElement=lambda key: object())
        events = []
        def atomic(db, doc, name, prepare, apply): return apply(prepare())
        with patch.object(sut, 'atomic_edit', side_effect=atomic), \
             patch.object(sut, 'collect_sheet_plan', return_value=copy.deepcopy(batch)), \
             patch.object(sut, 'resolve_dimension_plan', side_effect=lambda db, doc, job: events.append('resolve') or job), \
             patch.object(sut, 'create_dimensions', side_effect=lambda db, doc, plan: events.append('create') or len(plan['groups'])):
            count = sut.apply_sheet_plan(None, document, batch, [batch['jobs'][1]['key']])
        self.assertEqual(4, count)
        self.assertEqual(['resolve', 'create'], events)

    def test_new_viewport_or_changed_geometry_blocks_stale_batch(self):
        batch = self.plan()
        for change in ('viewports', 'jobs'):
            fresh = copy.deepcopy(batch)
            fresh[change].pop()
            with patch.object(sut, 'atomic_edit', side_effect=lambda db, doc, name, p, a: a(p())), \
                 patch.object(sut, 'collect_sheet_plan', return_value=fresh), \
                 patch.object(sut, 'create_dimensions') as create:
                with self.assertRaisesRegex(ValueError, 'changed after preview'):
                    sut.apply_sheet_plan(None, NS(GetElement=lambda key: object()), batch, [batch['jobs'][0]['key']])
                create.assert_not_called()

    def test_second_view_failure_rolls_back_first_view(self):
        batch = self.plan()
        document = NS(GetElement=lambda key: object(), writes=0)
        class Transaction:
            def __init__(self, doc, name): self.doc, self.status = doc, 'New'
            def Start(self): self.status = 'Started'; self.before = self.doc.writes
            def Commit(self): self.status = 'Committed'; return self.status
            def GetStatus(self): return self.status
            def RollBack(self): self.doc.writes = self.before; self.status = 'RolledBack'
            def Dispose(self): pass
        db = NS(Transaction=Transaction, TransactionStatus=NS(Started='Started', Committed='Committed'))
        def create(db, doc, plan):
            doc.writes += 4
            if doc.writes > 4: raise ValueError('Second view rejected')
            return 4
        with patch.object(sut, 'collect_sheet_plan', return_value=copy.deepcopy(batch)), \
             patch.object(sut, 'resolve_dimension_plan', side_effect=lambda db, doc, job: job), \
             patch.object(sut, 'create_dimensions', side_effect=create):
            with self.assertRaisesRegex(ValueError, 'Second view rejected'):
                sut.apply_sheet_plan(db, document, batch, [j['key'] for j in batch['jobs']])
        self.assertEqual(0, document.writes)

    def test_empty_and_duplicate_targets_rejected(self):
        for selected in ([], ['job', 'job']):
            with self.assertRaises(ValueError): sut.apply_sheet_plan(None, None, {}, selected)


if __name__ == '__main__': unittest.main()
