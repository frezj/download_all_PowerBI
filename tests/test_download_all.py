import io
import json
import os

import pytest

import download_all
from pbi_client import API_URL, ConfigError

WS = f'{API_URL}/groups'
ADMIN = f'{API_URL}/admin/groups'


@pytest.fixture
def env(monkeypatch, client, tmp_path):
    for name in ('PBI_WORKSPACE_IDS', 'PBI_BACKUP_DIR'):
        monkeypatch.delenv(name, raising=False)
    # Not a console, so no Enter pause
    monkeypatch.setattr('sys.stdin', io.StringIO())
    monkeypatch.setattr(download_all, 'connect', lambda: client)
    return tmp_path


def workspaces(api, *items):
    api.get(WS, json={'value': list(items)})


def reports(api, workspace_id, *items, status=200):
    api.get(f'{WS}/{workspace_id}/reports', status=status, json={'value': list(items)})


def export(api, workspace_id, report_id, body=b'PK-data', status=200):
    api.get(f'{WS}/{workspace_id}/reports/{report_id}/Export', status=status, body=body)


def modified(api, workspace_id, *items, status=200):
    api.get(f'{ADMIN}/{workspace_id}/reports', status=status, json={'value': list(items)})


def rep(report_id, name, report_type='PowerBIReport'):
    return {'id': report_id, 'name': name, 'reportType': report_type}


def manifest(out):
    with open(os.path.join(out, 'manifest.json'), encoding='utf-8') as f:
        return json.load(f)


# Names

@pytest.mark.parametrize('name, expected', [
    ('Sales: daily / weekly?', 'Sales_ daily _ weekly_'),
    ('Report. ', 'Report'),
    ('CON', '_CON'),
    ('nul.backup', '_nul.backup'),
    ('', 'fallback-id'),
    ('???', '___'),
    ('a' * 200, 'a' * 120),
])
def test_safe_name(name, expected):
    assert download_all.safe_name(name, 'fallback-id') == expected


def test_unique_name_adds_id_on_case_insensitive_clash():
    used = set()
    assert download_all.unique_name('Sales', 'aaaaaaaa-1', used) == 'Sales'
    assert download_all.unique_name('sales', 'bbbbbbbb-2', used) == 'sales (bbbbbbbb)'


def test_output_dir_from_args_env_default():
    assert download_all.output_dir(download_all.parse_args(['--output', 'X']), {'PBI_BACKUP_DIR': 'Y'}) == 'X'
    assert download_all.output_dir(download_all.parse_args([]), {'PBI_BACKUP_DIR': 'Y'}) == 'Y'
    default = download_all.output_dir(download_all.parse_args([]), {})
    assert default == os.path.join(download_all.SCRIPT_DIR, 'PBIBackups')


def test_select_unknown_workspace_is_config_error():
    with pytest.raises(ConfigError, match='Marketing'):
        download_all.select_workspaces([{'id': 'A1', 'name': 'Sales'}], ['Sales', 'Marketing'])


# Full run

def test_downloads_all_reports(api, env):
    workspaces(api, {'id': 'A1', 'name': 'Sales'}, {'id': 'B2', 'name': 'Fin/ance'})
    reports(api, 'A1', rep('r1', 'Daily'), rep('r2', 'Invoice', 'PaginatedReport'))
    reports(api, 'B2', rep('r3', 'Budget'))
    export(api, 'A1', 'r1', b'pbix-1')
    export(api, 'A1', 'r2', b'rdl-2')
    export(api, 'B2', 'r3', b'pbix-3')

    assert download_all.run(['--output', str(env)]) == 0

    assert (env / 'Sales' / 'Daily.pbix').read_bytes() == b'pbix-1'
    assert (env / 'Sales' / 'Invoice.rdl').read_bytes() == b'rdl-2'
    assert (env / 'Fin_ance' / 'Budget.pbix').read_bytes() == b'pbix-3'
    saved = manifest(env)
    assert saved['r1']['file'] == os.path.join('Sales', 'Daily.pbix')
    assert saved['r1']['modified'] is None
    assert not list(env.rglob('*.part'))


def test_export_params(api, env):
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    reports(api, 'A1', rep('r1', 'Daily'), rep('r2', 'Invoice', 'PaginatedReport'))
    export(api, 'A1', 'r1')
    export(api, 'A1', 'r2')

    args = ['--output', str(env), '--download-type', 'LiveConnect', '--prefer-client-routing']
    assert download_all.run(args) == 0

    urls = {c.request.url.split('/')[-2]: c.request.url for c in api.calls if '/Export' in c.request.url}
    assert 'downloadType=LiveConnect' in urls['r1'] and 'preferClientRouting=true' in urls['r1']
    # downloadType is only for .pbix
    assert 'downloadType' not in urls['r2'] and 'preferClientRouting=true' in urls['r2']


def test_failed_report_keeps_old_copy_and_others_continue(api, env, capsys):
    (env / 'Sales').mkdir()
    (env / 'Sales' / 'Daily.pbix').write_bytes(b'old')
    workspaces(api, {'id': 'A1', 'name': 'Sales'}, {'id': 'B2', 'name': 'Finance'})
    reports(api, 'A1', rep('r1', 'Daily'), rep('r2', 'Weekly'))
    reports(api, 'B2', status=403)
    export(api, 'A1', 'r1', body=b'{"error":"not allowed"}', status=400)
    export(api, 'A1', 'r2', b'new')

    assert download_all.run(['--output', str(env)]) == 1

    assert (env / 'Sales' / 'Daily.pbix').read_bytes() == b'old'
    assert (env / 'Sales' / 'Weekly.pbix').read_bytes() == b'new'
    assert set(manifest(env)) == {'r2'}
    out = capsys.readouterr().out
    assert 'downloaded: 1, skipped_unchanged: 0, failed: 2' in out
    assert 'report "Daily": Failed to download report "Daily": HTTP 400' in out
    assert 'failed: workspace "Finance": Failed to list reports in workspace "Finance": HTTP 403' in out


def test_same_report_names(api, env):
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    reports(api, 'A1', rep('bbbbbbbb-2', 'daily'), rep('aaaaaaaa-1', 'Daily'))
    export(api, 'A1', 'aaaaaaaa-1', b'first')
    export(api, 'A1', 'bbbbbbbb-2', b'second')

    assert download_all.run(['--output', str(env)]) == 0

    assert (env / 'Sales' / 'Daily.pbix').read_bytes() == b'first'
    assert (env / 'Sales' / 'daily (bbbbbbbb).pbix').read_bytes() == b'second'


def test_workspace_filter(api, env, monkeypatch):
    monkeypatch.setenv('PBI_WORKSPACE_IDS', 'finance')
    workspaces(api, {'id': 'A1', 'name': 'Sales'}, {'id': 'B2', 'name': 'Finance'})
    reports(api, 'B2', rep('r3', 'Budget'))
    export(api, 'B2', 'r3')

    assert download_all.run(['--output', str(env)]) == 0
    assert not (env / 'Sales').exists()


def test_unknown_workspace_exit_code_2(api, env):
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    assert download_all.run(['--output', str(env), '--workspace', 'Nope']) == 2


# --skip-unchanged

def test_skip_unchanged(api, env, capsys):
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    reports(api, 'A1', rep('r1', 'Daily'), rep('r2', 'Weekly'))
    modified(api, 'A1', {'id': 'r1', 'modifiedDateTime': '2026-01-01T00:00:00Z'},
             {'id': 'r2', 'modifiedDateTime': '2026-01-01T00:00:00Z'})
    export(api, 'A1', 'r1', b'v1')
    export(api, 'A1', 'r2', b'v1')
    assert download_all.run(['--output', str(env), '--skip-unchanged']) == 0
    assert manifest(env)['r1']['modified'] == '2026-01-01T00:00:00Z'

    # Second run: r1 not changed, r2 changed
    api.reset()
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    reports(api, 'A1', rep('r1', 'Daily'), rep('r2', 'Weekly'))
    modified(api, 'A1', {'id': 'r1', 'modifiedDateTime': '2026-01-01T00:00:00Z'},
             {'id': 'r2', 'modifiedDateTime': '2026-02-01T00:00:00Z'})
    export(api, 'A1', 'r2', b'v2')
    assert download_all.run(['--output', str(env), '--skip-unchanged']) == 0

    assert (env / 'Sales' / 'Daily.pbix').read_bytes() == b'v1'
    assert (env / 'Sales' / 'Weekly.pbix').read_bytes() == b'v2'
    assert 'downloaded: 1, skipped_unchanged: 1, failed: 0' in capsys.readouterr().out


def test_skip_unchanged_downloads_missing_file(api, env):
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    reports(api, 'A1', rep('r1', 'Daily'))
    modified(api, 'A1', {'id': 'r1', 'modifiedDateTime': '2026-01-01T00:00:00Z'})
    (env / 'manifest.json').write_text(json.dumps({'r1': {'modified': '2026-01-01T00:00:00Z'}}))
    export(api, 'A1', 'r1', b'again')

    assert download_all.run(['--output', str(env), '--skip-unchanged']) == 0
    assert (env / 'Sales' / 'Daily.pbix').read_bytes() == b'again'


def test_skip_unchanged_without_admin_rights_downloads_all(api, env, capsys):
    workspaces(api, {'id': 'A1', 'name': 'Sales'})
    reports(api, 'A1', rep('r1', 'Daily'))
    modified(api, 'A1', status=401)
    export(api, 'A1', 'r1')

    assert download_all.run(['--output', str(env), '--skip-unchanged']) == 0
    assert 'Warning: Failed to get modified time of reports in workspace "Sales": HTTP 401' in capsys.readouterr().out


def test_pause_only_in_console(api, env, monkeypatch):
    workspaces(api)
    prompts = []
    monkeypatch.setattr(download_all, 'is_interactive', lambda: True)
    monkeypatch.setattr('builtins.input', prompts.append)
    assert download_all.run(['--output', str(env)]) == 0
    assert prompts == ['Press Enter to exit...']


def test_unexpected_error_prints_traceback(env, monkeypatch, capsys):
    def boom():
        raise RuntimeError('boom')
    monkeypatch.setattr(download_all, 'connect', boom)
    assert download_all.run(['--output', str(env)]) == 1
    assert 'Traceback' in capsys.readouterr().err

