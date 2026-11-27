# -*- coding: utf-8 -*-
"""Setup and review windows for the Add Dimensions ribbon command."""
from __future__ import unicode_literals
import os

from pyrevit import DB, forms, revit
from System.Windows import RoutedEventHandler, Visibility
from System.Windows.Controls import CheckBox
from System.Windows.Controls.Primitives import ButtonBase
from hamdan_dimensioning import paper_offset
from hamdan_document_checks import collect
from hamdan_elements import safe_name, text_type
from hamdan_ui import Row, collection
from hamdan_sheet_dimensions import (DEFAULTS, PROFILES, SheetDimensionCancelled,
    options_for, collect_sheet_plan, apply_sheet_plan)


def layout(name):
    return os.path.join(os.path.dirname(__file__), name + '.xaml')


def style_name(style):
    return safe_name(style, lambda element: DB.Element.Name.GetValue(element))


def set_styles(box, document, styles):
    if not styles:
        raise ValueError('Load a linear dimension style into this project first.')
    styles = sorted(styles, key=style_name)
    default_id = document.GetDefaultElementTypeId(DB.ElementTypeGroup.LinearDimensionType)
    default_index = next((i for i, style in enumerate(styles) if style.Id == default_id), 0)
    box.ItemsSource = [style_name(style) for style in styles]
    box.SelectedIndex = default_index
    return styles


def numeric_input(box, label):
    try:
        return float(box.Text.strip().replace(',', '.'))
    except ValueError:
        box.Focus()
        box.SelectAll()
        raise ValueError('Enter a number for {}.'.format(label))


def with_progress(label, operation):
    with forms.ProgressBar(title='Hamdan - ' + label, cancellable=True, indeterminate=True) as bar:
        def tick():
            bar.update_progress(0, 1)
            if bar.cancelled:
                raise SheetDimensionCancelled('Cancelled. No dimensions were committed.')
        return operation(tick)


class PickSettingsWindow(forms.WPFWindow):
    def __init__(self, document, view, styles, manual):
        forms.WPFWindow.__init__(self, layout('hamdan_dimension_pick_settings'))
        self.result = None
        self.view = view
        self.styles = set_styles(self.style_box, document, styles)
        self.directions = ('Both', 'Horizontal', 'Vertical')
        self.modes = ('Overall', 'Chain')
        self.sides = ('Above / Left', 'Above / Right', 'Below / Left', 'Below / Right')
        for box, choices in ((self.direction_box, self.directions), (self.mode_box, self.modes), (self.side_box, self.sides)):
            box.ItemsSource = choices
            box.SelectedIndex = 0
        self.context_text.Text = '{} | 1:{}'.format(view.Name, view.Scale)
        self.pick_button.Content = 'Pick faces / edges' if manual else 'Pick elements'

    def pick_clicked(self, sender, args):
        try:
            offset = numeric_input(self.offset_box, 'paper offset')
            paper_offset(offset, self.view.Scale)
        except ValueError as error:
            self.input_error.Text = text_type(error)
            return
        direction = self.directions[self.direction_box.SelectedIndex]
        axes = ['Horizontal', 'Vertical'] if direction == 'Both' else [direction]
        self.result = (self.styles[self.style_box.SelectedIndex], axes,
                       self.modes[self.mode_box.SelectedIndex], self.sides[self.side_box.SelectedIndex], offset)
        self.Close()


class SheetDimensionWindow(forms.WPFWindow):
    def __init__(self, document, sheets, styles):
        forms.WPFWindow.__init__(self, layout('hamdan_sheet_dimension'))
        self.document = document
        self.batch = None
        self.method = None
        self.result = None
        self.styles = set_styles(self.style_box, document, styles)
        self.profile_box.ItemsSource = PROFILES
        self.profile_box.SelectedIndex = PROFILES.index(DEFAULTS['profile'])
        self.offset_box.Text = '{:g}'.format(DEFAULTS['offset_mm'])
        self.gap_box.Text = '{:g}'.format(DEFAULTS['row_gap_mm'])
        self.trim_box.Text = '{:g}'.format(DEFAULTS['end_detail_mm'])
        self.generic_box.IsChecked = DEFAULTS['include_generic_models']
        self.rows = []
        self.table.AddHandler(ButtonBase.ClickEvent, RoutedEventHandler(self.row_toggled))

        self.sheets = [
            Row(Sheet=sheet, Number=sheet.SheetNumber, Name=sheet.Name,
                ViewCount=sheet.GetAllViewports().Count) for sheet in sheets
        ]
        active = document.ActiveView
        self.active_sheet = next((row for row in self.sheets if active is not None and row.Sheet.Id == active.Id), None)
        self.refresh_sheets(self.active_sheet or (self.sheets[0] if len(self.sheets) == 1 else None))

    def run_with_progress(self, label, operation):
        # pyRevit pumps the dispatcher to receive progress-bar cancellation.
        self.IsEnabled = False
        try:
            return with_progress(label, operation)
        finally:
            self.IsEnabled = True

    def refresh_sheets(self, current):
        words = self.sheet_search.Text.lower().split()
        visible = [row for row in self.sheets
                   if all(word in (row.Number + ' ' + row.Name).lower() for word in words)]
        self.sheet_list.ItemsSource = collection(visible)
        self.sheet_list.SelectedItem = current if current in visible else None
        if self.sheet_list.SelectedItem is not None:
            self.sheet_list.ScrollIntoView(self.sheet_list.SelectedItem)
        self.sheet_matches.Text = '' if visible else 'No matching sheets.'
        self.sheet_changed(None, None)

    def search_changed(self, sender, args):
        if hasattr(self, 'sheets'):
            self.refresh_sheets(self.sheet_list.SelectedItem)

    def sheet_changed(self, sender, args):
        if not hasattr(self, 'sheets'):
            return
        row = self.sheet_list.SelectedItem
        self.preview_button.IsEnabled = row is not None
        self.input_error.Text = ''

    def settings_toggled(self, sender, args):
        self.settings_panel.Visibility = Visibility.Visible if self.settings_button.IsChecked else Visibility.Collapsed

    def input_changed(self, sender, args):
        if hasattr(self, 'input_error'):
            self.input_error.Text = ''

    def profile_changed(self, sender, args):
        if self.profile_box.SelectedIndex < 0 or not hasattr(self, 'profile_hint'):
            return
        profile = PROFILES[self.profile_box.SelectedIndex]
        self.profile_hint.Text = {
            'Auto by view': 'Plans: grid chains or wall spans. Elevations and sections: casework and furniture.',
            'Grids + overall': 'Dimension straight grids in plan views, with a separate overall span.',
            'Casework width + heights': 'Dimension visible casework and furniture in elevations, sections and details.',
        }[profile]
        self.gap_box.IsEnabled = profile != 'Casework width + heights'
        self.trim_box.IsEnabled = self.generic_box.IsEnabled = profile != 'Grids + overall'

    def preview_clicked(self, sender, args):
        selected = self.sheet_list.SelectedItem
        if selected is None:
            return
        self.input_error.Text = ''
        try:
            settings = options_for({
                'profile': PROFILES[self.profile_box.SelectedIndex],
                'offset_mm': numeric_input(self.offset_box, 'paper offset'),
                'row_gap_mm': numeric_input(self.gap_box, 'paper row gap') if self.gap_box.IsEnabled else DEFAULTS['row_gap_mm'],
                'end_detail_mm': numeric_input(self.trim_box, 'trim band') if self.trim_box.IsEnabled else DEFAULTS['end_detail_mm'],
                'include_generic_models': bool(self.generic_box.IsEnabled and self.generic_box.IsChecked),
            })
        except ValueError as error:
            self.input_error.Text = text_type(error)
            self.settings_button.IsChecked = True
            return
        try:
            style = self.styles[self.style_box.SelectedIndex]
            sheet = selected.Sheet
            self.batch = self.run_with_progress('Reading sheet views',
                lambda tick: collect_sheet_plan(DB, self.document, sheet, style.UniqueId, settings, tick))
        except Exception as error:
            self.input_error.Text = text_type(error)
            return
        self.rows = []
        for job in self.batch['jobs']:
            ready = job['status'] == 'Ready'
            count = len(job['groups'])
            summary = str(count) if ready else ('{} existing'.format(job['existing_count'])
                                                if job['status'] == 'Existing' else 'Skipped')
            self.rows.append(Row(Include=ready, Ready=ready, Job=job, View=job['view_name'],
                                 Target=job['target'], Count=count, Summary=summary))
        self.preview_context.Text = '{} | {}'.format(sheet.SheetNumber, sheet.Name)
        self.apply_error.Text = ''
        ready_count = sum(1 for row in self.rows if row.Ready)
        other_count = len(self.rows) - ready_count
        self.show_other.Content = 'Show existing and skipped ({})'.format(other_count)
        self.show_other.Visibility = Visibility.Visible if ready_count and other_count else Visibility.Collapsed
        self.show_other.IsChecked = ready_count == 0
        self.review_summary.Text = ('Uncheck any targets you want to leave out.' if ready_count
                                    else 'No new dimensions found. Select a row for details.')
        self.refresh_preview(None)
        self.setup_page.Visibility = Visibility.Collapsed
        self.review_page.Visibility = Visibility.Visible
        self.table.Focus()

    def refresh_preview(self, current):
        visible = [row for row in self.rows if row.Ready or self.show_other.IsChecked]
        self.table.ItemsSource = collection(visible)
        self.table.SelectedItem = current if current in visible else (visible[0] if visible else None)
        self.update_count()
        self.target_changed(None, None)

    def show_other_toggled(self, sender, args):
        if self.batch is not None:
            self.refresh_preview(self.table.SelectedItem)

    def update_count(self):
        count = sum(row.Count for row in self.rows if row.Ready and row.Include)
        self.apply_button.Content = ('Create {} dimension{}'.format(count, '' if count == 1 else 's')
                                     if count else 'Create dimensions')
        self.apply_button.IsEnabled = count > 0

    def row_toggled(self, sender, args):
        if isinstance(args.OriginalSource, CheckBox):
            self.update_count()

    def target_changed(self, sender, args):
        row = self.table.SelectedItem
        if row is None:
            self.detail_heading.Text = 'Target details'
            self.detail_text.Text = 'No targets found on this sheet.'
            return
        job = row.Job
        self.detail_heading.Text = job['rule']
        lines = []
        for group in job['groups']:
            positions = [record['position'] for record in group['records']]
            segments = ['{:.2f}'.format((end - start) * 304.8) for start, end in zip(positions, positions[1:])]
            lines.append('{}  |  {} mm'.format(group['axis'], ' + '.join(segments)))
        lines.extend(job['notes'])
        self.detail_text.Text = '\n'.join(lines) or ('Equivalent dimensions already exist.'
                                                     if job['status'] == 'Existing' else 'No usable references for this target.')

    def apply_clicked(self, sender, args):
        keys = [row.Job['key'] for row in self.rows if row.Ready and row.Include]
        if not keys:
            return
        self.apply_error.Text = ''
        try:
            count = self.run_with_progress('Creating dimensions',
                lambda tick: apply_sheet_plan(DB, self.document, self.batch, keys, tick))
        except Exception as error:
            self.apply_error.Text = text_type(error)
            return
        self.result = (count, self.batch['sheet'])
        self.Close()

    def back_clicked(self, sender, args):
        self.show_setup(False)

    def review_settings_clicked(self, sender, args):
        self.show_setup(True)

    def show_setup(self, show_settings):
        self.batch = None
        self.settings_button.IsChecked = show_settings
        self.review_page.Visibility = Visibility.Collapsed
        self.setup_page.Visibility = Visibility.Visible
        self.preview_button.Focus()

    def pick_faces_clicked(self, sender, args):
        self.method = 'faces'
        self.Close()

    def pick_elements_clicked(self, sender, args):
        self.method = 'elements'
        self.Close()


def linear_styles(document):
    collector = DB.FilteredElementCollector(document).OfClass(DB.DimensionType).WhereElementIsElementType()
    try:
        return [style for style in collector if style.StyleType == DB.DimensionStyleType.Linear]
    finally:
        collector.Dispose()


def run(document):
    sheets = sorted([sheet for sheet in collect(DB, document, cls=DB.ViewSheet)
                     if not sheet.IsPlaceholder and sheet.GetAllViewports().Count], key=lambda sheet: sheet.SheetNumber)
    if not sheets:
        raise ValueError('Place a plan, section, elevation or detail view on a sheet first.')
    window = SheetDimensionWindow(document, sheets, linear_styles(document))
    if window.active_sheet is not None:
        window.preview_clicked(None, None)
    window.ShowDialog()
    if window.result is not None:
        count, sheet_uid = window.result
        sheet = document.GetElement(sheet_uid)
        try:
            if document.ActiveView.Id != sheet.Id:
                revit.uidoc.RequestViewChange(sheet)
        except Exception:
            pass  # The dimensions are already committed.
        message = '{} dimension{} created on {}.'.format(count, '' if count == 1 else 's', sheet.SheetNumber)
        try:
            forms.toast(message, title='Hamdan - Add Dimensions')
        except Exception:
            forms.alert(message, title='Hamdan - Add Dimensions', warn_icon=False)
    return window.method
