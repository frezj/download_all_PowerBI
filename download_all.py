"""Download all Power BI reports (.pbix, paginated reports as .rdl) from the selected workspaces.

Python version of download.ps1 for scheduled backups. See README.
"""
import argparse
import json
import os
import re
import sys
import traceback
from datetime import datetime, timezone

from pbi_client import ConfigError, PowerBIError, connect, load_dotenv_file

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv_file(SCRIPT_DIR)

MANIFEST = 'manifest.json'
EXPORT_TIMEOUT = 600  # seconds to wait for data, the service builds the file before it answers
CHUNK_SIZE = 1024 * 1024

# Values of the result field
DOWNLOADED = 'downloaded'
SKIPPED = 'skipped_unchanged'
FAILED = 'failed'

INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL'} | {f'{p}{i}' for p in ('COM', 'LPT') for i in range(1, 10)}
MAX_NAME_LENGTH = 120


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Download Power BI reports from all or selected workspaces.')
    parser.add_argument('--output', metavar='DIR',
                        help='backup folder. Default: PBI_BACKUP_DIR if set, otherwise PBIBackups next to the script')
    parser.add_argument('--workspace', action='append', default=[], metavar='ID_OR_NAME',
                        help='only this workspace, id or name, can be repeated. '
                             'Default: PBI_WORKSPACE_IDS if set, otherwise all workspaces')
    parser.add_argument('--skip-unchanged', action='store_true',
                        help='skip reports not modified since the last download. Needs admin API access')
    parser.add_argument('--download-type', choices=['IncludeModel', 'LiveConnect'],
                        help='downloadType of the Export API for .pbix. Default: not sent, the service decides')
    parser.add_argument('--prefer-client-routing', action='store_true',
                        help='send preferClientRouting=true, Microsoft workaround for export timeouts')
    parser.add_argument('--timeout', type=int, default=EXPORT_TIMEOUT, metavar='SECONDS',
                        help=f'read timeout for one download, default {EXPORT_TIMEOUT}')
    return parser.parse_args(argv)


def is_interactive():
    return sys.stdin is not None and sys.stdin.isatty()


def output_dir(args, env=None):
    env = os.environ if env is None else env
    return args.output or env.get('PBI_BACKUP_DIR') or os.path.join(SCRIPT_DIR, 'PBIBackups')


def workspace_filter(args, env=None):
    env = os.environ if env is None else env
    if args.workspace:
        return args.workspace
    return [w.strip() for w in env.get('PBI_WORKSPACE_IDS', '').split(',') if w.strip()]


# Same as in TakeOverAll: match by id or name, case-insensitive, unknown names are a config error
def select_workspaces(workspaces, wanted):
    if not wanted:
        return workspaces
    selected, missing = [], []
    for key in wanted:
        k = key.strip().lower()
        matches = [ws for ws in workspaces if k in (ws['id'].lower(), (ws.get('name') or '').lower())]
        if not matches:
            missing.append(key)
        for ws in matches:
            if ws not in selected:
                selected.append(ws)
    if missing:
        raise ConfigError('Workspace not found or no access: ' + ', '.join(missing))
    return selected


# Report and workspace names can have characters that are not allowed in Windows file names
def safe_name(name, fallback):
    name = INVALID_CHARS.sub('_', name or '').strip().rstrip('. ')[:MAX_NAME_LENGTH].rstrip('. ')
    if not name:
        return fallback
    if name.split('.')[0].upper() in RESERVED_NAMES:
        name = '_' + name
    return name


# Two reports can have the same name, or names that differ only in case. Add the id to the second one.
def unique_name(name, item_id, used):
    candidate = name
    if candidate.lower() in used:
        candidate = f'{name} ({item_id[:8]})'
    used.add(candidate.lower())
    return candidate


def report_ext(report):
    return '.rdl' if report.get('reportType') == 'PaginatedReport' else '.pbix'


def load_manifest(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def save_manifest(path, manifest):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


# report id -> modifiedDateTime. The non-admin API does not return this field.
def modified_times(client, workspace):
    data = client.get(f"admin/groups/{workspace['id']}/reports",
                      action=f'Failed to get modified time of reports in workspace "{workspace.get("name")}"')
    return {r['id']: r.get('modifiedDateTime') for r in data.get('value') or []}


def is_unchanged(entry, modified, path):
    return bool(entry and modified and entry.get('modified') == modified and os.path.exists(path))


# Write to .part first, so a failed download does not delete the previous copy
def download_report(client, workspace_id, report, path, timeout=EXPORT_TIMEOUT, download_type=None,
                    prefer_client_routing=False):
    params = {}
    if download_type and report.get('reportType') != 'PaginatedReport':
        params['downloadType'] = download_type
    if prefer_client_routing:
        params['preferClientRouting'] = 'true'
    response = client.request('GET', f"groups/{workspace_id}/reports/{report['id']}/Export",
                              params=params, stream=True, timeout=(30, timeout))
    with response:
        client.check(response, f'Failed to download report "{report.get("name")}"')
        tmp = path + '.part'
        try:
            with open(tmp, 'wb') as f:
                for chunk in response.iter_content(CHUNK_SIZE):
                    f.write(chunk)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


def make_row(workspace, report=None, path='', result='', error=''):
    report = report or {}
    return {'workspace': workspace.get('name', ''), 'report': report.get('name', ''), 'path': path,
            'result': result, 'error': error}


def backup_workspace(client, workspace, folder, manifest, args):
    rows = []
    try:
        reports = list(client.get_all(f"groups/{workspace['id']}/reports",
                                      action=f'Failed to list reports in workspace "{workspace.get("name")}"'))
    except PowerBIError as e:
        print(f'Error: {e}')
        return [make_row(workspace, result=FAILED, error=str(e))]

    modified = {}
    if args.skip_unchanged and reports:
        try:
            modified = modified_times(client, workspace)
        except PowerBIError as e:
            print(f'Warning: {e}. Downloading all reports of this workspace.')

    os.makedirs(folder, exist_ok=True)
    used = set()
    for report in sorted(reports, key=lambda r: ((r.get('name') or '').lower(), r['id'])):
        name = unique_name(safe_name(report.get('name'), report['id']), report['id'], used)
        path = os.path.join(folder, name + report_ext(report))
        entry = manifest.get(report['id'])
        if args.skip_unchanged and is_unchanged(entry, modified.get(report['id']), path):
            rows.append(make_row(workspace, report, path, SKIPPED))
            continue
        try:
            download_report(client, workspace['id'], report, path, args.timeout, args.download_type,
                            args.prefer_client_routing)
        except Exception as e:
            print(f'Error: workspace "{workspace.get("name")}" report "{report.get("name")}": {e}')
            if not isinstance(e, PowerBIError):
                traceback.print_exc()
            rows.append(make_row(workspace, report, path, FAILED, str(e)))
            continue
        manifest[report['id']] = {
            'workspace_id': workspace['id'],
            'workspace': workspace.get('name'),
            'report': report.get('name'),
            'file': os.path.relpath(path, os.path.dirname(folder)),
            'modified': modified.get(report['id']),
            'downloaded_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        }
        print(f'Downloaded {path}')
        rows.append(make_row(workspace, report, path, DOWNLOADED))
    return rows


def print_summary(rows):
    counts = {}
    for row in rows:
        counts[row['result']] = counts.get(row['result'], 0) + 1
    print('Done. ' + ', '.join(f'{name}: {counts.get(name, 0)}' for name in (DOWNLOADED, SKIPPED, FAILED)))
    for row in rows:
        if row['result'] == FAILED:
            report = f' report "{row["report"]}"' if row['report'] else ''
            print(f'  failed: workspace "{row["workspace"]}"{report}: {row["error"]}')


def main(argv=None):
    args = parse_args(argv)
    out = output_dir(args)
    wanted = workspace_filter(args)
    client = connect()

    workspaces = select_workspaces(list(client.get_all('groups', action='Failed to list workspaces')), wanted)
    print(f'Workspaces: {len(workspaces)}, output: {out}')

    os.makedirs(out, exist_ok=True)
    manifest_path = os.path.join(out, MANIFEST)
    manifest = load_manifest(manifest_path)
    rows = []
    used = set()
    try:
        for ws in sorted(workspaces, key=lambda w: ((w.get('name') or '').lower(), w['id'])):
            folder = os.path.join(out, unique_name(safe_name(ws.get('name'), ws['id']), ws['id'], used))
            rows.extend(backup_workspace(client, ws, folder, manifest, args))
    finally:
        # Keep what was downloaded even if the run stops in the middle
        save_manifest(manifest_path, manifest)

    print_summary(rows)
    return 1 if any(row['result'] == FAILED for row in rows) else 0


def run(argv=None):
    try:
        exit_code = main(argv)
    except ConfigError as e:
        print(f'Config error: {e}')
        exit_code = 2
    except PowerBIError as e:
        print(f'Error: {e}')
        exit_code = 1
    except Exception:
        traceback.print_exc()
        exit_code = 1
    # Keep the console open on double-click, do not block cron/Airflow
    if is_interactive():
        input('Press Enter to exit...')
    return exit_code


if __name__ == '__main__':
    sys.exit(run())
