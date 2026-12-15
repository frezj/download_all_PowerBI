# download_all_PowerBI

Back up all Power BI reports from the workspaces you can access: one folder per workspace, one `.pbix` file per report.

The Power BI service is not a backup. If someone deletes a report or overwrites it with a wrong version from Power BI Desktop, the previous version is gone. Downloading reports by hand from every workspace takes hours. These scripts do it in one run.

There are two scripts:

| | `download_all.py` | `download.ps1` |
|---|---|---|
| Language | Python 3.8+ | PowerShell, `MicrosoftPowerBIMgmt` module |
| Sign-in | service principal or user name and password from env | interactive login window, works with MFA |
| Good for | scheduled backups (Task Scheduler, cron, Airflow) | a one-time manual copy |
| Output folder | `--output` or `PBI_BACKUP_DIR` | fixed `C:\PBIBackups` |
| Workspace filter | yes | no |
| Failed report | old copy stays, the run goes on, exit code 1 | old copy is deleted before the download |
| Skip unchanged reports | yes, with admin API access | no |

## How `download_all.py` works

1. Get an access token with `msal`.
2. `GET /groups` to list the workspaces the account can access. Keep only the ones from `--workspace` or `PBI_WORKSPACE_IDS`, if set.
3. For each workspace: `GET /groups/{workspaceId}/reports`.
4. With `--skip-unchanged`: `GET /admin/groups/{workspaceId}/reports` to get `modifiedDateTime` of each report. Skip the report if this value is the same as at the last download and the file exists.
5. `GET /groups/{workspaceId}/reports/{reportId}/Export` for each report. The file is written to `<name>.pbix.part` first and renamed when the download is complete, so a failed download does not delete the previous copy.
6. Save `manifest.json` in the output folder: report id, file, `modifiedDateTime`, download time.
7. Print a summary and exit with a non-zero code if something failed.

Output:

```
PBIBackups/
  manifest.json
  Sales/
    Sales daily.pbix
    Invoice.rdl            <- paginated report
  Finance reports/
    Budget.pbix
    Budget (1a2b3c4d).pbix <- second report with the same name, first 8 characters of its id added
```

Characters that are not allowed in Windows file names (`<>:"/\|?*`) are replaced with `_`.

Auth and HTTP code is in `pbi_client.py`. It is a copy of the file from [PowerBI_refresh](https://github.com/frezj/PowerBI_refresh): token cache, timeout, retries on `429` and `5xx` for `GET`. Keep it next to `download_all.py`.

## Setup

```bash
pip install -r requirements.txt
```

Copy `.env.example` to `.env` next to the script and fill it in, or set the same variables in the environment. `.env` is in `.gitignore`, do not commit it.

| Variable | Required | Description |
|---|---|---|
| `PBI_TENANT_ID` | yes | Entra ID tenant id (GUID) or domain, e.g. `contoso.onmicrosoft.com` |
| `PBI_CLIENT_ID` | for service principal | Application (client) id. For the password flow it is optional, default is the public Power BI client id |
| `PBI_CLIENT_SECRET` | for service principal | Client secret. If set, the script uses the service principal and ignores user name and password |
| `PBI_USERNAME` | for password flow | User account |
| `PBI_PASSWORD` | for password flow | Password of this account |
| `PBI_WORKSPACE_IDS` | no | Comma-separated workspace ids or names. Used when `--workspace` is not given. Empty means all workspaces |
| `PBI_BACKUP_DIR` | no | Output folder. Used when `--output` is not given. Default is `PBIBackups` next to the script |

Environment variables win over values in `.env`. `python-dotenv` is optional: without it the script reads only the environment.

### Permissions

- **Download.** Microsoft docs: to download a `.pbix` you need at least the Contributor role in the workspace, and in the workspace of the semantic model too, if it is in another one. Required scope for the Export API: `Report.ReadWrite.All`, or `Report.Read.All` and `Dataset.Read.All`.
- **Service principal (recommended for schedules).** App registration with a client secret, tenant setting *Service principals can call Fabric public APIs* enabled for a group with this app, the app added to the workspaces as Contributor or higher. Try it on one workspace first: `--workspace Sales`.
- **User name and password.** The password flow (ROPC) does not work with MFA (`AADSTS50076` or `AADSTS50079`). For an account with MFA use `download.ps1`.
- **`--skip-unchanged`** calls the admin API. A user must be a Fabric administrator. A service principal must not have admin-consent required Power BI permissions in the Azure portal. The admin API allows 200 requests per hour, one request per workspace here. If the call fails, the script prints a warning and downloads all reports of that workspace.

## Run

```bash
# all workspaces to ./PBIBackups
python download_all.py

# two workspaces to a network share
python download_all.py --workspace Sales --workspace "Finance reports" --output "\\fileserver\backup\powerbi"

# nightly run, download only changed reports
python download_all.py --skip-unchanged
```

| Option | Description |
|---|---|
| `--output DIR` | Output folder |
| `--workspace ID_OR_NAME` | Only this workspace. Id or name, not case-sensitive. Can be repeated. An unknown name stops the script before any download |
| `--skip-unchanged` | Skip reports with the same `modifiedDateTime` as at the last download. Needs admin API access, see above |
| `--download-type IncludeModel\|LiveConnect` | `downloadType` of the Export API. `IncludeModel`: report with the semantic model. `LiveConnect`: report only, with a live connection to the semantic model in the service. Not sent by default. Ignored for paginated reports |
| `--prefer-client-routing` | Send `preferClientRouting=true`. Microsoft docs give it as a workaround for export timeouts |
| `--timeout SECONDS` | How long to wait for data of one download. Default 600 |

On Windows you can double-click the file. Then the script uses only `.env`, and the window stays open until you press Enter. When the script runs without a console (Task Scheduler, cron, Airflow) it does not wait for input.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | All selected reports downloaded or skipped as unchanged |
| 1 | At least one workspace or report failed, or the token request failed |
| 2 | Config error: missing variable or unknown workspace |

## Gotchas

- **Some reports cannot be downloaded.** Microsoft docs list many cases. For example: semantic model in large storage format (not with REST APIs), model with incremental refresh or Direct Lake (live connection only, try `--download-type LiveConnect`), report created in the service on a semantic model from another workspace, reports from template apps, usage metrics reports. Such reports fail with an HTTP error, the script reports them and goes on. Expect exit code 1 every night if you have them, and filter by workspace if needed.
- **`--skip-unchanged` looks only at the report.** A refresh of the semantic model is not checked. For an import model the `.pbix` from the last download keeps the data of that time. Run without the flag from time to time for a full copy.
- **Renamed reports and workspaces.** The new name is a new file or folder. The old file stays, the script never deletes anything.
- **My workspace is not covered.** `GET /groups` does not return personal workspaces.
- **Large files.** Microsoft docs: download of a `.pbix` with a data model over 50 GB is not supported. If a download times out, try `--prefer-client-routing` or download this report in the Power BI service.
- **Dashboards, dataflows and semantic models without a report are not exported.**

## `download.ps1`

The first version of the backup. Open PowerShell and run:

```powershell
.\download.ps1
```

It installs the `MicrosoftPowerBIMgmt` module (`Install-Module`) on every run, opens a login window, then exports the reports of the workspaces from `Get-PowerBIWorkspace` to `C:\PBIBackups\<workspace>\<report>.pbix`. Change the path in the script if needed. Before each export it deletes the previous file, so a failed export leaves no copy of that report. Use `download_all.py` for regular backups.

## Tests

The tests do not call Power BI or Entra ID. HTTP is mocked with [responses](https://github.com/getsentry/responses), no credentials are needed.

```bash
pip install -r requirements-dev.txt
ruff check .
pytest
```

Covered: file names, same report names, `.rdl` for paginated reports, workspace filter, export parameters, a failed report keeps the old copy and does not stop the run, `--skip-unchanged` with and without admin access, manifest, exit codes, the Enter pause only in a console.

GitHub Actions runs the same checks on pull requests and on every push to `main`.

## Links

- [Reports - Export Report In Group](https://learn.microsoft.com/en-us/rest/api/power-bi/reports/export-report-in-group)
- [Reports - Get Reports In Group](https://learn.microsoft.com/en-us/rest/api/power-bi/reports/get-reports-in-group)
- [Admin - Reports GetReportsInGroupAsAdmin](https://learn.microsoft.com/en-us/rest/api/power-bi/admin/reports-get-reports-in-group-as-admin)
- [Download a report from the Power BI service to Power BI Desktop](https://learn.microsoft.com/en-us/power-bi/create-reports/service-export-to-pbix)
