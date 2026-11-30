# PlugCensus

**Find out which plugins you actually use in your REAPER projects — and which ones are gathering dust on your drive.**

PlugCensus scans your `.rpp` project files and compares them with plugin folders on your computer. It builds a clear inventory of plugin usage, highlights possible matches and confident unused candidates, and lets you open or export the results. The scan is read-only: PlugCensus never moves, deletes, or edits your projects or plugins.

## Why PlugCensus?

Plugin collections grow quickly. Over time, it becomes difficult to remember:

- which plugins are used across your projects;
- where a plugin appears — track, item, master, or record/input FX;
- whether an installed plugin is genuinely unused or only lacks a reliable match; and
- which plugin folders deserve a cleanup.

PlugCensus gives you an overview in one window so you can make that decision yourself, instead of guessing or uninstalling plugins at random.

## What it does

- **Scans REAPER projects recursively** for VST, VST3, CLAP, JS, AU, DX, LV2, ARA, and video-effect entries.
- **Inventories installed plugins** from common Windows locations or folders that you add yourself.
- **Reports every occurrence** with project name, track, FX chain, format, and identity details.
- **Matches plugins conservatively** using VST3 class IDs, REAPER VST cache IDs, library filenames, exact names, and a clearly labeled fuzzy-name fallback.
- **Marks uncertain matches** as `Possible match`, so they can be reviewed instead of being assumed to be unused.
- **Searches and sorts** plugin lists by name or usage count.
- **Opens or reveals** a project or plugin location in your operating system's file manager.
- **Exports project usage, installed inventory, or a plugin summary** to CSV or text.
- **Remembers your folders and sorting preferences** in a local settings file.

## Quick start

### Requirements

- Python 3
- Tkinter (included with most standard Python installations)

PlugCensus uses the Python standard library and does not require third-party packages.

### Run from source

```bash
python PlugCensus.py
```

On Windows, you can also start it with:

```bat
python PlugCensus.py
```

1. Choose a folder containing your REAPER projects.
2. Review or add folders in **Installed plugin folders**.
3. Click **Scan projects**.
4. Click **Scan installed plugins**.
5. Select a plugin to inspect where it is used or where the installed file lives.

Both scans can run independently, and PlugCensus will compare the results as soon as both sets of data are available.

## Understanding the results

| Status | Meaning |
|---|---|
| `Used (library match)` | A project library filename matches an installed binary. |
| `Used (REAPER ID match)` | REAPER's cached VST ID confirms the match. |
| `Used (exact name match)` | The normalized plugin name matches exactly. |
| `Possible match` | The names are similar, but the match should be checked manually. |
| `No identity match` | No confident match was found with the available project and installed-plugin data. |

The plugin list may also include **zero-use candidates** from the installed inventory. Treat these as candidates for review—not as automatic proof that a plugin is unused.

## Exporting reports

PlugCensus provides three exports:

- **Export project report CSV** — detailed plugin occurrences from all scanned projects.
- **Export installed inventory CSV** — installed files and their match status.
- **Export plugin list TXT** — a readable, usage-ranked summary grouped by project.

Exports are written only when you choose a destination.

## A few important notes

- PlugCensus is a **read-only inventory tool**. It never removes plugin files or modifies `.rpp` projects.
- A plugin that appears in a project may be missing from your configured plugin folders; an installed plugin may be absent from project files.
- Some plugin formats and project entries do not expose stable IDs. In those cases, PlugCensus falls back to filenames or names and may label the result as a possible match.
- DLL files are discovered as possible VST2 plugins; a folder containing non-plugin DLLs may therefore produce extra inventory entries.
- Bundled or portable plugin layouts can be added manually as custom plugin folders.
- Search is case-insensitive. Press `Ctrl+F` to focus the search box, or `Esc` to clear it.

## Data and settings

PlugCensus does not upload scans or project data. Settings are stored locally at:

- `%APPDATA%\ReaperPluginUsage\settings.json` on Windows, when `APPDATA` is available;
- otherwise, `ReaperPluginUsage/settings.json` in the user's home directory.

The saved settings include the last project folder, plugin folders, and sort preferences.

## License

See [the repository license](LICENSE), if present.
