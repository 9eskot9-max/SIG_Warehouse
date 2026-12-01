import ast
import datetime
from pathlib import Path
from types import SimpleNamespace


SOURCE = Path(__file__).resolve().parents[1] / 'sig_warehouse' / 'site_visits.py'


def _load_get_visits(session, tcns=None, ordinal_rows=None):
    tree = ast.parse(SOURCE.read_text(encoding='utf8'))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {'get_visits', '_family_key'}]
    for node in functions:
        node.decorator_list = []
    cycles = [
        SimpleNamespace(name='C1', site_key='SITE-1', project='Basic', erp_project='PROJECT-1',
                        stage='Invoicing', wo='', po='', is_temporary=0),
        SimpleNamespace(name='C2', site_key='SITE-1', project='Capex', erp_project='',
                        stage='Plan', wo='', po='', is_temporary=0),
    ]

    def sql(query, values, **kwargs):
        if 'tabSIG Field Session' in query:
            return [session]
        if 'tabSIG Evidence Event' in query:
            return tcns or []
        if 'ORDER BY cycle' in query:
            return ordinal_rows if ordinal_rows is not None else ([SimpleNamespace(name='VISIT-1', cycle='C1')] if session.visit else [])
        if 'tabSIG Field Visit' in query:
            return [SimpleNamespace(name='VISIT-1', cycle='C1')] if session.visit else []
        if 'tabSIG Site Cycle' in query:
            return cycles
        raise AssertionError(query)

    class ProjectMeta:
        @staticmethod
        def has_field(field):
            return field in {'custom_project_family', 'custom_family'}

    db = SimpleNamespace(sql=sql, get_values=lambda *a, **k: [SimpleNamespace(name='EMP-1', employee_name='Test Person')],
                         get_value=lambda *a, **k: {'custom_project_family': 'Colocation',
                                                   'custom_family': '5G / Colocation'})
    utils = SimpleNamespace(nowdate=lambda: '2026-11-17', getdate=lambda value: value.date() if isinstance(value, datetime.datetime) else datetime.date.fromisoformat(str(value)[:10]),
                             add_days=lambda value, days: (datetime.date.fromisoformat(value) + datetime.timedelta(days=days)).isoformat())
    frappe = SimpleNamespace(session=SimpleNamespace(user='test@example.com'), get_roles=lambda user: ['Projects User'],
                             db=db, utils=utils, has_permission=lambda *a, **k: True,
                             get_meta=lambda doctype: ProjectMeta())
    import importlib.util
    spec = importlib.util.spec_from_file_location('tcn_activity_under_test', SOURCE.parent / 'tcn_activity.py')
    tcn_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tcn_module)
    scope = {'tcn_activity': tcn_module, 'frappe': frappe, 'SITE_VISIT_ROLES': {'Projects User'}, 'STREAM_LABEL': {}, 'STREAM_PM': {},
             'normalize_family': lambda value: 'Colocation' if str(value).lower() in {'colocation', '5g / colocation'} else '',
             'resolve_project_family': lambda project: {'family': 'Colocation', 'conflict': False},
             'text_value': lambda value: '' if value is None else str(value)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[])), str(SOURCE), 'exec'), scope)
    return scope['get_visits']


def _session(visit):
    return SimpleNamespace(name='SESSION-1', stream='ti5g', site_key='SITE-1', site='SITE-1', reporter='phone',
                           reporter_name='Raw WhatsApp Name', employee='EMP-1',
                           start_at=datetime.datetime(2026, 11, 17, 12), end_at=datetime.datetime(2026, 11, 17, 12, 10),
                           status='COMPLETED', hours=1 / 6, activity_code='UNSPECIFIED', photo_count=3,
                           diagnostics='', disposition='PENDING', posted=1 if visit else 0, visit=visit)


def test_list_uses_the_actual_linked_cycle_family_when_site_has_multiple_cycles():
    result = _load_get_visits(_session('VISIT-1'))()
    assert result['rows'][0]['cycle']['name'] == 'C1'
    assert result['rows'][0]['project_family'] == 'Colocation'


def test_unlinked_visit_does_not_guess_between_multiple_site_cycles():
    result = _load_get_visits(_session(None))()
    assert result['rows'][0]['cycle'] is None
    assert result['rows'][0]['project_family'] == ''


def test_untyped_visit_takes_the_type_of_the_sites_tcn_from_the_past_week():
    tcns = [SimpleNamespace(site_key='SITE-1', planned_activity='PAT', occurred_at=datetime.datetime(2026, 11, 9),
                            tcn_window_start=datetime.datetime(2026, 11, 10), tcn_window_end=datetime.datetime(2026, 11, 10))]
    result = _load_get_visits(_session('VISIT-1'), tcns=tcns)()
    row = result['rows'][0]
    assert (row['type_resolved'], row['type_source']) == ('PAT', '2026-11-10')
    assert result['summary']['untyped'] == 0


def test_visit_without_a_tcn_stays_untyped_and_counts_as_untyped():
    result = _load_get_visits(_session('VISIT-1'))()
    assert result['rows'][0]['type_resolved'] == ''
    assert result['summary']['untyped'] == 1


def test_visit_kind_follows_its_order_on_the_cycle():
    first = _load_get_visits(_session('VISIT-1'))()
    assert (first['rows'][0]['kind'], first['rows'][0]['ordinal']) == ('first', 1)
    later = _load_get_visits(_session('VISIT-1'), ordinal_rows=[
        SimpleNamespace(name='OLDER', cycle='C1'), SimpleNamespace(name='VISIT-1', cycle='C1')])()
    assert (later['rows'][0]['kind'], later['rows'][0]['ordinal']) == ('revisit', 2)
    assert later['summary']['revisits'] == 1
    none = _load_get_visits(_session(None))()
    assert none['rows'][0]['kind'] == 'unallocated' and none['summary']['no_cycle'] == 1
