#!/usr/bin/env python3
"""diskclean: find and remove developer caches and stale build output on macOS.

    diskclean.py                  scan only: show what each cleaner would remove
    diskclean.py --clean          scan, then ask per cleaner before removing
    diskclean.py --clean --yes    remove everything marked safe without asking
    diskclean.py --only npm,uv    limit to some cleaners
    diskclean.py --older-than 60d
    diskclean.py --clean --hold   move deleted files to ~/.diskclean/hold instead
    diskclean.py --held           list what is held; --purge-held deletes it

See docs/spec.md for what is cleaned and why.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()
TMP = Path(os.environ.get("TMPDIR", "/tmp")).resolve()
LOG = HOME / ".diskclean.log"
HOLD_ROOT = HOME / ".diskclean" / "hold"
PROTECTED = [HOME / d for d in ("Documents", "Desktop", "Pictures", "Movies", "Music",
                                "Library/Mobile Documents")]
PROJECT_ROOTS = [HOME / "Development", HOME / "Projects", HOME / "dev", HOME / "src", HOME / "code", HOME / "workspace", HOME / "work", HOME / "repos",]
TEMP_AGE_DAYS = 7
DAY = 86400
NOW = time.time()

TOOL_FALLBACKS = {"conda": [HOME / "miniforge3/bin/conda", HOME / "miniconda3/bin/conda",
                            HOME / "anaconda3/bin/conda"],
                  "go": [Path("/usr/local/go/bin/go"), Path("/opt/homebrew/bin/go")]}


# ---------------------------------------------------------------- helpers

@dataclass
class Plan:
    name: str
    risk: str                      # "safe" or "review"
    size: int = 0                  # current footprint
    reclaim: int = 0               # estimated reclaimable bytes
    approx: bool = False           # reclaim is an upper bound
    note: str = ""
    review: str = ""               # for review cleaners: what is lost and how to check
    commands: list = field(default_factory=list)   # argv lists to run
    deletes: list = field(default_factory=list)    # (Path, bytes)

    @property
    def actionable(self) -> bool:
        return bool(self.commands or self.deletes)


def human(n: float) -> str:
    for unit in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if unit in "BK" else f"{n:.1f}{unit}"
        n /= 1024
    return str(n)


def du(path: Path) -> int:
    """Bytes on disk, via du (much faster than walking in Python)."""
    r = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True)
    try:
        return int(r.stdout.split()[0]) * 1024
    except (IndexError, ValueError):
        return 0


@dataclass
class Stats:
    size: int = 0
    newest: float = 0.0            # newest file mtime (dirs and .DS_Store ignored)
    sockets: bool = False


def tree_stats(path: Path, skip=None) -> Stats:
    """Walk a tree without following symlinks. skip(entry) prunes directories."""
    s = Stats()
    try:
        st = os.lstat(path)
    except OSError:
        return s
    s.size = st.st_blocks * 512
    if not stat.S_ISDIR(st.st_mode):
        s.newest = st.st_mtime
        s.sockets = stat.S_ISSOCK(st.st_mode)
        return s
    stack = [str(path)]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    est = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(est.st_mode):
                    if skip and skip(e):
                        continue
                    s.size += est.st_blocks * 512
                    stack.append(e.path)
                    continue
                s.size += est.st_blocks * 512
                if stat.S_ISSOCK(est.st_mode):
                    s.sockets = True
                if e.name != ".DS_Store":
                    s.newest = max(s.newest, est.st_mtime)
    if not s.newest:
        s.newest = st.st_mtime
    return s


def which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for p in TOOL_FALLBACKS.get(name, []):
        if p.exists():
            return str(p)
    return None


def run(argv, timeout=600) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def is_under(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def allowed(p: Path) -> bool:
    """Only paths strictly inside $HOME or $TMPDIR, never in protected folders."""
    real = Path(os.path.abspath(p)).parent.resolve() / p.name   # final symlink not followed
    if real in (HOME, TMP):
        return False
    if not (is_under(real, HOME.resolve()) or is_under(real, TMP)):
        return False
    return not any(is_under(real, d.resolve()) for d in PROTECTED)


def _force_writable(func, path, _exc):
    # Go's module cache and some package stores are read-only.
    try:
        os.chmod(os.path.dirname(path), 0o700)
        if os.path.isdir(path) and not os.path.islink(path):
            os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def hold(p: Path, batch: Path, size: int) -> Path:
    """Move p into the hold batch, keeping its full path, so it can be moved back."""
    if not allowed(p):
        raise PermissionError(f"refusing to move {p}")
    dest = batch / str(Path(os.path.abspath(p))).lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(p, dest)      # same volume: instant, frees nothing until purged
    except OSError as e:
        if e.errno == 18:       # EXDEV: another volume, moving would copy
            raise OSError(f"on another volume, can't be held; left in place") from None
        raise
    with open(batch / "manifest.tsv", "a") as f:
        f.write(f"{size}\t{p}\n")
    return dest


def remove(p: Path) -> None:
    if not allowed(p):
        raise PermissionError(f"refusing to delete {p}")
    if p.is_symlink() or not p.is_dir():
        p.unlink(missing_ok=True)
    elif sys.version_info >= (3, 12):
        shutil.rmtree(p, onexc=_force_writable)
    else:
        shutil.rmtree(p, onerror=lambda f, path, exc: _force_writable(f, path, exc))


# ---------------------------------------------------------------- cleaners

def whole_cache(name, path, cmd=None, extra=(), approx=False, note=""):
    """A cache cleared regardless of age, by its own command when available."""
    def scan(ctx):
        p = HOME / path
        if not p.exists():
            return None
        plan = Plan(name, "safe", approx=approx, note=note)
        plan.size = plan.reclaim = du(p)
        exe = which(cmd[0]) if cmd else None
        if exe:
            plan.commands.append([exe, *cmd[1:]])
        else:
            plan.deletes.append((p, plan.size))
            if cmd:
                plan.note = plan.note or f"{cmd[0]} not found: deleting the folder"
        for x in extra:
            xp = HOME / x
            if xp.exists():
                n = du(xp)
                plan.size += n
                plan.reclaim += n
                plan.deletes.append((xp, n))
        return plan
    return scan


def stale_children(parent: Path, max_age: float) -> list[tuple[Path, int]]:
    out = []
    if parent.is_dir():
        for child in parent.iterdir():
            if not child.is_dir() or child.is_symlink():   # keep marker files like CACHEDIR.TAG
                continue
            s = tree_stats(child)
            if NOW - s.newest > max_age:
                out.append((child, s.size))
    return out


def homebrew(ctx):
    p = HOME / "Library/Caches/Homebrew"
    exe = which("brew")
    if not p.exists() or not exe:
        return None
    plan = Plan("homebrew", "safe", size=du(p))
    days = int(ctx.age / DAY)
    r = run([exe, "cleanup", f"--prune={days}", "--dry-run"], timeout=300)
    m = re.search(r"free approximately ([\d.]+)([KMGT]?)B", r.stdout if r else "")
    if m:
        plan.reclaim = int(float(m.group(1)) * 1024 ** " KMGT".index(m.group(2) or " "))
    else:
        plan.reclaim, plan.approx = plan.size, True
    plan.note = f"brew cleanup --prune={days}"
    plan.commands.append([exe, "cleanup", f"--prune={days}"])
    return plan


def gradle(ctx):
    root = HOME / ".gradle"
    if not root.exists():
        return None
    plan = Plan("gradle", "safe", note="caches cleared; wrapper versions by age")
    caches = root / "caches"
    if caches.exists():
        n = du(caches)
        plan.deletes.append((caches, n))
    plan.deletes += stale_children(root / "wrapper/dists", ctx.age)
    plan.deletes += stale_children(root / "daemon", ctx.age)
    plan.size = du(root)
    plan.reclaim = sum(n for _, n in plan.deletes)
    return plan


def maven(ctx):
    repo = HOME / ".m2/repository"
    if not repo.exists():
        return None
    plan = Plan("maven", "safe", size=du(repo), note="artifact versions by age")
    for dirpath, dirnames, _ in os.walk(repo):
        if not dirnames:                       # leaf = one artifact version
            p = Path(dirpath)
            s = tree_stats(p)
            if NOW - s.newest > ctx.age:
                plan.deletes.append((p, s.size))
    plan.reclaim = sum(n for _, n in plan.deletes)
    return plan


def go_modcache(ctx):
    exe = which("go")
    p = HOME / "go/pkg/mod"
    if exe:
        r = run([exe, "env", "GOMODCACHE"])
        if r and r.stdout.strip():
            p = Path(r.stdout.strip())
    if not p.exists():
        return None
    plan = Plan("go", "safe")
    plan.size = plan.reclaim = du(p)
    if exe:
        plan.commands.append([exe, "clean", "-modcache"])
    else:
        plan.deletes.append((p, plan.size))
    return plan


def derived_data(ctx):
    p = HOME / "Library/Developer/Xcode/DerivedData"
    if not p.exists():
        return None
    plan = Plan("xcode-deriveddata", "safe", size=du(p), note="projects by age")
    plan.deletes = stale_children(p, ctx.age)
    plan.reclaim = sum(n for _, n in plan.deletes)
    return plan


def ios_version(name: str) -> tuple:
    m = re.search(r"(\d+(?:\.\d+)+)", name)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def device_support(ctx):
    p = HOME / "Library/Developer/Xcode/iOS DeviceSupport"
    if not p.is_dir():
        return None
    entries = sorted((c for c in p.iterdir() if c.is_dir()), key=lambda c: ios_version(c.name))
    plan = Plan("ios-devicesupport", "safe", size=du(p))
    if entries:
        plan.note = f"keeps {entries[-1].name}"
        plan.deletes = [(c, du(c)) for c in entries[:-1]]
    plan.reclaim = sum(n for _, n in plan.deletes)
    return plan


def simulators(ctx):
    devices = HOME / "Library/Developer/CoreSimulator/Devices"
    if not devices.exists() or not which("xcrun"):
        return None
    plan = Plan("simulators", "safe", size=du(devices.parent), note="unavailable simulators")
    r = run(["xcrun", "simctl", "list", "devices", "unavailable", "-j"], timeout=120)
    udids = []
    if r and r.returncode == 0:
        for devs in json.loads(r.stdout).get("devices", {}).values():
            udids += [d["udid"] for d in devs]
    plan.reclaim = sum(du(devices / u) for u in udids if (devices / u).exists())
    if udids:
        plan.commands.append(["xcrun", "simctl", "delete", "unavailable"])
        plan.note = f"{len(udids)} unavailable simulators"
    return plan


DOCKER_UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}


def docker(ctx):
    container = HOME / "Library/Containers/com.docker.docker"
    exe = which("docker")
    if not exe or not container.exists():
        return None
    plan = Plan("docker", "review", size=du(container),
                note="docker system prune -a (volumes kept); disk image may need compacting",
                review=REVIEW["docker"])
    r = run([exe, "system", "df", "--format", "{{json .}}"], timeout=30)
    if not r or r.returncode != 0:
        plan.note = "Docker is not running: start Docker Desktop to clean it"
        return plan
    for line in r.stdout.splitlines():
        row = json.loads(line)
        if row.get("Type") == "Local Volumes":
            continue
        m = re.match(r"([\d.]+)\s*([kKMGT]?B)", row.get("Reclaimable", ""))
        if m:
            plan.reclaim += int(float(m.group(1)) * DOCKER_UNITS[m.group(2)])
    plan.commands.append([exe, "system", "prune", "-a", "-f"])
    return plan


def android(ctx):
    paths = [p for p in (HOME / ".android", HOME / "Library/Android/sdk") if p.exists()]
    if not paths:
        return None
    plan = Plan("android", "review", note="emulators and SDK (not used any more)",
                review=REVIEW["android"])
    plan.deletes = [(p, du(p)) for p in paths]
    plan.size = plan.reclaim = sum(n for _, n in plan.deletes)
    return plan


# Shown before a review cleaner asks: what you lose, and how to check it first.
REVIEW = {
    "docker": "Removes every image not used by a container, all stopped containers and the "
              "build cache; volumes are kept. Check `docker images` and `docker ps -a` for images "
              "you built locally and can't rebuild or pull again, and containers you want to keep.",
    "android": "Removes all emulators with their data and snapshots, and the Android SDK. Check "
               "`ls ~/.android/avd` for an emulator whose data you still need.",
    "projects": "Removes dependency and build folders in projects untouched for the age limit; "
                "`npm install`, `uv sync`, `cargo build` etc. recreate them. Run with -v to see the "
                "list, and check for projects that may no longer build (old Node or Python, private "
                "registries) or a .venv with packages not in the project's requirements.",
    "ollama": "Removes all local models; `ollama pull <name>` downloads them again. Run "
              "`ollama list`; a model you made with `ollama create` can't be pulled: save it first "
              "with `ollama show <name> --modelfile > <name>.Modelfile`.",
    "claude-vm": "Removes the VM image Claude desktop uses for agent sessions; it is downloaded "
                 "again (about 11 GB) the next time one runs. Quit Claude desktop first, and check "
                 "no session is running.",
    "tm-snapshots": "Removes Time Machine's local snapshots, which let you restore files from "
                    "before the snapshot while the backup disk is not connected. Check "
                    "`tmutil latestbackup`: if the last backup is recent, nothing is lost.",
}


# Build folders inside projects: name -> how to recognise real build output.
BUILD_DIRS = {
    "node_modules": ("always", None),
    ".venv": ("inside", "pyvenv.cfg"),
    "venv": ("inside", "pyvenv.cfg"),
    "target": ("sibling", {"Cargo.toml", "pom.xml", "build.sbt"}),
    "build": ("sibling", {"build.gradle", "build.gradle.kts", "package.json", "CMakeLists.txt",
                          "setup.py", "pyproject.toml"}),
    "dist": ("sibling", {"package.json", "setup.py", "pyproject.toml"}),
    ".next": ("sibling", {"package.json"}),
    ".gradle": ("sibling", {"build.gradle", "build.gradle.kts", "settings.gradle",
                            "settings.gradle.kts"}),
}


def is_build_dir(name: str, full: str, siblings: set) -> bool:
    rule = BUILD_DIRS.get(name)
    if not rule:
        return False
    kind, arg = rule
    if kind == "always":
        return True
    if kind == "inside":
        return os.path.exists(os.path.join(full, arg))
    return bool(arg & siblings)


def projects(ctx):
    found = []
    for root in PROJECT_ROOTS:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            siblings = set(dirnames) | set(filenames)
            keep = []
            for d in dirnames:
                full = os.path.join(dirpath, d)
                if d == ".git" or os.path.islink(full):
                    continue
                if is_build_dir(d, full, siblings):
                    found.append(full)
                else:
                    keep.append(d)
            dirnames[:] = keep
    if not found:
        return None
    found_set = set(found)
    skip = lambda e: e.name == ".git" or e.path in found_set
    ages = {}
    stale = []
    for b in found:
        proj = os.path.dirname(b)
        if proj not in ages:
            ages[proj] = tree_stats(Path(proj), skip=skip).newest
        if NOW - ages[proj] > ctx.age:
            stale.append(Path(b))
    with ThreadPoolExecutor(8) as ex:
        sizes = list(ex.map(du, stale))
        all_size = sum(ex.map(du, map(Path, found)))
    plan = Plan("projects", "review", size=all_size,
                note=f"{len(stale)} of {len(found)} build folders in idle projects",
                review=REVIEW["projects"])
    plan.deletes = list(zip(stale, sizes))
    plan.reclaim = sum(sizes)
    return plan


def ollama(ctx):
    models = HOME / ".ollama/models"
    if not models.exists():
        return None
    names = []
    manifests = models / "manifests"
    if manifests.is_dir():   # manifests/<registry>/<namespace>/<model>/<tag>
        for tag in manifests.glob("*/*/*/*"):
            names.append(f"{tag.parent.name}:{tag.name}")
    plan = Plan("ollama", "review",
                note="models: " + (", ".join(sorted(names)) or "none") + " (re-pull to use)",
                review=REVIEW["ollama"])
    plan.size = plan.reclaim = du(models)
    plan.deletes.append((models, plan.size))
    return plan


def claude_vm(ctx):
    p = HOME / "Library/Application Support/Claude/vm_bundles"
    if not p.exists():
        return None
    plan = Plan("claude-vm", "review",
                note="Claude desktop VM image, downloaded again when needed; quit Claude first",
                review=REVIEW["claude-vm"])
    plan.size = plan.reclaim = du(p)
    plan.deletes.append((p, plan.size))
    return plan


def tm_snapshots(ctx):
    """Time Machine local snapshots hold deleted files; removing them releases the space.
    Only com.apple.TimeMachine snapshots are touched, never the macOS update ones."""
    exe = which("tmutil")
    if not exe:
        return None
    r = run([exe, "listlocalsnapshotdates", "/"], timeout=60)
    dates = [l.strip() for l in (r.stdout if r else "").splitlines()
             if re.fullmatch(r"\d{4}-\d{2}-\d{2}-\d{6}", l.strip())]
    if not dates:
        return None
    plan = Plan("tm-snapshots", "review",
                note=f"{len(dates)} Time Machine local snapshot(s), size unknown; "
                     "run last so they release what this run deleted",
                review=REVIEW["tm-snapshots"])
    plan.commands = [[exe, "deletelocalsnapshots", d] for d in dates]
    return plan


def temp_logs(ctx):
    age = TEMP_AGE_DAYS * DAY
    plan = Plan("temp-logs", "safe", note=f"older than {TEMP_AGE_DAYS} days")
    if TMP.is_dir():
        for c in TMP.iterdir():
            if c.name.startswith("com.apple.") or c.name == "TemporaryItems":
                continue
            s = tree_stats(c)
            plan.size += s.size
            if not s.sockets and NOW - s.newest > age:   # sockets: a process still uses it
                plan.deletes.append((c, s.size))
    logs = HOME / "Library/Logs"
    if logs.is_dir():
        for dirpath, _, filenames in os.walk(logs):
            for f in filenames:
                p = Path(dirpath, f)
                try:
                    st = p.lstat()
                except OSError:
                    continue
                plan.size += st.st_blocks * 512
                if stat.S_ISREG(st.st_mode) and NOW - st.st_mtime > age:
                    plan.deletes.append((p, st.st_blocks * 512))
    plan.reclaim = sum(n for _, n in plan.deletes)
    return plan


CLEANERS = {
    "npm": whole_cache("npm", ".npm/_cacache", ["npm", "cache", "clean", "--force"],
                       extra=[".npm/_npx", ".npm/_logs"]),
    "yarn": whole_cache("yarn", "Library/Caches/Yarn", ["yarn", "cache", "clean"]),
    "pnpm": whole_cache("pnpm", "Library/pnpm/store", ["pnpm", "store", "prune"], approx=True,
                        note="removes packages no project references"),
    "uv": whole_cache("uv", ".cache/uv", ["uv", "cache", "clean"]),
    "pip": whole_cache("pip", "Library/Caches/pip", ["pip3", "cache", "purge"]),
    "homebrew": homebrew,
    "conda": whole_cache("conda", "miniforge3/pkgs", ["conda", "clean", "--all", "-y"],
                         approx=True, note="keeps packages used by environments"),
    "gradle": gradle,
    "maven": maven,
    "go": go_modcache,
    "coursier": whole_cache("coursier", "Library/Caches/Coursier"),
    "puppeteer": whole_cache("puppeteer", ".cache/puppeteer"),
    "cpptools": whole_cache("cpptools", "Library/Caches/vscode-cpptools"),
    "vscode-updates": whole_cache("vscode-updates", "Library/Caches/com.microsoft.VSCode.ShipIt"),
    "xcode-deriveddata": derived_data,
    "ios-devicesupport": device_support,
    "simulators": simulators,
    "docker": docker,
    "android": android,
    "projects": projects,
    "temp-logs": temp_logs,
    "ollama": ollama,
    "claude-vm": claude_vm,
    "tm-snapshots": tm_snapshots,   # keep last: see the sort in main()
}
LAST = {"tm-snapshots"}             # cleaned after everything else


# ---------------------------------------------------------------- main

def parse_age(text: str) -> float:
    m = re.fullmatch(r"(\d+)\s*d?", text.strip())
    if not m:
        raise argparse.ArgumentTypeError("use a number of days, e.g. 30d")
    return int(m.group(1)) * DAY


def scan_one(name, ctx):
    try:
        return CLEANERS[name](ctx)
    except Exception as e:  # one broken cleaner must not stop the others
        return Plan(name, "safe", note=f"scan failed: {e}")


def print_table(plans, verbose):
    print(f"\n{'Cleaner':<18} {'Risk':<7} {'Size':>8} {'Reclaim':>9}  Note")
    print("-" * 78)
    for p in plans:
        rec = ("≤" if p.approx else "") + human(p.reclaim)
        print(f"{p.name:<18} {p.risk:<7} {human(p.size):>8} {rec:>9}  {p.note}")
        if verbose:
            for path, n in sorted(p.deletes, key=lambda x: -x[1])[:20]:
                print(f"{'':<27}{human(n):>9}  {path}")
            for cmd in p.commands:
                print(f"{'':<38}$ {' '.join(cmd)}")
            if p.review:
                print_review(p)
    print("-" * 78)
    total = sum(p.reclaim for p in plans if p.actionable)
    safe = sum(p.reclaim for p in plans if p.actionable and p.risk == "safe")
    print(f"{'Total':<34} {human(total):>9}  ({human(safe)} safe)")


def print_review(p: Plan):
    print(textwrap.fill(p.review, 78, initial_indent="  Review: ", subsequent_indent="  "))


def ask(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def log(line: str):
    try:
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def clean(plan: Plan, batch: Path | None = None) -> tuple[int, int]:
    """Run a plan. Returns (bytes freed, bytes moved to the hold batch)."""
    freed = held = 0
    for cmd in plan.commands:
        print(f"  $ {' '.join(cmd)}")
        r = run(cmd, timeout=1800)
        if r is None or r.returncode != 0:
            msg = (r.stderr or r.stdout).strip().splitlines()[-1:] if r else ["timed out"]
            print(f"  ! failed: {' '.join(msg)}")
            log(f"{plan.name} FAILED {' '.join(cmd)}")
            return freed, held
        for line in r.stdout.splitlines():
            if "reclaimed" in line.lower():
                print(f"  {line.strip()}")
        log(f"{plan.name} ran {' '.join(cmd)}")
    if plan.commands:
        freed = plan.reclaim
    for path, n in plan.deletes:
        try:
            if batch:
                hold(path, batch, n)
                held += n
                log(f"{plan.name} held {path} ({human(n)}) in {batch}")
            else:
                remove(path)
                freed += n
                log(f"{plan.name} deleted {path} ({human(n)})")
        except OSError as e:
            print(f"  ! {path}: {e}")
    return freed, held


def held_batches() -> list[Path]:
    if not HOLD_ROOT.is_dir():
        return []
    return sorted(d for d in HOLD_ROOT.iterdir() if d.is_dir())


def list_held():
    batches = held_batches()
    if not batches:
        print(f"Nothing is held in {HOLD_ROOT}.")
        return
    total = 0
    example = None
    for b in batches:
        size = du(b)
        total += size
        print(f"\n{b.name}  {human(size)}  ({b})")
        manifest = b / "manifest.tsv"
        rows = []
        if manifest.exists():
            for line in manifest.read_text().splitlines():
                n, _, orig = line.partition("\t")
                rows.append((int(n or 0), orig))
        if rows:
            example = (b / rows[0][1].lstrip("/"), rows[0][1])
        for n, orig in sorted(rows, reverse=True)[:20]:
            print(f"  {human(n):>9}  {orig}")
        if len(rows) > 20:
            print(f"  … and {len(rows) - 20} more (see {manifest})")
    print(f"\nHeld in total: {human(total)}.")
    if example:
        print(f"To put an item back, move it to its original path, e.g.\n"
              f"  mv '{example[0]}' '{example[1]}'")
    print("Run with --purge-held to delete everything held and free the space.")


def purge_held(yes: bool):
    batches = held_batches()
    if not batches:
        print(f"Nothing is held in {HOLD_ROOT}.")
        return
    total = sum(du(b) for b in batches)
    names = ", ".join(b.name for b in batches)
    if not (yes or ask(f"Delete {len(batches)} held batch(es) ({names}), {human(total)}?")):
        print("Nothing was deleted.")
        return
    free_before = shutil.disk_usage(HOME).free
    for b in batches:
        try:
            remove(b)
            log(f"purged held batch {b}")
        except OSError as e:
            print(f"  ! {b}: {e}")
    free_after = shutil.disk_usage(HOME).free
    log(f"purge done: {human(total)}, free {human(free_before)} -> {human(free_after)}")
    print(f"Purged {human(total)}. Free space: {human(free_before)} → {human(free_after)}.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--clean", action="store_true", help="remove after confirmation")
    ap.add_argument("--yes", action="store_true", help="don't ask for safe cleaners")
    ap.add_argument("--only", help="comma-separated cleaners: " + ",".join(CLEANERS))
    ap.add_argument("--older-than", dest="age", type=parse_age, default=30 * DAY,
                    metavar="30d", help="age limit (default 30d)")
    ap.add_argument("-v", "--verbose", action="store_true", help="list what would be removed")
    ap.add_argument("--hold", action="store_true",
                    help="with --clean: move deleted files to ~/.diskclean/hold/<date> instead of "
                         "deleting them (frees no space until --purge-held)")
    ap.add_argument("--held", action="store_true", help="list what is held")
    ap.add_argument("--purge-held", action="store_true",
                    help="delete everything held (asks first unless --yes)")
    ctx = ap.parse_args()

    if ctx.held:
        return list_held()
    if ctx.purge_held:
        return purge_held(ctx.yes)
    if ctx.hold and not ctx.clean:
        ap.error("--hold only applies with --clean")

    names = list(CLEANERS)
    if ctx.only:
        names = [n.strip() for n in ctx.only.split(",")]
        unknown = [n for n in names if n not in CLEANERS]
        if unknown:
            ap.error(f"unknown cleaner(s): {', '.join(unknown)}")

    free_before = shutil.disk_usage(HOME).free
    print(f"Free space: {human(free_before)}. Scanning {len(names)} cleaners…", flush=True)
    with ThreadPoolExecutor(6) as ex:
        plans = [p for p in ex.map(lambda n: scan_one(n, ctx), names) if p]
    plans.sort(key=lambda p: (p.name in LAST, -p.reclaim))
    print_table(plans, ctx.verbose)
    if held_batches():
        print(f"\nHeld from earlier runs: {human(du(HOLD_ROOT))} in {HOLD_ROOT} "
              "(--held to list, --purge-held to delete).")

    if not ctx.clean:
        print("\nNothing was changed. Run with --clean to remove (add -v to list items).")
        return

    print()
    batch = HOLD_ROOT / time.strftime("%Y-%m-%d_%H%M%S") if ctx.hold else None
    if batch:
        print(f"Files will be moved to {batch}, not deleted. Cleaners that run a tool's own "
              "command can't be held.\n")
    estimated = held = 0
    for p in plans:
        if not p.actionable or (p.reclaim == 0 and not p.commands):
            continue
        if p.risk == "review" and p.review and not ctx.verbose:
            print_review(p)
        q = f"Clean {p.name} ({'≤' if p.approx else ''}{human(p.reclaim)}, {p.risk})?"
        if batch and p.commands:
            q = q[:-1] + f"; runs {p.commands[0][0]}, can't be held)?"
        if (ctx.yes and p.risk == "safe") or ask(q):
            print(f"Cleaning {p.name}…", flush=True)
            f, h = clean(p, batch)
            estimated += f
            held += h
        else:
            print(f"Skipped {p.name}")

    free_after = shutil.disk_usage(HOME).free
    log(f"run done: estimated {human(estimated)}, free {human(free_before)} -> {human(free_after)}")
    print(f"\nFreed about {human(estimated)}. Free space: {human(free_before)} → {human(free_after)}.")
    if held:
        log(f"run held {human(held)} in {batch}")
        print(f"Held {human(held)} in {batch}: review it with --held, then free the space "
              "with --purge-held.")
    if estimated and free_after - free_before < estimated / 2:
        print("Free space can lag behind: Time Machine local snapshots keep deleted files until "
              "they expire or are removed (the tm-snapshots cleaner).")


if __name__ == "__main__":
    main()
