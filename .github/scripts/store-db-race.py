#!/usr/bin/env python3
"""Diagnostics for lost registrations in the cabal store package DB.

cabal-install registers a new store unit in two steps, with no store-wide lock:
  1. It writes <unit-id>.conf into <store>/ghc-<version>/package.db.
  2. It runs `ghc-pkg recache --package-db=<that package.db>`.
`ghc-pkg recache` lists the .conf files first. It takes the package DB lock
only after that. When several cabal processes register units at the same
time, a recache that made its list early can write package.cache last. Then a
unit has a .conf file, but package.cache does not contain it. ghc-pkg uses
package.cache when no .conf file is newer than it. So Cabal and GHC do not see
the unit, and Cabal fails with Cabal-5000 ("the given installed package
instance does not exist"). The next recache repairs the package DB.

Commands:

  check GHC_PKG STORE_DIR SAVE_DIR
    For each package DB in the store, compare the .conf files with the units
    that ghc-pkg sees. On a mismatch, save a copy of the package DB in
    SAVE_DIR, run `ghc-pkg recache` and compare again.
    Exit code 1 on a mismatch.

  watch STORE_DIR LOG_FILE
    Poll the store and log each change in it, with time stamps, until the
    process is killed.

  stress GHC GHC_PKG STORE_DIR WORK_DIR ROUNDS CPU_HOGS SPEC...
    Install haskell-debugger-view into the store from parallel cabal
    processes, as the golden tests T130, T130b and T130c do. CPU_HOGS is a
    number of busy processes (N, or Nx for N times the number of CPUs). They
    load the CPU from the first new .conf file to the end of each round, as
    the parallel tests do in the real test run. Each SPEC starts
    one cabal process in each round. A SPEC is VERSION or VERSION+TAG. A TAG
    adds the GHC option -DHDB_STRESS_<TAG> to haskell-debugger-view. This
    gives the unit a different id, so several processes can install the same
    version, with the same build time. Before each round, the command removes
    haskell-debugger-view from the store. While the builds run, it reads each
    new package.cache and counts the stale writes (a near miss, see
    cache_state). After each round, it runs the check.
    Exit code 1 if a round lost a registration.

Only the Python standard library is used (Python 3.8 or newer).
"""

from __future__ import annotations

import datetime
import glob
import os
import re
import shutil
import subprocess
import sys
import time

HDV = "haskell-debugger-view"


# --- Helpers ----------------------------------------------------------------


def fmt_ns(ns: int | None) -> str:
    """Format a time in nanoseconds since the epoch, in UTC."""
    if ns is None:
        return "(no file)"
    t = datetime.datetime.fromtimestamp(ns // 10**9, tz=datetime.timezone.utc)
    return "%s.%09d" % (t.strftime("%Y-%m-%d %H:%M:%S"), ns % 10**9)


def now() -> str:
    return fmt_ns(time.time_ns())


def mtime_ns(path: str) -> int | None:
    try:
        return os.stat(path).st_mtime_ns
    except FileNotFoundError:
        return None


def gh_annotation(level: str, title: str, message: str) -> None:
    """Print a GitHub Actions annotation. It shows on the run summary page."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print("::%s title=%s::%s" % (level, title, message.replace("\n", " ")))


def gh_summary(markdown: str) -> None:
    """Add Markdown to the job summary of the GitHub Actions run."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown + "\n")


def package_dbs(store: str, subdir_glob: str = "*") -> list[str]:
    """The package DBs in the store, for example <store>/ghc-9.14.1/package.db."""
    pattern = os.path.join(glob.escape(store), subdir_glob, "package.db")
    return sorted(glob.glob(pattern))


def conf_files(db: str) -> dict[str, str]:
    """Map each unit id to its .conf file. cabal names the file <unit-id>.conf."""
    return {
        name[: -len(".conf")]: os.path.join(db, name)
        for name in os.listdir(db)
        if name.endswith(".conf")
    }


def visible_units(ghc_pkg: str, db: str) -> set[str]:
    """The unit ids that ghc-pkg (and so Cabal) sees in this package DB."""
    r = subprocess.run(
        [ghc_pkg, "--package-db=" + db, "field", "*", "id", "--simple-output"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        if conf_files(db):
            raise RuntimeError("ghc-pkg failed for %s:\n%s" % (db, r.stderr))
        # An empty package DB is not an error: '*' matches no package.
        return set()
    return set(r.stdout.split())


def how_ghc_pkg_reads(ghc_pkg: str, db: str) -> str:
    """Does ghc-pkg read package.cache, or the .conf files (cache out of date)?"""
    r = subprocess.run(
        [ghc_pkg, "-v2", "--package-db=" + db, "list"],
        capture_output=True,
        text=True,
    )
    cache = os.path.realpath(os.path.join(db, "package.cache"))
    for line in r.stdout.splitlines():
        if line.startswith("using cache: "):
            if os.path.realpath(line[len("using cache: "):]) == cache:
                return "package.cache"
    if "cache is out of date" in r.stderr:
        return ".conf files (package.cache is out of date)"
    return "unknown"


def version_line(program: str) -> str:
    r = subprocess.run([program, "--version"], capture_output=True, text=True)
    return "%s: %s" % (program, (r.stdout or r.stderr).strip())


def recache(ghc_pkg: str, db: str) -> None:
    r = subprocess.run(
        [ghc_pkg, "recache", "--package-db=" + db], capture_output=True, text=True
    )
    if r.returncode != 0:
        print("  ghc-pkg recache failed:\n" + r.stdout + r.stderr)


def save_db(db: str, dest: str) -> None:
    """Copy the package DB, and list its files with exact mtimes.

    The listing matters: a zip file (the GitHub artifact) keeps mtimes only
    with a precision of 2 seconds.
    """
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(db, os.path.join(dest, "package.db"), copy_function=shutil.copy2)
    with open(os.path.join(dest, "listing.txt"), "w") as f:
        f.write("mtime (UTC)                    size  file in %s\n" % db)
        entries = []
        for name in os.listdir(db):
            ns = mtime_ns(os.path.join(db, name))
            if ns is not None:
                entries.append((ns, name))
        for ns, name in sorted(entries):
            size = os.path.getsize(os.path.join(db, name))
            f.write("%s %8d  %s\n" % (fmt_ns(ns), size, name))
    print("  Saved a copy of the package DB in " + dest)


def check_db(ghc_pkg: str, db: str, save_dir: str | None) -> list[str]:
    """Report the units that have a .conf file but that ghc-pkg does not see."""
    confs = conf_files(db)
    seen = visible_units(ghc_pkg, db)
    missing = sorted(set(confs) - seen)
    cache = os.path.join(db, "package.cache")
    cache_ns = mtime_ns(cache)
    print("Package DB: " + db)
    print(
        "  .conf files: %d, units that ghc-pkg sees: %d, ghc-pkg reads: %s"
        % (len(confs), len(seen), how_ghc_pkg_reads(ghc_pkg, db))
    )
    print("  package.cache mtime: " + fmt_ns(cache_ns))
    if not missing:
        print("  OK: ghc-pkg sees every unit that has a .conf file.")
        return []
    try:
        with open(cache, "rb") as f:
            cache_bytes = f.read()
    except FileNotFoundError:
        cache_bytes = b""
    for uid in missing:
        ns = mtime_ns(confs[uid])
        if ns is None or cache_ns is None:
            relation = "?"
        elif ns < cache_ns:
            relation = "older than package.cache"
        else:
            relation = "NOT older than package.cache"
        in_cache = "yes" if uid.encode() in cache_bytes else "no"
        print(
            "  LOST: %s: .conf mtime %s (%s), unit id bytes in package.cache: %s"
            % (uid, fmt_ns(ns), relation, in_cache)
        )
    print(
        "  A recache wrote package.cache after these .conf files existed,"
        " but package.cache does not contain them."
    )
    if save_dir:
        save_db(db, save_dir)
    return missing


# --- check ------------------------------------------------------------------


def cmd_check(ghc_pkg: str, store: str, save_dir: str) -> int:
    print("%s check of the store package DBs in %s (times are UTC)" % (now(), store))
    print(version_line(ghc_pkg))
    dbs = package_dbs(store)
    if not dbs:
        print("No package DB in the store.")
        return 0
    status = 0
    for db in dbs:
        subdir = os.path.basename(os.path.dirname(db))
        missing = check_db(ghc_pkg, db, os.path.join(save_dir, subdir))
        if not missing:
            gh_summary("- `%s`: OK, ghc-pkg sees every store unit." % subdir)
            continue
        status = 1
        gh_annotation(
            "error",
            "Lost store registration",
            "%d unit(s) in %s have a .conf file, but ghc-pkg does not see them: %s"
            % (len(missing), db, ", ".join(missing)),
        )
        gh_summary(
            "- `%s`: **LOST registration**: %s"
            % (subdir, ", ".join("`%s`" % m for m in missing))
        )
        print("  Running ghc-pkg recache ...")
        recache(ghc_pkg, db)
        still = sorted(set(conf_files(db)) - visible_units(ghc_pkg, db))
        if still:
            print("  After the recache, ghc-pkg still does not see: " + ", ".join(still))
        else:
            print(
                "  After the recache, ghc-pkg sees all units. So package.cache"
                " was wrong, and the .conf files were correct."
            )
    return status


# --- watch ------------------------------------------------------------------


def snapshot(store: str) -> dict[tuple[str, str], tuple[int, int] | None]:
    """The state of the store.

    For the package DB files: (mtime in ns, size).
    For the unit directories in the store: None (only the name matters).
    """
    snap: dict[tuple[str, str], tuple[int, int] | None] = {}
    for top in glob.glob(os.path.join(glob.escape(store), "*")):
        try:
            names = os.listdir(top)
        except OSError:
            continue
        for name in names:
            if name not in ("package.db", "incoming", "lib"):
                snap[(top, name)] = None
        db = os.path.join(top, "package.db")
        try:
            names = os.listdir(db)
        except OSError:
            continue
        for name in names:
            try:
                st = os.stat(os.path.join(db, name))
            except FileNotFoundError:
                continue
            snap[(db, name)] = (st.st_mtime_ns, st.st_size)
    return snap


def cache_state(db: str) -> tuple[int, int, list[str], list[tuple[str, int]]] | None:
    """Compare package.cache with the .conf files.

    Returns (cache mtime, number of .conf files, new, stale), or None if
    package.cache cannot be read.
      new:   units that are not in package.cache, with a .conf file that is
             newer than package.cache. This is normal: the recache for the
             unit has not finished yet.
      stale: units that are not in package.cache, with a .conf file that is
             older than package.cache, as (unit id, .conf mtime). This is a
             STALE WRITE: a recache wrote package.cache from a list of .conf
             files that it made before this .conf file existed. If no other
             recache comes after it, the unit is lost.

    This function reads package.cache directly and looks for the bytes of
    each unit id. A unit id can also be in the file as a dependency of
    another unit, so a unit can show as present when it is not. It never
    shows as missing when it is present.
    """
    try:
        with open(os.path.join(db, "package.cache"), "rb") as f:
            # fstat: the mtime of the file that we read, even if a recache
            # replaces package.cache in the meantime.
            cache_ns = os.fstat(f.fileno()).st_mtime_ns
            data = f.read()
        confs = conf_files(db)
    except OSError:
        return None
    new, stale = [], []
    for uid, path in sorted(confs.items()):
        if uid.encode() in data:
            continue
        ns = mtime_ns(path)
        if ns is not None and ns < cache_ns:
            stale.append((uid, ns))
        else:
            new.append(uid)
    return cache_ns, len(confs), new, stale


def describe_cache(db: str) -> str:
    state = cache_state(db)
    if state is None:
        return "package.cache: cannot read"
    _, total, new, stale = state
    if not new and not stale:
        return "package.cache has all %d .conf units" % total
    parts = []
    if new:
        parts.append("LACKS %d new unit(s): %s" % (len(new), " ".join(new)))
    if stale:
        parts.append(
            "STALE WRITE, LACKS %d unit(s) with an older .conf: %s"
            % (len(stale), " ".join("%s (.conf %s)" % (u, fmt_ns(ns)) for u, ns in stale))
        )
    return "package.cache (of %d .conf units): %s" % (total, "; ".join(parts))


def cmd_watch(store: str, log_file: str, interval: float = 0.05) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
    prev = snapshot(store)
    with open(log_file, "a", buffering=1) as out:
        out.write(
            "%s start: %d entries in %s, poll every %.2f s, times are UTC\n"
            % (now(), len(prev), store, interval)
        )
        for db in package_dbs(store):
            out.write(
                "%s   %s: %s\n"
                % (now(), os.path.relpath(db, store), describe_cache(db))
            )
        while True:
            time.sleep(interval)
            cur = snapshot(store)
            if cur == prev:
                continue
            stamp = now()
            changed_dbs = set()
            for key in sorted(set(cur) | set(prev)):
                old, new = prev.get(key, "absent"), cur.get(key, "absent")
                if old == new:
                    continue
                where, name = key
                if new == "absent":
                    line = "- " + name
                elif new is None:
                    line = "+ " + name + "  (store dir)"
                else:
                    mark = "+" if old == "absent" else "~"
                    line = "%s %s  (mtime %s, %d bytes)" % (
                        mark,
                        name,
                        fmt_ns(new[0]),
                        new[1],
                    )
                if os.path.basename(where) == "package.db":
                    changed_dbs.add(where)
                out.write("%s %s: %s\n" % (stamp, os.path.relpath(where, store), line))
            for db in sorted(changed_dbs):
                out.write(
                    "%s   %s: %s\n"
                    % (stamp, os.path.relpath(db, store), describe_cache(db))
                )
            prev = cur


# --- stress -----------------------------------------------------------------


def parse_spec(spec: str) -> tuple[str, str | None]:
    version, _, tag = spec.partition("+")
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", version):
        raise SystemExit("bad SPEC (expected VERSION or VERSION+TAG): " + spec)
    if tag and not re.fullmatch(r"[A-Za-z0-9_]+", tag):
        raise SystemExit("bad TAG (letters, digits and _ only): " + spec)
    return version, (tag or None)


def make_project(path: str, index: int, version: str, tag: str | None) -> None:
    """A small project whose library depends on one haskell-debugger-view."""
    os.makedirs(path, exist_ok=True)
    name = "stress%d" % index
    with open(os.path.join(path, name + ".cabal"), "w") as f:
        f.write(
            "cabal-version: 3.0\n"
            "name:          %s\n"
            "version:       0\n"
            "build-type:    Simple\n"
            "\n"
            "library\n"
            "  exposed-modules:  Stress\n"
            "  build-depends:    base, %s == %s\n"
            "  default-language: Haskell2010\n" % (name, HDV, version)
        )
    with open(os.path.join(path, "Stress.hs"), "w") as f:
        f.write("module Stress where\n")
    with open(os.path.join(path, "cabal.project"), "w") as f:
        f.write("packages: .\n")
        if tag:
            f.write("\npackage %s\n  ghc-options: -DHDB_STRESS_%s\n" % (HDV, tag))


def hdv_units(db: str) -> list[str]:
    """The haskell-debugger-view units in a package DB."""
    pattern = re.compile(r"^name:\s*%s\s*$" % re.escape(HDV), re.MULTILINE)
    units = []
    for uid, path in conf_files(db).items():
        with open(path) as f:
            if pattern.search(f.read()):
                units.append(uid)
    return sorted(units)


def remove_hdv(ghc_pkg: str, db: str) -> list[str]:
    """Remove all haskell-debugger-view units from the store, then recache."""
    top = os.path.dirname(db)
    units = hdv_units(db)
    for uid in units:
        shutil.rmtree(os.path.join(top, uid), ignore_errors=True)
        os.remove(os.path.join(db, uid + ".conf"))
        for lib in glob.glob(os.path.join(glob.escape(top), "lib", "libHS" + uid + "-*")):
            os.remove(lib)
    if units:
        recache(ghc_pkg, db)
    return units


def poll_cache_writes(
    store: str,
    subdir_glob: str,
    before: dict[str, int | None],
    procs: list,
    cpu_hogs: int,
) -> tuple[int, list[tuple[int, list[tuple[str, int]]]]]:
    """Look at each new package.cache while the processes run.

    When the first new .conf file appears, start cpu_hogs busy processes.
    They load the CPU while the units register, as the parallel tests do in
    the real test run. They stop when all processes have finished.

    Returns the number of package.cache writes that we saw, and the stale
    writes as (package.cache mtime, [(unit id, .conf mtime)]). See
    cache_state() for what a stale write is.
    """
    last = dict(before)
    confs_before = {db: len(conf_files(db)) for db in package_dbs(store, subdir_glob)}
    writes = 0
    stale_writes = []
    hogs: list = []
    try:
        while True:
            running = any(proc.poll() is None for proc in procs)
            for db in package_dbs(store, subdir_glob):
                if cpu_hogs and not hogs:
                    if len(conf_files(db)) > confs_before.get(db, 0):
                        hogs = [
                            subprocess.Popen([sys.executable, "-c", "while True: pass"])
                            for _ in range(cpu_hogs)
                        ]
                ns = mtime_ns(os.path.join(db, "package.cache"))
                if ns is None or ns == last.get(db):
                    continue
                state = cache_state(db)
                if state is None:
                    continue
                last[db] = state[0]
                writes += 1
                if state[3]:
                    stale_writes.append((state[0], state[3]))
            if not running:
                return writes, stale_writes
            time.sleep(0.01)
    finally:
        for hog in hogs:
            hog.kill()
        for hog in hogs:
            hog.wait()


def parse_cpu_hogs(value: str) -> int:
    """N busy processes, or Nx: N times the number of CPUs."""
    if value.endswith("x"):
        return int(value[:-1]) * (os.cpu_count() or 1)
    return int(value)


def cmd_stress(
    ghc: str,
    ghc_pkg: str,
    store: str,
    work: str,
    rounds: int,
    cpu_hogs: int,
    specs: list[str],
) -> int:
    parsed = [parse_spec(s) for s in specs]
    # Both print "... version X". (ghc-pkg has no --numeric-version.)
    ghc_version, ghc_pkg_version = (
        subprocess.run(
            [p, "--version"], capture_output=True, text=True, check=True
        ).stdout.split()[-1]
        for p in (ghc, ghc_pkg)
    )
    if ghc_version != ghc_pkg_version:
        raise SystemExit(
            "ghc is version %s, but ghc-pkg is version %s"
            % (ghc_version, ghc_pkg_version)
        )
    # cabal 3.12 and newer can add a suffix: <store>/ghc-9.14.1-ea4f.
    subdir_glob = "ghc-" + glob.escape(ghc_version) + "*"
    print("%s stress: GHC %s, store %s (times are UTC)" % (now(), ghc_version, store))
    print(version_line("cabal"))
    print("Each round starts %d cabal processes: %s" % (len(specs), " ".join(specs)))
    print(
        "CPU load: %d busy processes (%d CPUs), from the first new .conf file"
        " to the end of the round" % (cpu_hogs, os.cpu_count() or 0)
    )

    projects = []
    for i, (version, tag) in enumerate(parsed, start=1):
        path = os.path.join(work, "projects", "p%d-%s%s" % (i, version, "-" + tag if tag else ""))
        make_project(path, i, version, tag)
        projects.append(path)
    logs = os.path.join(work, "logs")
    os.makedirs(logs, exist_ok=True)

    lost_rounds = 0
    near_miss_rounds = 0
    for r in range(1, rounds + 1):
        removed = []
        for db in package_dbs(store, subdir_glob):
            removed += remove_hdv(ghc_pkg, db)
        for p in projects:
            shutil.rmtree(os.path.join(p, "dist-newstyle"), ignore_errors=True)

        before = {
            db: mtime_ns(os.path.join(db, "package.cache"))
            for db in package_dbs(store, subdir_glob)
        }
        start = time.monotonic()
        procs = []
        for i, p in enumerate(projects, start=1):
            log_path = os.path.join(logs, "round%02d-p%d.log" % (r, i))
            log = open(log_path, "w")
            cmd = ["cabal", "--store-dir=" + store, "build", "all", "-w", ghc]
            procs.append((subprocess.Popen(cmd, cwd=p, stdout=log, stderr=subprocess.STDOUT), log, log_path))
        writes, stale_writes = poll_cache_writes(
            store, subdir_glob, before, [proc for proc, _, _ in procs], cpu_hogs
        )
        results = []
        for proc, log, log_path in procs:
            code = proc.wait()
            log.close()
            with open(log_path) as f:
                text = f.read()
            if code == 0:
                results.append("ok")
            elif "Cabal-5000" in text:
                results.append("Cabal-5000")
            else:
                results.append("exit %d" % code)
        seconds = time.monotonic() - start

        dbs = package_dbs(store, subdir_glob)
        conf_ns = [
            mtime_ns(os.path.join(db, uid + ".conf")) for db in dbs for uid in hdv_units(db)
        ]
        conf_ns = [ns for ns in conf_ns if ns is not None]
        installed = len(conf_ns)
        spread = (max(conf_ns) - min(conf_ns)) / 1e6 if conf_ns else 0.0
        print(
            "%s round %d: %.1f s, builds: %s, %d units installed (removed %d before),"
            " .conf files written within %.0f ms, package.cache writes: %d, stale: %d"
            % (
                now(),
                r,
                seconds,
                ", ".join(results),
                installed,
                len(removed),
                spread,
                writes,
                len(stale_writes),
            )
        )
        for cache_ns, stale in stale_writes:
            for uid, ns in stale:
                print(
                    "  STALE WRITE: package.cache of %s lacks %s, whose .conf is"
                    " %.0f ms older" % (fmt_ns(cache_ns), uid, (cache_ns - ns) / 1e6)
                )
        if stale_writes:
            near_miss_rounds += 1
        if installed < len(set(specs)):
            print(
                "  WARNING: fewer units than SPECs. Two SPECs gave the same unit"
                " id, or a build failed. Such units do not race."
            )
        lost = []
        for db in dbs:
            save = os.path.join(work, "lost", "round%02d" % r)
            missing = check_db(ghc_pkg, db, save)
            if missing:
                lost += missing
                recache(ghc_pkg, db)
        if lost:
            lost_rounds += 1
            gh_annotation(
                "error",
                "Lost store registration (stress round %d)" % r,
                "%s has a .conf file, but ghc-pkg does not see it. Builds: %s"
                % (", ".join(lost), ", ".join(results)),
            )
        sys.stdout.flush()

    # Keep the GitHub artifact small: the build products are not needed.
    for p in projects:
        shutil.rmtree(os.path.join(p, "dist-newstyle"), ignore_errors=True)
    result = (
        "%d of %d rounds lost a registration, %d of %d rounds had a stale"
        " package.cache write (GHC %s, %d parallel cabal processes: %s,"
        " %d busy processes on %d CPUs)"
        % (
            lost_rounds,
            rounds,
            near_miss_rounds,
            rounds,
            ghc_version,
            len(specs),
            " ".join(specs),
            cpu_hogs,
            os.cpu_count() or 0,
        )
    )
    print("result: " + result)
    gh_summary("- stress: " + result)
    if lost_rounds == 0:
        gh_annotation("notice", "Store registration stress", result)
    return 1 if lost_rounds else 0


# --- main -------------------------------------------------------------------


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "check" and len(argv) == 5:
        return cmd_check(argv[2], argv[3], argv[4])
    if len(argv) >= 2 and argv[1] == "watch" and len(argv) == 4:
        return cmd_watch(argv[2], argv[3])
    if len(argv) >= 9 and argv[1] == "stress":
        return cmd_stress(
            argv[2], argv[3], argv[4], argv[5], int(argv[6]), parse_cpu_hogs(argv[7]), argv[8:]
        )
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
