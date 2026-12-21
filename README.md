# inbox-sweep

Keeps Downloads (and optionally the Desktop) clear by filing things into Documents, with your approval each time.
Built and tested for Windows 11 with Python 3.11+. The scanner and executor use only the standard library.

| File | Does |
|---|---|
| `scan.py` | Read-only report: duplicates, extracted zips, installers, odd files |
| `execute.py` | Runs an approved plan. Dry run by default; sends trash to the Recycle Bin; never overwrites |
| `reminder.py` | Weekday check that asks only when a sweep is due |
| `skill/` | Instructions for Claude Code |
| `schedule-prompt.md` | Prompt for a recurring Claude desktop task |

## Setup
1. `copy config.example.json config.local.json`, then edit it. `config.local.json` is gitignored.
   `Downloads`, `Documents` and `Desktop` resolve to the real folders, including when OneDrive redirects them.
2. `python scan.py` to see a report.
3. Choose how it recurs, below. Put the folder in its permanent home first, because both options store its path.

### Option A: scheduled in the Claude desktop app
Claude scans, then tells you what it intends to recycle and file. Nothing moves until you reply yes.
Ask Claude Code: "Create a scheduled task for Mondays at 10:00 using `schedule-prompt.md`, with `{{REPO}}` replaced by
this folder." Set the first date with `python reminder.py --set-next YYYY-MM-DD`.
It wakes weekly but stops at once unless the date set by `every_weeks` has arrived. The app must be open;
if it is closed, the check runs at the next launch.

### Option B: Windows pop-up reminder
For use with the `claude` command-line tool. `.\install.ps1 -WhatIf` previews; `.\install.ps1` installs the skill and a
Task Scheduler entry. Use A or B, not both.

Optional: `pip install pypdf openpyxl` lets the executor compare PDF text and spreadsheet cells.
Without them, those near-duplicates are refused rather than guessed.

## Use
Ask Claude Code to "sweep my inbox", or by hand:

    python scan.py
    python execute.py plan.json                  # dry run, prints an approval code
    python execute.py plan.json --apply CODE     # runs exactly that plan
    python execute.py --undo MANIFEST.tsv        # preview moving things back

Reminder: `python reminder.py --status | --reset | --set-next 2027-01-11 | --preview | --auto-open`

With the pop-up reminder:

- **Run Now** opens a terminal with the AI CLI. If the CLI in `ai_command` is not installed, it runs the scan and
  copies the prompt to the clipboard.
- **Tomorrow** (Monday on Fridays, also Escape) asks again then. **Skip** waits for the next cycle.
- Ignored for two hours, it closes and asks again the next weekday.
- An unreadable state file shows an error instead of counting as due.

State and move manifests are in `%USERPROFILE%\.inbox-sweep`. Manifests list your file names, so keep them out of git.

## Turn it off
- Option A: pause or delete the task under Scheduled in the Claude app.
- Option B, pause: `Disable-ScheduledTask -TaskName 'Inbox Sweep Reminder'`
- Option B, uninstall: `.\uninstall.ps1`, then delete this folder and `%USERPROFILE%\.inbox-sweep`.

## Limits
- "Installed" for an installer is a name match against installed apps. Compare versions before trashing.
- macOS trash works in `execute.py`, but the scheduler, dialog launcher and app checks are Windows-only.
- Cloud-only OneDrive files are listed but never read, so their duplicates are not detected.

## Tests
`python -m unittest discover tests`. They use temporary folders and never touch your real files or Recycle Bin.

## Licence
MIT. See [LICENSE](LICENSE).
