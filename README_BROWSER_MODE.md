# CNKI browser mode

This mode uses a real Playwright Chromium browser instead of the old CNKI HTTP interface.

The intended workflow is:

1. run `install_browser_mode_deps.bat` once
2. run `run_kg_cnki_browser_retrieval.bat`
3. log in to CNKI manually in the opened browser
4. complete any security verification manually
5. return to the console and press Enter
6. the script searches queries and downloads literature with a small direct-download batch
7. downloaded CAJ files are converted immediately when conversion tools are available
8. downloaded PDFs are copied into the three agent knowledge folders

This does not bypass CNKI verification. It depends on your valid access permissions.

## Slider Verification

The script does not crack or bypass CNKI slider verification. When a verification page appears during retrieval, it:

- brings the browser page to the front
- saves a verification screenshot and HTML under `_browser_runs\_verification`
- waits while you manually complete the slider in the browser
- resumes automatically after the page is no longer a verification page
- waits for a short cooldown period before continuing requests

Polling interval is controlled in the BAT file:

```bat
set "VERIFICATION_POLL_SECONDS=5"
```

Cooldown after manual verification is controlled in the BAT file:

```bat
set "VERIFICATION_COOLDOWN_SECONDS=20"
```

To avoid false positives blocking the whole run forever, verification wait has a maximum timeout:

```bat
set "VERIFICATION_MAX_WAIT_SECONDS=600"
```

Verification detection ignores pages that already contain normal CNKI result elements such as result tables, download links, pagination, or the search input. This reduces false pauses caused by verification-related scripts embedded in regular pages.

For fewer verification interruptions, keep `DIRECT_CONCURRENCY` at `2` or `3`. Higher values may finish some pages faster, but they usually increase repeated slider checks.

## First-run safety

`run_kg_cnki_browser_retrieval.bat` now runs in full-download mode:

```bat
set "LIMIT=0"
set "MAX_QUERIES=0"
```

`LIMIT=0` means download all visible result pages for each query.
`MAX_QUERIES=0` means run all query terms in each agent group.

Each query folder has a `download_state.json` file. Re-running the BAT file skips completed PDFs and retries interrupted or failed items.

The state file now also records query-level progress:

```json
{
  "query_status": "complete",
  "last_completed_page": 12,
  "last_seen_total_pages": 12,
  "completed_at": "2026-05-05 10:00:00"
}
```

When `query_status` is `complete` or `limit_reached`, later runs skip the whole query without reopening CNKI result pages. If a completed query still has saved failed items, the script first retries their saved download links directly; by default it does not reopen the whole query unless you enable:

```bat
set "REOPEN_COMPLETE_QUERIES=1"
```

For old `download_state.json` files created before query-level progress existed, you can do a one-time migration if you are sure those queries were already fully scanned:

```bat
set "ASSUME_EXISTING_STATES_COMPLETE=1"
```

Only use this migration flag for known completed old queries. If an old query was interrupted before all result pages were scanned, marking it complete will skip missing pages.

If the console is closed while CAJ files have been downloaded but not yet converted, the next run scans existing CAJ files first, converts them to PDF, copies finished PDFs into the knowledge folders, and then continues retrieval.

Some CAJ files cannot be parsed by the bundled converter. The script records these as `*.caj.conversion_failed.json` and skips repeated conversion attempts on later runs unless the CAJ file changes or you run with `--retry-conversion-failed`.

Direct download concurrency is controlled in the BAT file:

```bat
set "DIRECT_CONCURRENCY=3"
```

Keep this value low. Larger values can be faster, but they are more likely to trigger CNKI security verification.

## Output

Run archive:

```text
C:\Users\25371\Desktop\multiAgents\data\CNKI_AKG\_browser_runs
```

Knowledge folders:

```text
C:\Users\25371\Desktop\multiAgents\data\CNKI_AKG\gov_knowledge
C:\Users\25371\Desktop\multiAgents\data\CNKI_AKG\market_knowledge
C:\Users\25371\Desktop\multiAgents\data\CNKI_AKG\citizen_knowledge
```

If CNKI changes its page layout or no download buttons are visible, the script saves an HTML snapshot and screenshot inside the query output folder.
