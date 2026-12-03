# diskclean

Find and remove the space developer tools quietly use on a Mac: package manager
caches, Xcode data, Docker images, local AI models, build folders in projects you
haven't touched in a while, and the Time Machine local snapshots that keep all of it
on disk after you delete it.

It's one Python file using only the standard library. By default it only scans, and
nothing is deleted until you pass `--clean` and confirm.

An example scan (sizes vary from Mac to Mac):

```
$ diskclean
Free space: 76.8G. Scanning 24 cleaners…

Cleaner            Risk        Size   Reclaim  Note
------------------------------------------------------------------------------
ollama             review     24.0G     24.0G  models: llama3.1:8b, qwen3:14b, nomic-embed-text:latest (re-pull to use)
claude-vm          review     11.7G     11.7G  Claude desktop VM image, downloaded again when needed; quit Claude first
pnpm               safe        3.3G     ≤3.3G  removes packages no project references
vscode-updates     safe      979.3M    979.3M
npm                safe      542.4M    542.4M
conda              safe      426.4M   ≤426.4M  keeps packages used by environments
homebrew           safe      125.5M   ≤125.5M  brew cleanup --prune=30
projects           review      5.6G      132K  3 of 28 build folders in idle projects
ios-devicesupport  safe        6.6G        0B  keeps the newest iOS version
docker             review      5.9G        0B  Docker is not running: start Docker Desktop to clean it
tm-snapshots       review        0B        0B  20 Time Machine local snapshot(s), size unknown; run last so they release what this run deleted
------------------------------------------------------------------------------
Total                                  41.1G  (5.3G safe)

Nothing was changed. Run with --clean to remove (add -v to list items).
```

## Install

Requires macOS and Python 3.9 or later (the `python3` that comes with Xcode's
command line tools works).

Download the file, read it, and run it:

```
curl -O https://raw.githubusercontent.com/crazzybot/diskclean/main/diskclean.py
python3 diskclean.py
```

Or install it as a command from a clone:

```
pipx install .        # or: uv tool install .
diskclean
```

## Usage

```
diskclean                  # scan: show each cleaner, its size and what would be removed
diskclean -v               # also list each item, and what to check for review cleaners
diskclean --clean          # scan, then ask per cleaner before removing
diskclean --clean --yes    # remove everything marked safe without asking
diskclean --only npm,uv    # limit to some cleaners
diskclean --older-than 60d # change the age limit (default 30 days)
diskclean --clean --hold   # move files to ~/.diskclean/hold instead of deleting them
diskclean --held           # list what is held, and how to put an item back
diskclean --purge-held     # delete everything held and free the space
```

### Undo with `--hold`

With `--hold`, files are moved to `~/.diskclean/hold/<date>_<time>/` under their full
original path instead of being deleted, so you can check that everything still works
first. `--held` lists what's held and prints the `mv` command to put an item back, and
`--purge-held` frees the space. Cleaners that run a tool's own cleanup command (npm, uv,
Homebrew, Docker, `tmutil` and so on) can't be held.

## What it cleans

Each cleaner is marked **safe** (the tool downloads or rebuilds it automatically when
needed) or **review** (losing it costs something, so it always asks, even with
`--yes`). When the tool that owns a cache has its own cleanup command, diskclean
calls it instead of deleting files.

| Cleaner | How it cleans | Risk |
|---|---|---|
| npm, Yarn, pnpm, uv, pip, conda, Go | the tool's own cache cleanup command | safe |
| Homebrew | `brew cleanup --prune=30` | safe |
| Gradle | `~/.gradle/caches` and old wrapper versions | safe |
| Maven | artifacts in `~/.m2/repository` older than the age limit | safe |
| Coursier, puppeteer, cpptools, VS Code updates | delete the cache folder | safe |
| Xcode DerivedData | projects not modified within the age limit | safe |
| iOS DeviceSupport | all but the newest iOS version | safe |
| Simulators | `xcrun simctl delete unavailable` | safe |
| Temp and logs | files in `$TMPDIR` and `~/Library/Logs` older than 7 days | safe |
| Docker | `docker system prune -a` (volumes are kept) | review |
| Android | `~/.android` and the Android SDK | review |
| Project build folders | `node_modules`, `.venv`, `target`, `build`, `.next`, `dist` in projects idle for the age limit | review |
| Ollama | all local models in `~/.ollama/models` | review |
| Claude VM | Claude desktop's agent VM image | review |
| Time Machine snapshots | `tmutil deletelocalsnapshots` for Time Machine local snapshots (runs last) | review |

Cleaners for tools you don't have are skipped. Project build folders are looked for
under `~/Development`, `~/Projects`, `~/dev`, `~/src`, `~/code`, `~/workspace`, `~/work`
and `~/repos`.

Whole caches are cleared regardless of age, because they are written to almost every
day. The age limit applies to things that age one by one: DerivedData projects, Maven
artifacts, Gradle wrappers, Homebrew downloads and project build folders. For a
project, age means the newest change to any file outside its build folders.

### Before you clean a review cleaner

| Cleaner | What you lose | Check first |
|---|---|---|
| Docker | images not used by a container, stopped containers, build cache | `docker images`, `docker ps -a` |
| Android | all emulators with their data, and the SDK | `ls ~/.android/avd` |
| Project build folders | dependency and build folders, recreated by `npm install`, `uv sync` etc. | `diskclean -v --only projects`: projects that may no longer build |
| Ollama | all local models, downloaded again with `ollama pull` | `ollama list`; save custom models with `ollama show <name> --modelfile` |
| Claude VM | the VM image, downloaded again (about 11 GB) on next use | quit Claude desktop first |
| Time Machine snapshots | restoring from before the snapshot while the backup disk is away | `tmutil latestbackup` |

## Safety

- Scanning never changes anything; removal needs `--clean`.
- `review` cleaners always ask, even with `--yes`.
- Files are deleted directly, not moved to the Trash (that would free no space). Use
  `--hold` if you want an undo.
- Only paths under your home folder and `$TMPDIR` are deleted, never anything under
  `~/Documents`, `~/Desktop`, `~/Pictures`, `~/Movies`, `~/Music` or iCloud Drive.
  Snapshots are removed through `tmutil`.
- Symlinks are not followed while deleting.
- Nothing needs `sudo`.
- Each run appends what it removed to `~/.diskclean.log`.

## Why free space may not go up right away

macOS keeps Time Machine local snapshots of your disk. A snapshot taken before a clean
still holds everything that was deleted, so Finder's free space only grows once the
snapshot expires or is removed. That's why the `tm-snapshots` cleaner runs last.

## License

MIT
