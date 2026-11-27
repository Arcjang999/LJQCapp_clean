"""Select shipped clinical identities, adopt sources and confirm new batches."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from database import get_connection
from services.master_data_service import list_test_items, list_units, create_method
from services.project_config_service import (
    create_project_template, save_template_items, list_template_items, activate_project_template,
    create_lot_config_from_template, list_lot_config_items, save_lot_item_levels, activate_lot_config,
)
from services.quality_target_service import item_context, adopt_requirement, decode
from services.quality_review_service import standard_candidates, validate_project_quality
from tests.project_management_v11_smoke_test import TemporaryDatabaseContext, _seed_v11_configuration_dependencies
from tests.instant_v12_integration_smoke_test import rejected
from tests.quality_review_fixtures import confirm_fixture_product_choice


# Assertions are independent of the identity mapping data file.
CASES = [
    ('1101804A', '免疫球蛋白G测定', 'wst403-2024-042', 'g/L', 'immunoassay', '血清'),
    ('1200604A', '促甲状腺激素测定', 'wst403-2024-055', 'mU/L', 'immunoassay', '血清'),
    ('1600104A', '甲胎蛋白测定', 'wst403-2024-072', 'ng/mL', 'immunoassay', '血清'),
    ('1700404A', '肌酐测定', 'wst403-2024-009', 'μmol/L', 'clinical_chemistry', '血清'),
    ('1400605A', '钾离子测定', 'wst403-2024-001', 'mmol/L', 'clinical_chemistry', '血清'),
    ('1500104A', '丙氨酸氨基转移酶测定', 'wst403-2024-021', 'U/L', 'clinical_chemistry', '血清'),
    ('0500103A', '凝血酶原时间检测', 'wst406-2024-pt', 's', 'coagulation', '血浆'),
    ('0500203A', '活化部分凝血活酶时间检测', 'wst406-2024-aptt', 's', 'coagulation', '血浆'),
    ('0500403A', '纤维蛋白原检测', 'wst406-2024-fib', 'g/L', 'coagulation', '血浆'),
    ('0500303A', '凝血酶时间检测', 'wst406-2024-tt', 's', 'coagulation', '血浆'),
]


def context(case):
    return dict(technique=case[4], specimen=case[5], result_kind='quantitative',
                result_scale='concentration', purpose='clinical')


def test_select_real_items_adopt_and_confirm_project_and_batch():
    with TemporaryDatabaseContext():
        dependencies = _seed_v11_configuration_dependencies()
        dictionary = list_test_items()
        codes = [case[0] for case in CASES]
        with get_connection() as connection:
            before = [tuple(row) for row in connection.execute(
                'SELECT * FROM md_test_items WHERE standard_code IN (' + ','.join('?' for _ in codes) + ') ORDER BY id', codes)]
        units = {row['symbol']: int(row['id']) for row in list_units().to_dict('records')}
        methods = {
            'immunoassay': create_method(method_name='核查用化学发光免疫法'),
            'clinical_chemistry': create_method(method_name='核查用生化定量法'),
            'coagulation': create_method(method_name='核查用凝血初筛法'),
        }
        project = create_project_template(template_name='真实内置项目标准核查',
            lab_instrument_id=dependencies['lab_instrument_id'], qc_material_id=dependencies['qc_material_id'],
            default_reagent_id=dependencies['reagent_id'])
        rows = []
        by_item = {}
        for case in CASES:
            found = dictionary.loc[dictionary.standard_code == case[0]]
            assert len(found) == 1 and found.iloc[0]['chinese_name'] == case[1]
            test_item_id = int(found.iloc[0]['id'])
            by_item[test_item_id] = case
            rows.append(dict(test_item_id=test_item_id, qc_method='lj', input_value_type='raw',
                unit_id=units[case[3]], method_id=methods[case[4]], reagent_id=dependencies['reagent_id'],
                level_count=1, target_n=20, cv_limit=None))
        save_template_items(project, rows)
        rejected(lambda: activate_project_template(project), '质量目标待确认')
        for row in list_template_items(project).to_dict('records'):
            confirm_fixture_product_choice('project', row['id'])
            case = by_item[row['test_item_id']]
            item = item_context('project', row['id'])
            assert item['test_item_name'] == case[1] and item['standard_code'] == case[0]
            assert [source['id'] for source in standard_candidates(item)] == [case[2]]
            goal = adopt_requirement('project', row['id'], case[2], confirmed_by='隔离服务验收',
                evidence='已核对实际内置项目、方法、基质、单位与现行分析质量要求。', context=context(case))
            assert goal['spec']['id'] == case[2] and not validate_project_quality(row['id'])
        activate_project_template(project)

        batch = create_lot_config_from_template(template_id=project,
            qc_material_lot_id=dependencies['source_lot_id'], config_name='真实项目新批次')
        for row in list_lot_config_items(batch).to_dict('records'):
            case = by_item[row['test_item_id']]
            save_lot_item_levels(row['id'], [dict(qc_level_id=dependencies['source_levels'][0],
                target_source='building', target_mean=3, target_sd=0.1, target_confirmed=True)])
            assert decode(item_context('lot', row['id'])['quality_goal_json'])['pending']
            category = '正常' if case[4] == 'coagulation' else ''
            goal = adopt_requirement('lot', row['id'], case[2], confirmed_by='隔离服务验收',
                evidence='已逐水平核对正常浓度质控品与适用标准。', context=context(case),
                levels=[dict(level_order=1, concentration=3, category=category)])
            assert goal['levels'][0]['rule']['kind'] == 'cv'
        activate_lot_config(batch)
        with get_connection() as connection:
            assert connection.execute('SELECT status FROM qc_lot_configs WHERE id=?', (batch,)).fetchone()[0] == 'active'
            after = [tuple(row) for row in connection.execute(
                'SELECT * FROM md_test_items WHERE standard_code IN (' + ','.join('?' for _ in codes) + ') ORDER BY id', codes)]
        assert before == after, 'Selecting/adopting a standard must not rename the official test item.'


def test_real_urine_igg_cannot_adopt_the_blood_item_by_name():
    with TemporaryDatabaseContext():
        dependencies = _seed_v11_configuration_dependencies()
        dictionary = list_test_items()
        urine_id = int(dictionary.loc[dictionary.standard_code == '1101810A'].iloc[0]['id'])
        unit_id = int(list_units().loc[lambda frame: frame.symbol == 'g/L'].iloc[0]['id'])
        method_id = create_method(method_name='尿液免疫比浊法核查')
        project = create_project_template(template_name='尿液IgG适用核查',
            lab_instrument_id=dependencies['lab_instrument_id'], qc_material_id=dependencies['qc_material_id'])
        save_template_items(project, [dict(test_item_id=urine_id, qc_method='lj', input_value_type='raw',
            unit_id=unit_id, method_id=method_id, reagent_id=dependencies['reagent_id'], level_count=1, target_n=20)])
        item_id = int(list_template_items(project).iloc[0]['id'])
        confirm_fixture_product_choice('project', item_id)
        assert not standard_candidates(item_context('project', item_id))
        rejected(lambda: adopt_requirement('project', item_id, 'wst403-2024-042',
            confirmed_by='隔离服务验收', evidence='尿液项目必须另核对适用依据。',
            context=dict(technique='immunoassay', specimen='尿液', result_kind='quantitative',
                         result_scale='concentration', purpose='clinical')), '不符')
        assert decode(item_context('project', item_id)['quality_goal_json']) == {}
        rejected(lambda: activate_project_template(project), '质量目标待确认')


def test_upgrade_preserves_legacy_unit_ids_disabled_units_and_case_sensitive_symbols():
    from database import init_db
    from services.master_data_service import create_unit, set_master_entity_disabled
    from services.quality_target_service import list_catalog, get_requirement, validate_spec_for_item
    from services.unit_symbols import normalize_unit
    with TemporaryDatabaseContext():
        required = {r['measurement_unit'] for r in list_catalog() if r.get('measurement_unit')}
        units = list_units()
        assert required <= set(units.symbol)
        with get_connection() as c:
            legacy_id = c.execute("SELECT id FROM md_units WHERE symbol='μmol/L'").fetchone()[0]
            c.execute("UPDATE md_units SET symbol='umol/L', origin_type='hospital', notes='本地原登记' WHERE id=?", (legacy_id,))
            c.execute("UPDATE md_units SET is_disabled=1 WHERE symbol='pmol/L'")
            c.execute("DELETE FROM md_units WHERE symbol='ng/mL'")
            c.execute("DROP INDEX idx_md_unit_symbol_exact_active")
            c.execute("CREATE UNIQUE INDEX idx_md_unit_symbol_active ON md_units(LOWER(TRIM(symbol))) WHERE is_disabled=0")
            before = tuple(c.execute('SELECT * FROM md_units WHERE id=?', (legacy_id,)).fetchone())
        init_db()
        init_db()
        units = list_units(include_disabled=True)
        equivalents = units[units.symbol.map(normalize_unit) == 'umol/L']
        assert list(equivalents.id) == [legacy_id] and len(units[units.symbol == 'ng/mL']) == 1
        assert units[units.symbol == 'pmol/L'].is_disabled.tolist() == [1]
        with get_connection() as c:
            assert tuple(c.execute('SELECT * FROM md_units WHERE id=?', (legacy_id,)).fetchone()) == before
        rejected(lambda: create_unit(symbol='µmol/L'), '同符号')
        with get_connection() as c:
            disabled_alias = c.execute("""INSERT INTO md_units(uid, origin_type, symbol, is_disabled)
                VALUES ('old-disabled-unit', 'hospital', 'µmol/L', 1)""").lastrowid
        rejected(lambda: set_master_entity_disabled('unit', disabled_alias, is_disabled=False), '同符号')
        spec = get_requirement('wst403-2024-009')
        for symbol in ('μmol/L', 'µmol/L', 'umol/L'):
            validate_spec_for_item(spec, dict(input_value_type='raw', unit_symbol=symbol))
        rejected(lambda: validate_spec_for_item(spec, dict(input_value_type='raw', unit_symbol='mmol/L')), '单位不匹配')
        assert create_unit(symbol='MU/L') != int(units[units.symbol == 'mU/L'].iloc[0].id)


def test_local_default_for_new_or_official_item_and_distinct_method_units():
    from services.master_data_edit_service import get_master_record_context, save_master_record
    from services.quality_applicability_service import item_unit_choices
    with TemporaryDatabaseContext():
        unit_id = save_master_record('unit', dict(symbol='Lab-X/L'))
        future_id = save_master_record('test_item', dict(chinese_name='新增本地测项', default_unit_id=unit_id))
        units = list_units().to_dict('records')
        def choice(item_id):
            item = list_test_items().loc[lambda t: t.id == item_id].iloc[0].to_dict()
            return item_unit_choices(item, units)
        assert choice(future_id) == (unit_id, ())
        dictionary = list_test_items()
        creat = int(dictionary[dictionary.standard_code == '1700404A'].iloc[0].id)
        micro = next(u['id'] for u in units if u['symbol'] == 'μmol/L')
        assert choice(creat) == (micro, ('μmol/L',))
        choices = [entry for entry in dictionary.to_dict('records') if '糖化血红蛋白' in entry['chinese_name']]
        assert any(len(item_unit_choices(entry, units)[1]) > 1 and item_unit_choices(entry, units)[0] is None
                   for entry in choices)
        ctx = get_master_record_context('test_item', creat)
        save_master_record('test_item', dict(default_unit_id=unit_id), entity_id=creat,
                           expected_fingerprint=ctx['fingerprint'])
        assert choice(creat) == (unit_id, ('μmol/L',))

if __name__ == '__main__':
    for name, fn in list(globals().items()):
        if name.startswith('test_'):
            fn()
            print('PASS', name, flush=True)
