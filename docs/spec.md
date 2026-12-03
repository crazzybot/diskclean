# Disk cleanup tool — spec

Status: Accepted · 2026-12-01

## Problem

On a Mac used for development, the disk fills up with data nobody chose to keep: package
manager caches, Xcode data, Docker images, local AI models, and build folders in old
projects. macOS reports much of it as "System Data", which doesn't say what it is or
whether it's safe to remove. Together it often adds up to tens of GB, sometimes more than
100 GB. Cleaning it by hand means remembering a dozen locations and commands each time.

## Goal

A single command that finds space that is safe to reclaim, shows what it found with sizes,
and removes it after confirmation. It should be safe to run every few weeks without thinking.

Non-goals: a general "Mac cleaner" (system caches, mail attachments, duplicate photos),
cleaning other users' files, anything needing `sudo`.

## Where the space goes

| Location | What it is |
|---|---|
| `~/Library/Caches` | caches of Yarn, pip, Homebrew, Coursier, cpptools, browsers and apps |
| `~/.npm`, `~/Library/pnpm`, `~/.cache` | npm cache, pnpm store, uv and puppeteer caches |
| `~/Library/Containers/com.docker.docker` | Docker Desktop disk image |
| `~/Library/Developer/Xcode` | DerivedData (build output), iOS DeviceSupport (symbols for each iOS version a device ran) |
| `~/Library/Developer/CoreSimulator` | simulators and their data |
| `~/.android`, `~/Library/Android/sdk` | Android emulators (AVDs) and SDK |
| `~/.gradle`, `~/.m2`, `~/go/pkg`, conda `pkgs` | Gradle, Maven, Go and conda caches |
| `~/.ollama/models` | local AI models, often several GB each |
| `~/Library/Application Support/Claude/vm_bundles` | Claude desktop's agent VM image |
| project folders | `node_modules`, `.venv`, `target`, `build` etc. in projects nobody works on |
| Time Machine local snapshots | keep deleted files on disk until the snapshot expires |

## Approach

A single Python 3 script, `diskclean.py`, standard library only, run from the terminal.
No GUI app: a script is much simpler to write, read and change, and the job is run
occasionally by developers who are comfortable in a terminal. A single file can be read in
full before it's run, which matters for a tool that deletes things.

The script is a list of **cleaners**. Each cleaner knows one kind of data and how to
measure it and remove it:

- `name`, `description`
- `paths` it measures
- `clean`: either a native command (preferred) or a rule for deleting files
- `risk`: `safe` (re-downloaded automatically when needed) or `review` (losing it costs
  something, e.g. a simulator's data)

Where the tool that owns the cache has its own cleanup command, the cleaner calls it
instead of deleting files, because the tool knows what is in use and keeps its index
consistent.

## Cleaners

| Cleaner | How it cleans | Risk |
|---|---|---|
| npm | `npm cache clean --force` | safe |
| Yarn | `yarn cache clean` | safe |
| pnpm | `pnpm store prune` | safe |
| uv | `uv cache prune`, or `uv cache clean` when stale | safe |
| pip | `pip cache purge` | safe |
| Homebrew | `brew cleanup --prune=30` | safe |
| conda | `conda clean --all -y` | safe |
| Gradle | delete `~/.gradle/caches` and old `wrapper/dists` versions | safe |
| Maven | delete artifacts in `~/.m2/repository` not accessed for the age limit | safe |
| Go | `go clean -modcache` | safe |
| Coursier, puppeteer, cpptools, VS Code updates | delete the folder | safe |
| Xcode DerivedData | delete project folders not modified for the age limit | safe |
| iOS DeviceSupport | delete all but the newest iOS version | safe |
| Simulators | `xcrun simctl delete unavailable` | safe |
| Docker | `docker system prune -a` (all unused images, stopped containers, networks, build cache; volumes are kept) | review |
| Android | delete `~/.android` (emulators, AVDs) and the Android SDK in `~/Library/Android/sdk`, for Macs no longer used for Android development | review |
| Project build folders | `node_modules`, `.venv`, `target`, `build`, `.next`, `dist` in projects not modified for the age limit | review |
| Temp and logs | files in `$TMPDIR` and `~/Library/Logs` older than 7 days | safe |
| Ollama | delete `~/.ollama/models` (all local models; pull again with `ollama pull`) | review |
| Claude VM | delete `~/Library/Application Support/Claude/vm_bundles` (Claude desktop downloads it again when needed; quit Claude first) | review |
| Time Machine snapshots | `tmutil deletelocalsnapshots <date>` for each `com.apple.TimeMachine` local snapshot, run after every other cleaner so it releases what they deleted; the macOS `os.update` snapshots are left alone | review |

## "Not used for some time"

Something counts as stale when nothing inside it was modified within the **age limit**, by
default **30 days**, set with `--older-than 30d`. The age limit applies to things that age
one by one: Xcode DerivedData projects, Maven artifacts, Gradle wrapper versions, Homebrew
downloads (`--prune`) and project build folders.

Whole package-manager caches (npm, Yarn, pnpm, uv, pip, conda, Go, Gradle caches,
Coursier, puppeteer, cpptools, VS Code updates) are cleared regardless of age: they are
written to almost daily, so an age check would never clean them, and the tools download
what they need again.

Modification time is used, not access time: macOS updates access time lazily, and simply
running the scan (or Spotlight, or Time Machine) would reset it.

For project build folders the age is that of the project, the newest modification of any
file outside the build folder itself, so a project you touched last week keeps its
`node_modules` even if the folder itself is old.

## Usage

```
diskclean.py                  # scan: show each cleaner, its size and what would be removed
diskclean.py --clean          # same, then ask per cleaner before removing
diskclean.py --clean --yes    # remove everything marked safe without asking
diskclean.py --only npm,uv    # limit to some cleaners
diskclean.py --older-than 60d
diskclean.py --clean --hold   # move deleted files to a hold folder instead (see below)
diskclean.py --held           # list what is held
diskclean.py --purge-held     # delete everything held and free the space
```

Scan output is a table sorted by reclaimable size, with a total, and the free space
before and after a clean.

## Reviewing a `review` cleaner

Before a `review` cleaner asks (and in a scan with `-v`), it prints what you lose and how to
check it first:

| Cleaner | What you lose | Check first |
|---|---|---|
| Docker | images not used by a container, stopped containers, build cache (volumes kept) | `docker images`, `docker ps -a`: images built locally that can't be rebuilt or pulled, containers to keep |
| Android | all emulators with their data, and the SDK | `ls ~/.android/avd`: an emulator whose data you still need |
| Project build folders | dependency and build folders, recreated by `npm install`, `uv sync`, `cargo build` etc. | `-v` for the list; projects that may no longer build (old Node or Python, private registries), a `.venv` with packages missing from the requirements |
| Ollama | all local models, downloaded again with `ollama pull` | `ollama list`; save a model made with `ollama create` with `ollama show <name> --modelfile` |
| Claude VM | the agent VM image, downloaded again (about 11 GB) on next use | quit Claude desktop and check no session is running |
| Time Machine snapshots | restoring files from before the snapshot while the backup disk is disconnected | `tmutil latestbackup`: if the last backup is recent, nothing is lost |

## Holding instead of deleting

With `--hold`, a clean moves the files it would delete into
`~/.diskclean/hold/<date>_<time>/`, under their full original path, and writes a
`manifest.tsv` with each item's size and original path. It's an undo for people who want to
check the result first. Holding frees no space until it is purged, so deleting directly
stays the default.

- `--held` lists each held batch with its size and largest items, and prints the `mv`
  command that puts an item back.
- `--purge-held` deletes all held batches after asking (or without asking, with `--yes`).
- A scan shows how much is held from earlier runs.
- Only cleaners that delete files can be held. Cleaners that run the tool's own command
  (npm, Yarn, pnpm, uv, pip, Homebrew, conda, Go, simulators, Docker, Time Machine
  snapshots) can't be undone; with `--hold`, their question says so.
- Files are moved with a rename, which is instant on the same volume. An item on another
  volume is left in place and reported, never copied.

## Safety

- Scanning never changes anything; removal needs `--clean`.
- `review` cleaners always ask, even with `--yes`.
- Deleted files are removed directly, not moved to the Trash, since moving them would not
  free any space until the Trash is emptied. For an undo, use `--hold` (above), which moves
  them to diskclean's own hold folder: writing to `~/.Trash` from a terminal needs Full Disk
  Access, and Finder can't put back what a script moved there.
- Only paths under the home folder and `$TMPDIR` are ever deleted (Time Machine snapshots are
  removed through `tmutil`, never by deleting files), and never anything
  under `~/Documents`, `~/Desktop`, `~/Pictures`, `~/Movies`, `~/Music` or iCloud Drive.
- The script follows no symlinks while deleting.
- Project folders are searched for under `~/Development`, `~/Projects`, `~/dev`, `~/src`,
  `~/code`, `~/workspace`, `~/work` and `~/repos`.
- Each run appends what it removed and how much it freed to `~/.diskclean.log`.

## Done when

- A scan lists every cleaner above whose tool or data exists on the Mac, leaves out the
  others, and shows sizes that match `du` within a few percent.
- After a clean of the safe cleaners, the tools whose caches were cleaned still work: an
  `npm install`, `uv sync`, Xcode build and `brew install` each succeed.
- On a Mac without Docker, Xcode, Ollama or Time Machine, the scan still completes and
  nothing fails.
