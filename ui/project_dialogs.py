"""Project and test-item dialogs with isolated drafts and explicit save boundaries."""
from __future__ import annotations

from copy import deepcopy
import logging
import sqlite3
from uuid import uuid4
import pandas as pd
import streamlit as st

from services.project_config_service import get_project_template, list_template_items, INPUT_VALUE_TYPE_LABELS
from services.project_workspace_service import (
    save_project_details, save_single_test_item, change_project_status,
    remove_test_item, project_identity_locked,
)

MODAL_KEY = 'project_workspace_dialog'


def _plain(row):
    return {k: None if v is None or (not isinstance(v, (dict, list)) and pd.isna(v))
            else v.item() if callable(getattr(v, 'item', None)) else v
            for k, v in dict(row).items()}


def open_project_dialog(kind, template_id=None, item_id=None):
    # Historical callers must also enter the editor; no single-step status path.
    if kind in ('disable', 'restore'):
        kind = 'project'
    if kind == 'project' and template_id is None:
        kind = 'quick'
    if kind in ('quick', 'project') and template_id is None and item_id is None:
        from ui.project_setup_draft import open_saved_setup
        try:
            saved = open_saved_setup()
        except (ValueError, TypeError) as error:
            st.error(str(error))
            return
        except (sqlite3.Error, OSError):
            logging.exception('Could not read new-project draft')
            st.error('草稿暂时无法打开，请重试。')
            return
        if saved is not None:
            st.session_state[MODAL_KEY] = saved
            st.session_state['onboarding_open'] = False
            st.rerun()
    template = _plain(get_project_template(template_id)) if template_id is not None else {}
    if kind == 'quick':
        from ui.quick_project_setup import new_quick_setup_draft
        from services.onboarding_service import first_project_method
        draft = new_quick_setup_draft(first_project_method() or 'lj')
    elif kind == 'panel':
        draft = {'rows': [], 'stage': 'source'}
    elif kind in ('item', 'remove_item', 'quality'):
        items = list_template_items(template_id)
        matches = items[items.id == item_id] if item_id is not None else pd.DataFrame()
        draft = _plain(matches.iloc[0]) if not matches.empty else {
            'test_item_id': None, 'qc_method': template['default_qc_method'], 'input_value_type': 'raw',
            'unit_id': None, 'method_id': template['default_method_id'],
            'reagent_id': template['default_reagent_id'], 'level_count': template['default_level_count'],
            'target_statistics_mode': None,
            'target_n': 20, 'cv_limit': None, 'quality_target_source_text': '', 'notes': '',
        }
    else:
        draft = template or {'template_name': '', 'lab_instrument_id': None, 'qc_material_id': None,
            'default_reagent_id': None, 'default_qc_method': 'lj', 'default_method_id': None,
            'default_level_count': 1, 'project_group': '', 'notes': ''}
    if kind == 'item' and draft.get('target_statistics_mode') not in ('monthly', 'cumulative'):
        draft['target_statistics_mode'] = None
    st.session_state[MODAL_KEY] = dict(kind=kind, template_id=template_id, item_id=item_id,
        revision=template.get('revision_no'), draft=deepcopy(draft), initial=deepcopy(draft), token=uuid4().hex,
        discard=False, template_name=template.get('template_name', ''))
    if kind in ('quick', 'project') and template_id is None and item_id is None:
        st.session_state[MODAL_KEY]['creation_draft_id'] = uuid4().hex
    st.rerun()


def _finish(message=''):
    st.session_state.pop(MODAL_KEY, None)
    if message:
        st.session_state['project_workspace_notice'] = message
    st.session_state['project_table_version'] = st.session_state.get('project_table_version', 0) + 1
    st.rerun(scope='app')


def _key(ctx, field):
    key = 'project_draft_' + ctx['token'] + '_' + field
    if key not in st.session_state:
        st.session_state[key] = ctx['draft'].get(field)
    return key


def _text(ctx, field, label, *, multiline=False, **kwargs):
    ctx['draft'][field] = (st.text_area if multiline else st.text_input)(label, key=_key(ctx, field), **kwargs)


def _choice(ctx, field, label, frame, label_fields, *, disabled=False, optional=False):
    current = ctx['draft'].get(field)
    rows = {int(r['id']): r for r in frame.to_dict('records')
            if not r.get('is_disabled', 0) or r['id'] == current}
    if current not in rows:
        ctx['draft'][field] = None
    key = _key(ctx, field)
    if st.session_state[key] not in [None, *rows]:
        st.session_state[key] = None
    ctx['draft'][field] = st.selectbox(label, [None, *rows], key=key, disabled=disabled, filter_mode='fuzzy',
        placeholder='逐项设置' if optional else '请选择',
        format_func=lambda value: ('逐项设置' if optional else '请选择') if value is None else
        '｜'.join(str(rows[value].get(f) or '') for f in label_fields if rows[value].get(f)))


def _render_item_unit(ctx, tests, previous_item, units):
    from services.quality_applicability_service import item_unit_choices
    from services.unit_symbols import normalize_unit
    from ui.required_fields import required_field
    draft = ctx['draft']
    item_id = draft.get('test_item_id')
    item = next((row for row in tests.to_dict('records') if row['id'] == item_id), None)
    records = units.to_dict('records')
    default_id, suggestions = (item_unit_choices(item, records, draft.get('input_value_type', 'raw'))
                               if item else (None, ()))
    tracked = ctx.get('unit_for_test_id', previous_item)
    if tracked != item_id:
        # An explicit choice belongs to the previous analyte. Preserve choices
        # across ordinary reruns, inline registrations and reopened drafts.
        draft['unit_id'] = default_id
        st.session_state[_key(ctx, 'unit_id')] = default_id
    ctx['unit_for_test_id'] = item_id
    with required_field(_key(ctx, 'unit_id'), missing=not st.session_state.get(_key(ctx, 'unit_id')),
                        message='请选择单位。'):
        _choice(ctx, 'unit_id', '单位 *', units, ['symbol', 'unit_name'])
    selected = next((r['symbol'] for r in records if r['id'] == draft.get('unit_id')), None)
    if suggestions and (not selected or normalize_unit(selected) not in {normalize_unit(v) for v in suggestions}):
        st.caption('该检验项目的质量标准列有 ' + '、'.join(suggestions) + '，请按检测方法核对单位。')
    return item


def _qc_choices(ctx, *, defaults=False):
    draft = ctx['draft']
    field = 'default_qc_method' if defaults else 'qc_method'
    count_field = 'default_level_count' if defaults else 'level_count'
    kind_key = 'project_kind_' + ctx['token']
    if kind_key not in st.session_state:
        st.session_state[kind_key] = '多水平' if draft[field] == 'zscore' else '单水平'
    kind = st.radio('默认质控方法' if defaults else '质控方法', ['单水平', '多水平'],
        format_func=lambda value: '单水平（L-J）' if value == '单水平' else '多水平法',
        horizontal=True, key=kind_key)
    if kind == '多水平':
        draft[field] = 'zscore'
        key = _key(ctx, count_field)
        if st.session_state[key] not in (2, 3):
            st.session_state[key] = 2
        draft[count_field] = st.selectbox('质控水平数', [2, 3], key=key)
    else:
        instant_key = 'project_instant_' + ctx['token']
        if instant_key not in st.session_state:
            st.session_state[instant_key] = draft[field] == 'instant'
        use_instant = st.checkbox('使用即时法', key=instant_key,
            help='质控结果较少、尚未建立均值和标准差时，可选择即时法。')
        draft[field] = 'instant' if use_instant else 'lj'
        draft[count_field] = 1
        if draft[field] == 'instant':
            st.caption('累计 3 个有效结果后开始即时法判断；达到 20 个后，可确认转入 L-J法。')
        else:
            st.caption('可用本批质控结果建立均值和标准差，也可使用经确认的均值和标准差。')


def _cancel(ctx):
    from ui.project_setup_draft import remember_setup_inputs
    remember_setup_inputs(ctx)
    relation_dirty = any(isinstance(value, dict) and value.get('values') != value.get('initial')
                         for key, value in ctx.items() if key.endswith('_editor'))
    if ctx['draft'] != ctx['initial'] or relation_dirty:
        ctx['discard'] = True
        st.rerun()
    _finish()


def _render_discard(ctx):
    from ui.project_setup_draft import is_new_project_setup, render_save_setup_draft, clear_saved_setup
    st.warning('本次填写尚未保存。')
    if is_new_project_setup(ctx):
        left, middle, right = st.columns([1, 1.5, 1])
        with middle:
            render_save_setup_draft(ctx)
    else:
        left, right = st.columns(2)
    if left.button('继续编辑', type='primary', key='project_continue_edit'):
        ctx['discard'] = False
        ctx['restore_setup_draft_widgets'] = True
        st.rerun()
    if right.button('放弃修改', key='project_discard_changes'):
        try:
            clear_saved_setup(ctx)
        except (ValueError, sqlite3.Error, OSError):
            logging.exception('Could not clear new-project draft')
            st.error('草稿未能删除，请重试。')
            return
        _finish()


def _render_catalogue_picker(ctx):
    from services.product_directory_service import list_catalog_product_choices
    from ui.product_directory import _product_table
    from services.qc_product_display_service import product_choice_label, product_concentration_caption
    if st.button('从产品名录选择', key='project_catalogue_open'):
        ctx['catalogue_open'] = not ctx.get('catalogue_open', False)
    if not ctx.get('catalogue_open'):
        return
    with st.container(border=True):
        st.caption('产品名录用于带入厂家、货号和浓度资料。可按编号、名称或浓度查找；实际批号在新增批次时选择。')
        query = st.text_input('搜索名录产品', key='project_catalogue_query_' + ctx['token'])
        matches = list_catalog_product_choices(query=query)
        if matches.empty:
            st.info('没有找到产品，请换名称或编号搜索。也可展开下方“补充基础资料”，选择“质控品产品”登记。')
            return
        st.dataframe(_product_table(matches), hide_index=True,
                     width='stretch', height=210)
        choices = {int(row['product_id']): row for row in matches.to_dict('records')}
        key = 'project_catalogue_product_' + ctx['token']
        if st.session_state.get(key) not in choices:
            st.session_state[key] = None
        selected = st.selectbox('选择目录产品', [None, *choices], key=key, filter_mode='fuzzy',
            format_func=lambda value: '请选择' if value is None else product_choice_label(choices[value]))
        if selected is not None:
            concentration = product_concentration_caption(choices[selected])
            if concentration:
                st.caption(concentration)
        if st.button('使用此目录产品', key='project_catalogue_use', disabled=selected is None):
            ctx['draft']['qc_material_id'] = selected
            st.session_state[_key(ctx, 'qc_material_id')] = selected
            ctx['catalogue_open'] = False
            st.rerun()


def _render_project_form(ctx):
    from services.master_data_service import list_lab_instruments, list_qc_materials, list_reagents, list_methods
    from ui.project_dependencies import project_dependency_pending, render_project_dependencies
    from ui.qc_product_choice import render_pending_product_relation_notice
    st.subheader('编辑项目' if ctx['template_id'] else '新建项目')
    if ctx['initial'].get('is_disabled'):
        _render_disabled_project(ctx)
        return
    locked = ctx['template_id'] is not None and project_identity_locked(ctx['template_id'])
    dependency_pending = project_dependency_pending(ctx)
    switch_requested = ctx['template_id'] is None and st.button('单检验项目快捷设置', key='group_use_quick', disabled=dependency_pending)
    _text(ctx, 'template_name', '项目名称 *')
    if not locked:
        _render_catalogue_picker(ctx)
    left, right = st.columns(2)
    with left:
        _choice(ctx, 'lab_instrument_id', '仪器 *', list_lab_instruments(include_disabled=True), ['display_name'], disabled=locked)
        _choice(ctx, 'default_reagent_id', '默认试剂 *', list_reagents(include_disabled=True), ['generic_name', 'trade_name'])
    with right:
        _choice(ctx, 'default_method_id', '默认方法学', list_methods(include_disabled=True), ['method_name'], optional=True)
    from ui.qc_product_choice import render_product_choice
    reviewed = render_product_choice(ctx, reagent_id=ctx['draft']['default_reagent_id'],
        lab_instrument_id=ctx['draft']['lab_instrument_id'], method_id=ctx['draft']['default_method_id'],
        locked=locked or dependency_pending, allow_relation_edit=not dependency_pending)
    if locked:
        st.caption('已添加检验项目或批次；更换仪器或质控品需新建项目。')
    _text(ctx, 'project_group', '分组', placeholder='例如：血筛、生化、分子')
    _qc_choices(ctx, defaults=True)
    st.caption('所选默认方法将预填到新添加的检验项目中。')
    _text(ctx, 'notes', '项目备注', multiline=True)
    registration_open = render_project_dependencies(ctx, kind='project', locked_identity=locked)
    relation_pending = render_pending_product_relation_notice(ctx)
    if ctx['template_id'] is None and not reviewed:
        st.info('请先核对所选质控品是否适用，完成“确认所选质控品”后即可保存项目。')
    from ui.project_setup_draft import render_save_setup_draft, clear_saved_setup
    render_save_setup_draft(ctx, disabled=registration_open or relation_pending)
    cancel, save = st.columns(2)
    if cancel.button('取消', key='project_dialog_cancel', disabled=registration_open):
        _cancel(ctx)
    if save.button('保存项目', type='primary', key='project_dialog_save',
                   disabled=registration_open or relation_pending or (ctx['template_id'] is None and not reviewed)):
        try:
            from database import atomic_write
            with atomic_write():
                tid = save_project_details(ctx['draft'], template_id=ctx['template_id'], expected_revision=ctx['revision'])
                clear_saved_setup(ctx)
        except ValueError as exc:
            st.error(str(exc))
        except (sqlite3.Error, OSError):
            logging.exception('Could not save project settings')
            st.error('项目保存失败，请重试。')
        else:
            st.session_state['workspace_project_id'] = tid
            st.session_state['home_selected_project_id'] = tid
            st.session_state['v11_selected_template_id'] = tid
            _finish('项目已保存，请添加检验项目。' if not ctx['template_id'] else '项目资料已保存。')
    if ctx['template_id'] is not None:
        st.divider()
        if ctx['draft'] != ctx['initial']:
            st.caption('如需保留本次修改，请先保存再停用。')
        if st.button('停用项目', key='project_editor_disable', disabled=registration_open or relation_pending):
            _begin_project_status(ctx, disabled=True)
    if switch_requested:
        from ui.quick_project_setup import request_setup_mode
        request_setup_mode(ctx, 'quick')


def _render_disabled_project(ctx):
    saved = ctx['initial']
    st.info('项目已停用。恢复后请重新确认项目设置。')
    for field, label in [('template_name', '项目名称'), ('instrument_name', '仪器'),
                         ('qc_material_name', '质控品'), ('default_reagent_name', '默认试剂'),
                         ('project_group', '分组'), ('notes', '项目备注')]:
        st.write(f'{label}：{saved.get(field) or "未填写"}')
    cancel, restore = st.columns(2)
    if cancel.button('取消', key='project_dialog_cancel'):
        _finish()
    if restore.button('恢复项目', key='project_editor_restore'):
        _begin_project_status(ctx, disabled=False)


def _begin_project_status(ctx, *, disabled):
    ctx['status_confirmation'] = dict(
        template_id=ctx['template_id'], revision=ctx['revision'],
        saved_name=ctx['initial']['template_name'], editor_token=ctx['token'],
        disabled=disabled, step='reason' if disabled else 'restore',
        reason='', first_confirmed=False, token=uuid4().hex,
    )
    st.rerun()


def _render_project_status_confirmation(ctx):
    confirmation = ctx['status_confirmation']
    if (confirmation['template_id'] != ctx['template_id'] or
            confirmation['revision'] != ctx['revision'] or confirmation['editor_token'] != ctx['token']):
        ctx.pop('status_confirmation', None)
        st.rerun()
    disabled = confirmation['disabled']
    st.subheader(('停用项目' if disabled else '恢复项目') + '：' + confirmation['saved_name'])
    st.info('原有批次、检测结果和报告仍可查询。')
    if disabled and ctx['draft'] != ctx['initial']:
        st.caption('此次操作只停用项目，编辑页面尚未保存的内容仍需另行保存。')
    if disabled and confirmation['step'] == 'reason':
        confirmation['reason'] = st.text_input('停用原因 *', value=confirmation['reason'],
            key='project_disable_reason_' + confirmation['token'])
        cancel, first = st.columns(2)
        if cancel.button('取消，返回编辑', type='primary', key='project_status_cancel'):
            ctx.pop('status_confirmation', None)
            st.rerun()
        if first.button('确认停用', key='project_disable_first_confirm'):
            if not confirmation['reason'].strip():
                st.error('请填写停用原因。')
            else:
                confirmation['reason'] = confirmation['reason'].strip()
                confirmation['first_confirmed'] = True
                confirmation['step'] = 'final'
                st.rerun()
        return
    if disabled and not (confirmation['step'] == 'final' and confirmation['first_confirmed'] and confirmation['reason']):
        confirmation.update(step='reason', first_confirmed=False)
        st.rerun()
    if disabled:
        st.warning('请再次确认停用。停用后不能继续在此项目下新增检测。')
        st.write('停用原因：' + confirmation['reason'])
    else:
        st.caption('恢复后请重新确认项目设置。')
    cancel, final = st.columns(2)
    if cancel.button('取消，返回编辑', type='primary', key='project_status_cancel'):
        ctx.pop('status_confirmation', None)
        st.rerun()
    button_key = 'project_disable_final_confirm_' + confirmation['token'] if disabled else 'project_restore_confirm'
    if final.button('再次确认停用' if disabled else '确认恢复', key=button_key):
        try:
            change_project_status(confirmation['template_id'], expected_revision=confirmation['revision'],
                                  disabled=disabled, reason=confirmation['reason'])
        except ValueError as exc:
            st.error(str(exc))
        else:
            if disabled:
                st.session_state.pop('workspace_project_id', None)
            _finish('项目已停用。' if disabled else '项目已恢复，请重新确认项目设置。')


def _render_item_form(ctx):
    from services.master_data_service import list_test_items, list_units, list_methods, list_reagents
    from ui.project_dependencies import project_dependency_pending, render_project_dependencies
    from ui.qc_product_choice import render_pending_product_relation_notice
    st.subheader('编辑检验项目' if ctx['item_id'] else '添加检验项目')
    st.caption(ctx['template_name'])
    tests = list_test_items(include_disabled=True)
    previous_item = ctx['draft'].get('test_item_id')
    _choice(ctx, 'test_item_id', '检验项目 *', tests, ['chinese_name', 'abbreviation', 'aliases'])
    left, right = st.columns(2)
    with left:
        _choice(ctx, 'method_id', '方法学 *', list_methods(include_disabled=True), ['method_name'])
        _render_item_unit(ctx, tests, previous_item, list_units(include_disabled=True))
    with right:
        _choice(ctx, 'reagent_id', '试剂 *', list_reagents(include_disabled=True), ['generic_name', 'trade_name'])
        ctx['draft']['input_value_type'] = st.selectbox('输入值类型', list(INPUT_VALUE_TYPE_LABELS),
            format_func=INPUT_VALUE_TYPE_LABELS.get, key=_key(ctx, 'input_value_type'))
    _qc_choices(ctx)
    from ui.qc_product_choice import render_product_choice
    template = dict(get_project_template(ctx['template_id']))
    ctx['draft']['qc_material_id'] = template['qc_material_id']
    render_product_choice(ctx, reagent_id=ctx['draft']['reagent_id'], lab_instrument_id=template['lab_instrument_id'],
        test_item_id=ctx['draft']['test_item_id'], method_id=ctx['draft']['method_id'], locked=True,
        prefix='item_product_' + ctx['token'], allow_relation_edit=not project_dependency_pending(ctx))
    if ctx['draft']['qc_method'] == 'instant':
        ctx['draft']['target_n'] = 20
    else:
        ctx['draft']['target_n'] = st.number_input('建立均值和标准差所需数据点数', min_value=5, max_value=20, step=1, key=_key(ctx, 'target_n'))
    from ui.target_statistics import render_target_statistics_mode
    ctx['draft']['target_statistics_mode'] = render_target_statistics_mode(ctx['draft'].get('target_statistics_mode'),
        key=_key(ctx, 'target_statistics_mode'))
    if ctx['draft']['test_item_id']:
        from ui.quality_applicability import render_draft_standard_preview
        render_draft_standard_preview(ctx['draft'])
    _text(ctx, 'notes', '备注', multiline=True)
    registration_open = render_project_dependencies(ctx, kind='item')
    relation_pending = render_pending_product_relation_notice(ctx)
    cancel, save = st.columns(2)
    if cancel.button('取消', key='project_dialog_cancel', disabled=registration_open):
        _cancel(ctx)
    if save.button('保存检验项目并设置质量要求', type='primary', key='project_item_save',
                   disabled=registration_open or relation_pending or not ctx['draft']['target_statistics_mode']):
        try:
            iid = save_single_test_item(ctx['template_id'], ctx['draft'], expected_revision=ctx['revision'], item_id=ctx['item_id'])
        except (ValueError, TypeError) as exc:
            st.error(str(exc))
        else:
            st.session_state[f"workspace_item_{ctx['template_id']}"] = iid
            # The next app run renders one new dialog, never a nested dialog.
            st.session_state['pending_project_quality_item'] = (ctx['template_id'], iid)
            _finish('检验项目已保存，请设置质量目标。')


_PANEL_FIELDS = {'unit_id': '单位', 'method_id': '方法学', 'reagent_id': '试剂', 'qc_method': '质控方法',
                 'input_value_type': '输入值类型', 'level_count': '水平数', 'target_n': '参数建立点数',
                 'target_statistics_mode': '均值和SD统计方式'}


def _panel_reference_options():
    from services.master_data_service import list_units, list_methods, list_reagents
    from services.project_config_service import QC_METHOD_LABELS
    from ui.target_statistics import STATISTICS_MODE_LABELS
    options = {'qc_method': QC_METHOD_LABELS, 'input_value_type': INPUT_VALUE_TYPE_LABELS,
               'target_statistics_mode': STATISTICS_MODE_LABELS}
    for field, frame, names in [('unit_id', list_units(), ['symbol']), ('method_id', list_methods(), ['method_name']),
                                ('reagent_id', list_reagents(), ['generic_name', 'trade_name', 'manufacturer_name'])]:
        options[field] = {int(r['id']): '｜'.join(str(r.get(name) or '') for name in names if r.get(name))
                          for r in frame.to_dict('records')}
    return options


def _panel_values(ctx, template, options):
    values = ctx.setdefault('panel_defaults', dict(unit_id=None, method_id=template['default_method_id'],
        reagent_id=template['default_reagent_id'], qc_method=template['default_qc_method'],
        input_value_type='raw', level_count=int(template['default_level_count']), target_n=20,
        target_statistics_mode=None))
    for field, label in _PANEL_FIELDS.items():
        key = 'panel_default_' + ctx['token'] + '_' + field
        if field == 'target_statistics_mode':
            from ui.target_statistics import render_target_statistics_mode
            values[field] = render_target_statistics_mode(values.get(field), key=key, required=False)
        elif field in options:
            choices = options[field]
            current = values.get(field)
            values[field] = st.selectbox(label, [None, *choices], index=[None, *choices].index(current) if current in choices else 0,
                format_func=lambda value, choices=choices: '逐项选择' if value is None else choices[value], key=key)
        else:
            values[field] = st.number_input(label, min_value=1 if field == 'level_count' else 5,
                max_value=3 if field == 'level_count' else 20, value=int(values[field]), step=1, key=key)
    st.caption('请逐项选择质控方法。即时法达到20个有效结果后可人工转入L-J。')
    return dict(values)


def _render_panel_source(ctx, template, options):
    from services.project_config_service import list_project_templates, template_item_rows, preview_panel_items
    from services.master_data_service import list_test_items
    source_key = 'panel_source_' + ctx['token']
    if ctx.pop('panel_choose_tests', False):
        st.session_state[source_key] = '选择检验项目'
    source = st.radio('怎样添加检验项目', ['已有项目', '质控品适用检验项目', '选择检验项目', '导入配置清单'],
                      horizontal=True, key='panel_source_' + ctx['token'],
                      format_func=lambda value: {'已有项目': '从已有项目复制', '质控品适用检验项目': '从质控品的项目清单选择',
                                                 '选择检验项目': '自行选择检验项目', '导入配置清单': '上传配置文件'}[value])
    candidates = []
    if source == '已有项目':
        templates = list_project_templates()
        names = {int(r['id']): r['template_name'] for r in templates.to_dict('records') if int(r['id']) != ctx['template_id']}
        chosen = st.selectbox('从哪个项目复制', [None, *names], format_func=lambda value: '请选择' if value is None else names[value],
                              key='panel_source_template_' + ctx['token'])
        if not names:
            st.info('没有其他项目可复制。点击“自行选择检验项目”，从检验项目名录中选择。')
            if st.button('自行选择检验项目', key='panel_no_source_choose_' + ctx['token']):
                ctx['panel_choose_tests'] = True
                st.rerun()
        if chosen:
            candidates = template_item_rows(chosen)
            st.caption('复制将带入检验项目的检测设置，便于建立相似项目。请核对方法、单位和结果类型，保存后逐项确认质量要求。')
    elif source == '导入配置清单':
        file = st.file_uploader('项目配置 XLSX', type=['xlsx'], key='panel_source_file_' + ctx['token'])
        if file:
            from services.project_config_io_service import preview_panel_import_rows
            try:
                candidates = preview_panel_import_rows(ctx['template_id'], file.getvalue())
            except ValueError as exc:
                st.error(str(exc))
    else:
        tests = list_test_items()
        if source == '质控品适用检验项目':
            from services.product_directory_service import get_product_relationships
            coverage = get_product_relationships(int(template['qc_material_id']))['coverage']
            ids = {int(row['test_item_id']) for row in coverage if not row.get('is_disabled')}
            tests = tests[tests.id.isin(ids)]
            if tests.empty:
                st.info('此质控品还没有已登记的检验项目清单。点击“自行选择检验项目”，再核对本次试剂和质控品是否适用。')
                if st.button('自行选择检验项目', key='panel_no_coverage_choose_' + ctx['token']):
                    ctx['panel_choose_tests'] = True
                    st.rerun()
        names = {int(r['id']): str(r['chinese_name']) + ('｜' + str(r['standard_code']) if r.get('standard_code') else '')
                 for r in tests.to_dict('records')}
        selected = st.multiselect('本次检验项目', list(names), format_func=names.get,
            default=list(names) if source == '质控品适用检验项目' else [], key='panel_source_tests_' + source + ctx['token'])
        with st.expander('本次新增项的初始设置', expanded=True):
            defaults = _panel_values(ctx, template, options)
        candidates = [dict(test_item_id=tid, **defaults) for tid in selected]
    if candidates and source in ('已有项目', '导入配置清单'):
        indices = list(range(len(candidates)))
        selected = st.multiselect('本次带入项目', indices, default=indices,
            format_func=lambda i: str(candidates[i].get('test_item_name') or candidates[i]['test_item_id']) + '｜' +
                str(options['qc_method'].get(candidates[i]['qc_method'], '')) + '｜' +
                str(options['input_value_type'].get(candidates[i]['input_value_type'], '')),
            key='panel_candidate_selection_' + ctx['token'] + str(source) + str([r['test_item_id'] for r in candidates]))
        candidates = [candidates[i] for i in selected]
    cancel, preview = st.columns(2)
    from ui.project_dependencies import render_project_dependencies
    registration_open = render_project_dependencies(ctx, kind='panel')
    if not candidates:
        instruction = {
            '已有项目': '请在“从哪个项目复制”选择来源项目，并在“本次带入项目”中至少选择一项。',
            '导入配置清单': '请在“项目配置 XLSX”上传有效配置文件，并在“本次带入项目”中至少选择一项。',
            '质控品适用检验项目': '请在“本次检验项目”中至少选择一项；没有清单时，点击“自行选择检验项目”。',
            '选择检验项目': '请在“本次检验项目”中至少选择一项。',
        }[source]
        st.info(instruction)
    if cancel.button('取消', key='panel_source_cancel', disabled=registration_open):
        _finish()
    if preview.button('预览整组带入', type='primary', disabled=not candidates or registration_open, key='panel_source_preview'):
        try:
            if source in ('选择检验项目', '质控品适用检验项目') and defaults.get('unit_id') is None:
                from services.master_data_service import list_units
                from services.quality_applicability_service import item_unit_choices
                units = list_units().to_dict('records')
                by_id = {row['id']: row for row in tests.to_dict('records')}
                for row in candidates:
                    row['unit_id'], _ = item_unit_choices(by_id[row['test_item_id']], units, row['input_value_type'])
            prepared = preview_panel_items(ctx['template_id'], candidates, expected_revision=ctx['revision'])
            if prepared['errors']:
                raise ValueError('\n'.join(prepared['errors']))
        except (ValueError, TypeError) as exc:
            st.error(str(exc))
        else:
            ctx['draft'] = dict(rows=prepared['rows'], stage='edit')
            ctx['panel_preview'] = prepared
            ctx['editor_version'] = 0
            st.rerun()


def _panel_frame(rows, options):
    import json
    display = []
    for row in rows:
        try:
            review = json.loads(row.get('quality_review_json') or '{}')
        except (TypeError, ValueError):
            review = {}
        current = {'行标识': row['row_key'], '检验项目': row.get('test_item_name', ''),
                   '质量要求': '已确认，修改后请重新设置' if review.get('status') == 'confirmed' else '请分别设置质量要求',
                   '备注': row.get('notes', '')}
        for field, label in _PANEL_FIELDS.items():
            current[label] = options[field].get(row.get(field), None if field == 'target_statistics_mode' else '') if field in options else row.get(field)
        display.append(current)
    return pd.DataFrame(display)


def _panel_edited_rows(edited, original, options):
    originals = {row['row_key']: row for row in original}
    rows = []
    for shown in edited.to_dict('records'):
        row = dict(originals[shown['行标识']])
        for field, label in _PANEL_FIELDS.items():
            value = shown[label]
            row[field] = next((key for key, text in options[field].items() if text == value), None) if field in options else value
        row['notes'] = shown.get('备注') or ''
        rows.append(row)
    return rows


def _render_panel_form(ctx):
    from services.project_config_service import preview_panel_defaults, save_panel_items
    st.subheader('整组添加检验项目')
    st.caption(ctx['template_name'])
    template, options = _plain(get_project_template(ctx['template_id'])), _panel_reference_options()
    from ui.workflow_steps import render_workflow_step
    if ctx['draft']['stage'] == 'source':
        render_workflow_step(1, 2, '选择检验项目', '选择本次添加的检验项目，再点击“预览整组带入”检查检测设置。')
        _render_panel_source(ctx, template, options)
        return
    render_workflow_step(2, 2, '检查并保存检验项目', '检查各项目的方法、试剂、单位和统计方式，保存后分别填写质量要求。')
    prepared = ctx['panel_preview']
    st.info(f"本次新增 {prepared['added_count']} 项，保留已有 {prepared['retained_count']} 项。请在表中修改方法、单位或试剂，保存后分别设置质量要求。")
    entries = pd.DataFrame(prepared['entries'])
    if not entries.empty:
        with st.expander('带入清单'):
            st.dataframe(entries[['test_item_name', 'message']].rename(columns={'test_item_name': '检验项目', 'message': '处理结果'}),
                         hide_index=True, width='stretch')
    columns = {'行标识': None}
    for field, choices in options.items():
        if field == 'target_statistics_mode':
            from ui.target_statistics import STATISTICS_MODE_HELP
            columns[_PANEL_FIELDS[field]] = st.column_config.SelectboxColumn(_PANEL_FIELDS[field],
                options=list(choices.values()), required=True, help=STATISTICS_MODE_HELP)
        else:
            columns[_PANEL_FIELDS[field]] = st.column_config.SelectboxColumn(_PANEL_FIELDS[field], options=['', *choices.values()])
    columns['水平数'] = st.column_config.NumberColumn('水平数', min_value=1, max_value=3, step=1)
    columns['参数建立点数'] = st.column_config.NumberColumn('参数建立点数', min_value=5, max_value=20, step=1)
    edited = st.data_editor(_panel_frame(ctx['draft']['rows'], options), hide_index=True, width='stretch',
        disabled=['行标识', '检验项目', '质量要求'], column_config=columns,
        key='panel_rows_' + ctx['token'] + '_' + str(ctx['editor_version']))
    ctx['draft']['rows'] = _panel_edited_rows(edited, ctx['draft']['rows'], options)
    from ui.qc_product_choice import render_panel_product_review
    render_panel_product_review(ctx, template)
    with st.expander('为选中项目统一设置'):
        names = {row['row_key']: row.get('test_item_name', '') for row in ctx['draft']['rows']}
        selected = st.multiselect('选择项目', list(names), format_func=names.get, key='panel_bulk_rows_' + ctx['token'])
        fields = st.multiselect('选择需要统一修改的内容', list(_PANEL_FIELDS), format_func=_PANEL_FIELDS.get, key='panel_bulk_fields_' + ctx['token'])
        values = _panel_values(ctx, template, options)
        overwrite = st.checkbox('同时替换所选内容的原填写', key='panel_bulk_overwrite_' + ctx['token'])
        if not selected or not fields:
            missing = []
            if not selected:
                missing.append('在“选择项目”中至少选择一项')
            if not fields:
                missing.append('在“选择需要统一修改的内容”中至少选择一项')
            st.caption('请先' + '，并'.join(missing) + '。')
        if st.button('预览统一设置', disabled=not selected or not fields, key='panel_bulk_preview'):
            ctx['bulk_preview'] = preview_panel_defaults(ctx['draft']['rows'], values,
                selected_row_keys=selected, fields=fields, overwrite=overwrite)
            ctx['bulk_preview']['original_rows'] = [dict(row) for row in ctx['draft']['rows']]
        proposed = ctx.get('bulk_preview')
        if proposed:
            changes = [{ '检验项目': c['test_item_name'], '修改内容': _PANEL_FIELDS[c['field']],
                         '原填写': str(options.get(c['field'], {}).get(c['before'], c['before']) or '未填写'),
                         '改为': str(options.get(c['field'], {}).get(c['after'], c['after']) or '未填写')}
                       for c in proposed['changes']]
            st.dataframe(pd.DataFrame(changes), hide_index=True, width='stretch')
            yes, no = st.columns(2)
            if yes.button('应用以上设置', key='panel_bulk_apply'):
                if ctx['draft']['rows'] != proposed['original_rows']:
                    ctx.pop('bulk_preview', None)
                    st.error('表格内容已经修改，请再次点击“预览统一设置”。')
                else:
                    ctx['draft']['rows'] = proposed['rows']
                    ctx.pop('bulk_preview', None)
                    ctx['editor_version'] += 1
                    st.rerun()
            if no.button('取消统一设置', key='panel_bulk_cancel'):
                ctx.pop('bulk_preview', None)
                st.rerun()
    from ui.project_dependencies import render_project_dependencies
    registration_open = render_project_dependencies(ctx, kind='panel')
    cancel, save = st.columns(2)
    if cancel.button('取消', key='panel_edit_cancel', disabled=registration_open):
        _cancel(ctx)
    missing_statistics = [row.get('test_item_name') or str(row['test_item_id']) for row in ctx['draft']['rows']
                          if row.get('target_statistics_mode') not in ('monthly', 'cumulative')]
    if missing_statistics:
        st.error('请选择以下项目的均值和SD统计方式：' + '、'.join(missing_statistics))
    if save.button('保存整组项目', type='primary', key='panel_save', disabled=registration_open or bool(missing_statistics)):
        try:
            result = save_panel_items(ctx['template_id'], ctx['draft']['rows'], expected_revision=ctx['revision'])
        except (TypeError, ValueError) as exc:
            st.error(str(exc))
        else:
            _finish(f"已保存 {result['saved_count']} 项。请分别设置质量要求，然后点击“确认项目设置”。")


def _render_confirmation(ctx):
    if ctx['kind'] != 'remove_item':
        st.error('请从编辑项目中选择停用或恢复。')
        if st.button('关闭', key='project_unsupported_confirmation_close'):
            _finish()
        return
    label = '移除检验项目'
    name = ctx['draft'].get('test_item_name')
    st.subheader(f'{label}：{name}')
    st.info('原有批次、检测结果和报告仍可查询。')
    reason = st.text_input('原因', key='project_confirm_reason')
    cancel, confirm = st.columns(2)
    if cancel.button('取消', type='primary', key='project_confirm_cancel'):
        _finish()
    if confirm.button('确认' + label, key='project_confirm_apply'):
        try:
            if not reason.strip():
                raise ValueError('请填写移除原因。')
            remove_test_item(ctx['template_id'], ctx['item_id'], expected_revision=ctx['revision'], reason=reason)
        except ValueError as exc:
            st.error(str(exc))
        else:
            _finish(label + '已完成。')


@st.dialog('项目设置', width='large', dismissible=False)
def render_project_dialog():
    ctx = st.session_state.get(MODAL_KEY)
    if not ctx:
        return
    from ui.project_dependencies import apply_project_dependency_saved
    from ui.project_setup_draft import restore_setup_inputs
    restore_setup_inputs(ctx)
    apply_project_dependency_saved(ctx)
    if ctx['discard']:
        _render_discard(ctx)
    elif ctx.get('setup_mode_switch'):
        from ui.quick_project_setup import render_setup_mode_switch
        render_setup_mode_switch(ctx)
    elif ctx.get('status_confirmation'):
        _render_project_status_confirmation(ctx)
    elif ctx['kind'] == 'quick':
        from ui.quick_project_setup import render_quick_project_setup
        render_quick_project_setup(ctx)
    elif ctx['kind'] == 'project':
        _render_project_form(ctx)
    elif ctx['kind'] == 'item':
        _render_item_form(ctx)
    elif ctx['kind'] == 'panel':
        _render_panel_form(ctx)
    elif ctx['kind'] == 'quality':
        from ui.quality_targets import render_adoption
        st.subheader('质量目标 · ' + str(ctx['draft'].get('test_item_name', '')))
        render_adoption('project', ctx['item_id'], embedded=True)
        if st.button('返回项目', key='project_quality_close'):
            _finish()
    else:
        _render_confirmation(ctx)


def render_pending_project_dialog():
    pending = st.session_state.pop('pending_project_quality_item', None)
    if pending:
        open_project_dialog('quality', pending[0], pending[1])
    if st.session_state.get(MODAL_KEY):
        render_project_dialog()
