# -*- coding: utf-8 -*-
"""Read-only sheet-wide dimension planning and one reviewed atomic creation batch."""
from __future__ import unicode_literals
import copy
import math
from hamdan_audit import stable_key
from hamdan_editing import atomic_edit, id_value
from hamdan_elements import safe_name, text_type
from hamdan_dimensioning import (EPS, MAX_ELEMENTS, geometry_records, element_bounds, reference_groups,
    view_frame, coordinates, xyz, dot, unit, group_key, existing_dimension_keys,
    resolve_dimension_plan, create_dimensions)

DEFAULTS = {'profile': 'Auto by view', 'offset_mm': 5.0, 'row_gap_mm': 5.0,
            'end_detail_mm': 50.0, 'include_generic_models': False}
PROFILES = ('Auto by view', 'Grids + overall', 'Casework width + heights')
MAX_VIEWPORTS = 30
MAX_DIMENSIONS = 400


class SheetDimensionCancelled(Exception):
    pass


def options_for(overrides=None):
    result = copy.deepcopy(DEFAULTS)
    if set(overrides or {}) - set(DEFAULTS):
        raise ValueError('Unknown automatic sheet dimension setting.')
    result.update(overrides or {})
    if result['profile'] not in PROFILES or not isinstance(result['include_generic_models'], bool):
        raise ValueError('Choose an automatic dimension preset and a valid category option.')
    for key in ('offset_mm', 'row_gap_mm', 'end_detail_mm'):
        value = float(result[key])
        if math.isnan(value) or math.isinf(value) or value < 0:
            raise ValueError('Offsets and detail bands must be finite non-negative millimetres.')
        result[key] = value
    if not 0 < result['offset_mm'] <= 50 or not 0 < result['row_gap_mm'] <= 50 or result['end_detail_mm'] > 250:
        raise ValueError('Paper offset/gap: 0 to 50 mm (exclusive of zero); end-detail band: 0 to 250 model mm.')
    return result


def omit_end_details(records, band_mm):
    """Keep extremes and middle shelves, while omitting the configurable base/top trim band."""
    if not records:
        return []
    low, high = min(r['position'] for r in records), max(r['position'] for r in records)
    band = min(band_mm / 304.8, (high - low) / 4)
    return [r for r in records if r['position'] <= low + EPS or r['position'] >= high - EPS
            or low + band <= r['position'] <= high - band]


def source_elements(DB, document, view, categories):
    found = {}
    for category in categories:
        collector = DB.FilteredElementCollector(document, view.Id).OfCategory(getattr(DB.BuiltInCategory, category)).WhereElementIsNotElementType()
        try:
            if collector.GetElementCount() + len(found) > MAX_ELEMENTS:
                raise ValueError('More than {} candidate elements in this view; use a narrower preset or manual mode.'.format(MAX_ELEMENTS))
            for element in collector:
                found[element.UniqueId] = element
        finally:
            collector.Dispose()
    return sorted(found.values(), key=lambda e: id_value(e.Id))


def _crop_bounds(view, frame):
    if not view.CropBoxActive:
        return None
    box = view.CropBox
    points = [coordinates(xyz(box.Transform.OfPoint(type(box.Min)(x, y, z))), frame)
              for x in (box.Min.X, box.Max.X) for y in (box.Min.Y, box.Max.Y) for z in (box.Min.Z, box.Max.Z)]
    return [min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points)]


def _read_geometry(DB, document, view, elements, frame, tick):
    cache, boxes, notes = {}, {}, []
    crop = _crop_bounds(view, frame)
    for element in elements:
        tick()
        try:
            rows = geometry_records(DB, document, element, view, frame, ['Horizontal', 'Vertical'], include_edges=True)
            box = element_bounds(element, view, frame)
            if crop is not None:
                rows = [r for r in rows if crop[0 if r['axis'] == 'Horizontal' else 1] - EPS <= r['position']
                        <= crop[2 if r['axis'] == 'Horizontal' else 3] + EPS]
                box = [max(box[0], crop[0]), max(box[1], crop[1]), min(box[2], crop[2]), min(box[3], crop[3])]
            if rows and box[0] <= box[2] and box[1] <= box[3]:
                cache[element.UniqueId], boxes[element.UniqueId] = rows, box
            else:
                notes.append('ID {}: no usable original references in the cropped view.'.format(id_value(element.Id)))
        except Exception as error:
            notes.append('ID {}: {}'.format(id_value(element.Id), text_type(error)))
    return cache, boxes, notes


def _semantic_key(axis, records):
    return axis, tuple(sorted((r['owner'], round(r['position'], 6)) for r in records))


def _existing(DB, document, view, frame, cache):
    exact, semantic = {}, set()
    views = [view]
    primary = view.GetPrimaryViewId()
    if id_value(primary) >= 0:
        parent = document.GetElement(primary)
        if parent is not None:
            views.append(parent)
    for owner_view in views:
        exact.update(existing_dimension_keys(DB, document, owner_view))
        collector = DB.FilteredElementCollector(document).OfClass(DB.Dimension).WherePasses(DB.ElementOwnerViewFilter(owner_view.Id))
        try:
            for dimension in collector:
                try:
                    if not isinstance(dimension.Curve, DB.Line):
                        continue
                    direction = unit(xyz(dimension.Curve.Direction))
                    axis = next((a for a, v in (('Horizontal', frame['right']), ('Vertical', frame['up']))
                                 if abs(dot(direction, v)) > 1 - 1e-8), None)
                    if axis is None:
                        continue
                    mapped = []
                    for reference in dimension.References:
                        owner = document.GetElement(reference.ElementId)
                        candidates = cache.get(owner.UniqueId, []) if owner is not None else []
                        matches = [r for r in candidates if r['axis'] == axis and
                                   (isinstance(owner, DB.Grid) or r['stable'] == reference.ConvertToStableRepresentation(document))]
                        if not matches:
                            break
                        mapped.append(matches[0])
                    else:
                        if len(mapped) >= 2:
                            semantic.add(_semantic_key(axis, mapped))
                except Exception:
                    continue
        finally:
            collector.Dispose()
    return exact, semantic


def _job(key, view, viewport, style_uid, frame, groups, owners, notes, rule, source, existing, semantic, seen):
    ready, repeated = [], 0
    for group in groups:
        exact_key = group_key(source[0], source[1], group)
        shape_key = _semantic_key(group['axis'], group['records'])
        if exact_key in existing or shape_key in semantic or shape_key in seen:
            repeated += 1
        else:
            ready.append(group)
            seen.add(shape_key)
    return {'key': key, 'view': view.UniqueId, 'viewport': viewport.UniqueId, 'style': style_uid,
            'frame': frame, 'groups': ready, 'owners': owners, 'notes': notes, 'rule': rule,
            'status': 'Ready' if ready else 'Existing' if repeated else 'Skipped', 'existing_count': repeated,
            'view_name': view.Name, 'target': source[2], 'source_signature': source[3]}


def collect_sheet_plan(DB, document, sheet, style_uid, options=None, tick=lambda: None):
    settings = options_for(options)
    if not isinstance(sheet, DB.ViewSheet) or sheet.IsPlaceholder:
        raise ValueError('Choose a regular sheet with placed model views.')
    style = document.GetElement(style_uid)
    if not isinstance(style, DB.DimensionType) or style.StyleType != DB.DimensionStyleType.Linear:
        raise ValueError('A linear dimension style is required.')
    ids = list(sheet.GetAllViewports())
    if len(ids) > MAX_VIEWPORTS:
        raise ValueError('This sheet exceeds the {} viewport budget. Use selected-view mode.'.format(MAX_VIEWPORTS))
    jobs, snapshot = [], []
    for viewport_id in sorted(ids, key=id_value):
        tick()
        viewport = document.GetElement(viewport_id)
        view = document.GetElement(viewport.ViewId)
        key = viewport.UniqueId
        snapshot.append((key, view.UniqueId, text_type(viewport.Rotation)))
        try:
            frame = view_frame(DB, view)
            plan_view = view.ViewType in (DB.ViewType.FloorPlan, DB.ViewType.CeilingPlan, DB.ViewType.EngineeringPlan)
            cabinet = settings['profile'] == 'Casework width + heights' or (settings['profile'] == 'Auto by view' and not plan_view)
            if cabinet and plan_view:
                raise ValueError('Cabinet height preset requires a section, elevation or detail view.')
            if not cabinet and not plan_view:
                raise ValueError('Grid preset requires a plan view.')
            categories = ['OST_Casework', 'OST_Furniture'] if cabinet else ['OST_Grids']
            if cabinet and settings['include_generic_models']:
                categories.append('OST_GenericModel')
            elements = source_elements(DB, document, view, categories)
            cache, boxes, notes = _read_geometry(DB, document, view, elements, frame, tick)
            if not cabinet and not cache and settings['profile'] == 'Auto by view':
                elements = source_elements(DB, document, view, ['OST_Walls'])
                cache, boxes, notes = _read_geometry(DB, document, view, elements, frame, tick)
                wall_fallback = True
            else:
                wall_fallback = False
            existing, semantic = _existing(DB, document, view, frame, cache)
            seen = set()
            targets = [(e.UniqueId, '{} | ID {}'.format(safe_name(e), id_value(e.Id)), [e.UniqueId]) for e in elements if e.UniqueId in cache] if cabinet else [(key, 'Visible wall faces' if wall_fallback else 'Visible straight grids', sorted(cache))]
            for target_key, target_label, owners in targets:
                records = [r for uid in owners for r in cache[uid] if r.get('reference_kind') != 'Edge']
                if not owners or not records:
                    continue
                b = [boxes[uid] for uid in owners]
                bounds = [min(x[0] for x in b), min(x[1] for x in b), max(x[2] for x in b), max(x[3] for x in b)]
                detail = list(notes)
                if cabinet:
                    h = [r for r in records if r['axis'] == 'Horizontal']
                    v = omit_end_details([r for r in records if r['axis'] == 'Vertical'], settings['end_detail_mm'])
                    width, n1 = reference_groups(h, frame, bounds, ['Horizontal'], 'Overall', settings['offset_mm'], 'AboveLeft')
                    heights, n2 = reference_groups(v, frame, bounds, ['Vertical'], 'Chain', settings['offset_mm'], 'AboveLeft')
                    groups, rule = width + heights, 'Cabinet width + height chain'
                    detail.extend(n1 + n2)
                else:
                    groups, extra = reference_groups(records, frame, bounds, ['Horizontal', 'Vertical'],
                        'Overall' if wall_fallback else 'Chain', settings['offset_mm'], 'AboveLeft')
                    detail.extend(extra)
                    rule = 'Wall face span' if wall_fallback else 'Grid chain + overall span'
                    if not wall_fallback:
                        axes = [g['axis'] for g in groups if len(g['records']) > 2]
                        if axes:
                            overall, extra = reference_groups(records, frame, bounds, axes, 'Overall',
                                settings['offset_mm'] + settings['row_gap_mm'], 'AboveLeft')
                            groups.extend(overall)
                signature = stable_key([records, bounds, settings])
                jobs.append(_job(key + ':' + target_key, view, viewport, style_uid, frame, groups, owners, detail,
                    rule, (DB, document, target_label, signature), existing, semantic, seen))
            if not targets or not cache:
                raise ValueError('No usable visible casework/furniture.' if cabinet else 'No usable visible straight grids or fallback wall references.')
        except SheetDimensionCancelled:
            raise
        except Exception as error:
            jobs.append({'key': key + ':skipped', 'view': view.UniqueId, 'viewport': key, 'groups': [], 'status': 'Skipped',
                         'rule': settings['profile'], 'view_name': view.Name, 'target': '', 'notes': [text_type(error)]})
    if sum(len(j['groups']) for j in jobs) > MAX_DIMENSIONS:
        raise ValueError('More than {} dimensions planned; narrow the preset or use selected-view mode.'.format(MAX_DIMENSIONS))
    return {'sheet': sheet.UniqueId, 'sheet_number': sheet.SheetNumber, 'style': style_uid,
            'options': settings, 'viewports': snapshot, 'jobs': jobs}


def sheet_signature(batch):
    return stable_key(batch)


def apply_sheet_plan(DB, document, batch, selected_keys, tick=lambda: None):
    if not selected_keys or len(set(selected_keys)) != len(selected_keys):
        raise ValueError('Select at least one ready row, without repeating targets.')
    def prepare():
        sheet = document.GetElement(batch['sheet'])
        if sheet is None:
            raise ValueError('The sheet was deleted after preview.')
        fresh = collect_sheet_plan(DB, document, sheet, batch['style'], batch['options'], tick)
        if sheet_signature(fresh) != sheet_signature(batch):
            raise ValueError('Sheet views, geometry or existing dimensions changed after preview. Run the sheet preview again.')
        jobs = dict((j['key'], j) for j in fresh['jobs'])
        if any(key not in jobs or jobs[key]['status'] != 'Ready' for key in selected_keys):
            raise ValueError('Only ready dimension rows can be applied.')
        return [resolve_dimension_plan(DB, document, jobs[key]) for key in selected_keys]
    def create(prepared):
        count = 0
        for plan in prepared:
            tick()
            count += create_dimensions(DB, document, plan)
        return count
    return atomic_edit(DB, document, 'Hamdan - Automatic sheet dimensions', prepare, create)
