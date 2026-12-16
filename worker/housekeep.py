"""Host housekeeping for the worker. Stdlib only.

prune_archives: remove run archive folders (`<log_dir>/<run>/e<epoch>/`, ) older than N days.
Only folders that match the archive pattern are touched; nothing else under the log dir.
sweep_leftovers: at worker start, archive the transcripts of leftover run HOMEs, then remove the leftover run
folders (HOME, clone, snapshot, check folder) of runs that are not active.
sweep_bare_locks: at worker start, unlink stale git lock/pid files (`gc.pid`, `*.lock` except `taskhub.lock`) in bare repos.
"""
import logging
import os
import re
import shutil
import time

log = logging.getLogger("taskworker.housekeep")

ARCHIVE_DAYS = 30
RUN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # same as sandbox.RUN_RE: no dot, so `<run>.log` never matches
ARCHIVE_RE = re.compile(r"^e[0-9]{1,12}$")
SWEPT = "e0"  # archive folder of a swept leftover: the epoch is not known; e0 keeps it under the retention rule
KEEP_NAMES = frozenset({"checks"})  # /var/lib/taskrun/checks is the check_root parent (checks.CheckRunner)


def _real_dirs(root, pattern):
    """Names in root that match pattern and are real folders (no symlinks)."""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    out = []
    for name in names:
        path = os.path.join(root, name)
        if pattern.match(name) and not os.path.islink(path) and os.path.isdir(path):
            out.append(name)
    return out


def _newest_mtime(path):
    """Newest mtime of the folder and everything below it (lstat: links are not followed)."""
    newest = os.lstat(path).st_mtime
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
            except OSError:
                pass
    return newest


def prune_archives(log_dir, days=ARCHIVE_DAYS, keep=(), now=None):
    """Remove `<log_dir>/<run>/e<N>/` folders whose newest file is older than `days` days.

    `days` <= 0 keeps every archive. Runs in `keep` are skipped. A `<run>/` folder that this call empties is removed too.
    Return the removed archive paths.
    """
    if not log_dir or days is None or days <= 0:
        return []
    now = time.time() if now is None else now
    limit = days * 86400
    removed = []
    for run in _real_dirs(log_dir, RUN_RE):
        if run in keep:
            continue
        run_dir = os.path.join(log_dir, run)
        before = len(removed)
        for name in _real_dirs(run_dir, ARCHIVE_RE):
            path = os.path.join(run_dir, name)
            try:
                if now - _newest_mtime(path) <= limit:
                    continue
                shutil.rmtree(path)
                removed.append(path)
            except OSError as exc:
                log.warning("archive prune failed for %s: %s", path, type(exc).__name__)
        try:
            if len(removed) > before and not os.listdir(run_dir):
                os.rmdir(run_dir)
        except OSError:
            pass
    if removed:
        log.info("removed %d run archive folders older than %d days", len(removed), days)
    return removed


def sweep_leftovers(sandbox, log_dir, archive, roots=(), check_root=None, active=lambda: None):
    """Remove the run folders that a crash, a kill or a worker restart left behind. Call before the claim loop.

    - `<sandbox.home_root>/<run>`: `archive(run, <log_dir>/<run>/e0)` first (the archive path), then remove.
      An archive error keeps the folder for the next start.
    - `<root>/<run>` for each root in `roots` and in `check_root`: remove.
    Only real folders named like a run id; never `checks`, never the active run. Return the removed paths.
    """
    current = active()
    removed = []

    def remove(path):
        sandbox.remove_tree(path)
        if os.path.lexists(path):
            log.warning("leftover not removed: %s", path)
        else:
            removed.append(path)

    home_root = sandbox.home_root
    for run in _real_dirs(home_root, RUN_RE):
        if run in KEEP_NAMES or run == current:
            continue
        path = os.path.join(home_root, run)
        try:
            _open_for_taskrun(path)
            count = archive(run, os.path.join(log_dir, run, SWEPT)) if log_dir else 0
        except Exception as exc:
            log.warning("leftover %s kept: archive failed: %s", run, type(exc).__name__)
            continue
        if count:
            log.info("leftover %s: archived %d transcripts", run, count)
        remove(path)
    for root in tuple(roots) + ((check_root,) if check_root else ()):
        for run in _real_dirs(root, RUN_RE):
            if run in KEEP_NAMES or run == current:
                continue
            remove(os.path.join(root, run))
    if removed:
        log.info("removed %d leftover run folders", len(removed))
    return removed


def _open_for_taskrun(path):
    """A failed shutil.rmtree leaves a wrapper-owned run folder at 0700; taskrun then cannot enter it to tar or rm."""
    if os.name != "posix":
        return
    st = os.lstat(path)
    if st.st_uid == os.geteuid() and (st.st_mode & 0o777) != 0o755:
        os.chmod(path, 0o755)


_BARE_LOCK_KEEP = frozenset({"taskhub.lock"})
_BARE_LOCK_NAMES = frozenset({"gc.pid"})


def sweep_bare_locks(bare_paths):
    """Unlink stale git lock/pid files (`gc.pid`, `*.lock` except `taskhub.lock`) left in bare repos by a power cut.

    Skips empty, missing, symlink, or non-directory paths; never follows symlinks. Returns the removed file paths.
    """
    removed = []

    def _on_walk_error(exc):
        log.warning("bare lock walk failed for %s: %s", exc.filename, type(exc).__name__)

    for root_path in bare_paths:
        if not root_path or os.path.islink(root_path) or not os.path.isdir(root_path):
            continue
        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False, onerror=_on_walk_error):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                if name in _BARE_LOCK_KEEP or (name not in _BARE_LOCK_NAMES and not name.endswith(".lock")):
                    continue
                path = os.path.join(dirpath, name)
                if os.path.islink(path) or not os.path.isfile(path):
                    continue
                try:
                    os.unlink(path)
                    removed.append(path)
                except OSError as exc:
                    log.warning("bare lock sweep failed for %s: %s", path, type(exc).__name__)
    if removed:
        log.info("removed %d stale bare repo lock files", len(removed))
    return removed
