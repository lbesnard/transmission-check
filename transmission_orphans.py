#!/usr/bin/env python3
"""List files/folders in Transmission's data folders that Transmission doesn't know about.

By default nothing is deleted: orphans are only printed (and, with --rm-list, as an rm
block you can review). With --delete you go through them one by one, then confirm once
before anything is removed.

CONFIG
  Settings come from a TOML file, and any command-line option overrides it.
  Config lookup order (first found wins):
    --config FILE, ./transmission-check.toml, ~/.config/transmission-check/config.toml
  See config.example.toml for every key.

PATH MAPPING (container vs host)
  Transmission reports paths as seen inside its container (/downloads/foo). This script
  runs on the host, where the same folder is e.g. /mnt/torrent/downloads/foo. A mapping
  CONTAINER=HOST tells it how to translate; the mapped host folders are also the roots
  that get scanned. Three ways to provide mappings (highest priority first):
    1. --map /downloads=/mnt/torrent/downloads   (repeatable)
    2. [paths] table in the config file
    3. --docker-container transmission : read the bind mounts from `docker inspect`
       (always correct, nothing to keep in sync with docker-compose)
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

USE_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else str(text)


RED = lambda t: c(t, "1;31")
GREEN = lambda t: c(t, "32")
YELLOW = lambda t: c(t, "33")
BLUE = lambda t: c(t, "1;34")
DIM = lambda t: c(t, "2")
BOLD = lambda t: c(t, "1")


def die(msg):
    sys.exit(RED(f"error: {msg}"))


_last_status = 0.0
_status_shown = False


def status(msg, force=False):
    """Transient one-line progress on stderr (only on a terminal, throttled)."""
    global _last_status, _status_shown
    if not sys.stderr.isatty():
        return
    now = time.monotonic()
    if force or now - _last_status > 0.1:
        _last_status = now
        _status_shown = True
        sys.stderr.write("\r\033[K" + DIM(msg[:120]))
        sys.stderr.flush()


def clear_status():
    global _status_shown
    if _status_shown:
        sys.stderr.write("\r\033[K")
        sys.stderr.flush()
        _status_shown = False


def info(msg):
    clear_status()
    print(DIM(msg), flush=True)


# ---------------------------------------------------------------- config

def load_config(path):
    candidates = [path] if path else [
        "transmission-check.toml",
        os.path.expanduser("~/.config/transmission-check/config.toml"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            if tomllib is None:
                die("reading a config file needs Python >= 3.11 (or pass everything as options)")
            with open(p, "rb") as f:
                print(DIM(f"config: {p}"))
                return tomllib.load(f)
    if path:
        die(f"config file not found: {path}")
    return {}


def docker_mounts(container):
    """Bind mounts of a running container as {container_path: host_path}."""
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{json .Mounts}}", container],
            check=True, capture_output=True, text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        die(f"`docker inspect {container}` failed: {getattr(e, 'stderr', e)}")
    return {m["Destination"]: m["Source"] for m in json.loads(out) if m.get("Type") == "bind"}


# ---------------------------------------------------------------- transmission rpc

def rpc(url, method, arguments, auth):
    session_id = ""
    for _ in range(2):
        req = urllib.request.Request(
            url, data=json.dumps({"method": method, "arguments": arguments}).encode()
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Transmission-Session-Id", session_id)
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            if data.get("result") != "success":
                die(f"RPC error: {data.get('result')}")
            return data["arguments"]
        except urllib.error.HTTPError as e:
            if e.code == 409:  # CSRF handshake: retry with the id Transmission gives us
                session_id = e.headers.get("X-Transmission-Session-Id", "")
                continue
            if e.code == 401:
                die("401 Unauthorized: set user/password (config, options or env)")
            raise
        except urllib.error.URLError as e:
            die(f"cannot reach Transmission at {url}: {e.reason}")
    die("session-id handshake failed")


# ---------------------------------------------------------------- scanning

def to_host(path, mappings):
    """Container path -> host path using the longest matching prefix."""
    for cont, host in sorted(mappings.items(), key=lambda m: -len(m[0])):
        if path == cont or path.startswith(cont.rstrip("/") + "/"):
            return os.path.normpath(host + path[len(cont):])
    return None


def size_of(path):
    if os.path.isfile(path) or os.path.islink(path):
        try:
            return os.lstat(path).st_size
        except OSError:
            return 0
    total = n = 0
    for root, _, files in os.walk(path):
        for f in files:
            n += 1
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
        status(f"  measuring {path}: {n} files, {human(total)} so far")
    return total


def is_empty_tree(path):
    """True if path is a real folder holding nothing but (nested) empty folders."""
    if os.path.islink(path) or not os.path.isdir(path):
        return False

    def fail(e):
        raise e

    try:
        for root, dirs, files in os.walk(path, onerror=fail):
            if files or any(os.path.islink(os.path.join(root, d)) for d in dirs):
                return False
    except OSError:  # unreadable: we can't claim it is empty
        return False
    return True


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def parents(path):
    path = os.path.dirname(path)
    while path != os.path.dirname(path):
        yield path
        path = os.path.dirname(path)


def strip_part(path):
    """Drop the suffix added by transmission's "rename partial files"."""
    return path[:-5] if path.endswith(".part") else path


class TorrentPaths:
    """Where Transmission may keep its data, as host paths.

    known:     every path a torrent's data can live at
    ancestors: folders leading to those, plus Transmission's own configured folders
    unmapped:  container dirs no mapping covers
    missing:   unfinished torrents with data on disk, but not at any path we know of
    """

    def __init__(self, torrents, session, mappings, extra_incomplete=()):
        self.known, self.ancestors, self.unmapped, self.missing = set(), set(), set(), []
        # An unfinished torrent lives in <incomplete-dir>/<name>, while downloadDir already
        # names its final folder. The setting counts even when it is disabled now: torrents
        # added while it was enabled stay there.
        incomplete = []
        for d in [session.get("incomplete-dir"), *extra_incomplete]:
            if d and d not in incomplete:
                incomplete.append(d)

        for d in [session.get("download-dir"), *incomplete]:
            host = to_host(d, mappings) if d else None
            if host:
                self.ancestors.update([host, *parents(host)])
        for d in extra_incomplete:
            if to_host(d, mappings) is None:
                self.unmapped.add(d)
        if session.get("incomplete-dir-enabled") and to_host(session["incomplete-dir"], mappings) is None:
            self.unmapped.add(session["incomplete-dir"])

        for t in torrents:
            candidates = []
            for d in [t["downloadDir"], *incomplete]:
                host = to_host(os.path.join(d, t["name"]), mappings)
                if host:
                    candidates.append(host)
                elif d == t["downloadDir"]:
                    self.unmapped.add(d)
            self.known.update(candidates)
            for host in candidates:
                self.ancestors.update(parents(host))
            has_data = t.get("haveValid", 0) + t.get("haveUnchecked", 0) > 0
            if has_data and t.get("leftUntilDone", 0) > 0 and not any(
                    os.path.lexists(h) or os.path.lexists(h + ".part") for h in candidates):
                self.missing.append(t["name"])

    def uses(self, path):
        """True if path is, contains or is inside a torrent's data."""
        p = strip_part(os.path.normpath(path))
        return p in self.known or p in self.ancestors or any(q in self.known for q in parents(p))


def find_orphans(root, known, ancestors, ignore, counter, skip=()):
    """Yield orphans under root: anything neither a known torrent path nor a parent of one."""
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError as e:
        clear_status()
        print(YELLOW(f"  ! cannot read {root}: {e}"), file=sys.stderr)
        return
    for e in entries:
        counter[0] += 1
        status(f"  scanned {counter[0]} entries... {e.path}")
        if e.name in ignore:
            continue
        p = os.path.normpath(e.path)
        if p in skip:
            continue
        p = strip_part(p)
        if p in known:
            continue
        if p in ancestors:
            if e.is_dir(follow_symlinks=False):  # a symlink leading to torrents is left alone
                yield from find_orphans(e.path, known, ancestors, ignore, counter, skip)
            continue
        yield e.path


# ---------------------------------------------------------------- deleting

def list_contents(path, limit=30):
    if os.path.islink(path):
        print(f"      symlink to {os.readlink(path)}")
        return
    if not os.path.isdir(path):
        print("      (a single file)")
        return
    try:
        names = os.listdir(path)
    except OSError as e:
        print(YELLOW(f"      cannot read: {e}"))
        return
    rows = sorted(((size_of(os.path.join(path, n)), n) for n in names), key=lambda x: (-x[0], x[1]))
    clear_status()
    for sz, n in rows[:limit]:
        print(f"      {human(sz):>10}  {n}" + ("/" if os.path.isdir(os.path.join(path, n)) else ""))
    if len(rows) > limit:
        print(DIM(f"      ... and {len(rows) - limit} more"))
    if not rows:
        print(DIM("      (empty)"))


def ask(prompt, answers):
    """First letter of the reply; Enter means no."""
    while True:
        reply = input(prompt).strip().lower() or "n"
        if reply[0] in answers:
            return reply[0]
        print(DIM(f"      please answer one of: {', '.join(answers)}"))


def choose(orphans):
    """Go through the orphans, biggest first; return the (path, size, empty) picked."""
    items = [(o, sz, is_empty_tree(o)) for o, sz in orphans]
    empty = [i for i in items if i[2]]
    rest = sorted((i for i in items if not i[2]), key=lambda i: -i[1])
    picked = []
    print(BOLD("\nReview") + DIM(" - biggest first; nothing is deleted before the final confirmation"))
    print(DIM("  y = delete, n or Enter = keep, l = list contents, q = stop reviewing"))
    for n, item in enumerate(rest, 1):
        print(f"\n[{n}/{len(rest)}] {item[0]}  {BOLD(human(item[1]))}")
        while (a := ask("  delete? [y/N/l/q] ", "ynlq")) == "l":
            list_contents(item[0])
        if a == "q":
            return picked
        if a == "y":
            picked.append(item)
    if empty:
        print(f"\n{len(empty)} empty folder(s)")
        while (a := ask("  delete them all? [y/N/l/q] ", "ynlq")) == "l":
            for o, _, _ in empty:
                print(f"      {o}")
        if a == "y":
            picked += empty
    return picked


def delete(items, torrents):
    """Delete the picked items, except those that came into use; return (freed bytes, failures)."""
    freed = failures = 0
    for path, sz, empty in items:
        if torrents.uses(path):
            print(YELLOW(f"  - kept, Transmission uses it now: {path}"))
            continue
        if not os.path.lexists(path):
            print(DIM(f"  - already gone: {path}"))
            continue
        if empty and not is_empty_tree(path):
            print(YELLOW(f"  - kept, no longer empty: {path}"))
            continue
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)
        except OSError as e:
            failures += 1
            print(RED(f"  ! could not fully delete {path}: {e}"))
            continue
        freed += sz
        print(f"  {GREEN('✓')} deleted {path}", flush=True)
    return freed, failures


def interactive_delete(orphans, get_torrents):
    try:
        picked = choose(orphans)
        if not picked:
            print("\nNothing selected, nothing deleted.")
            return
        print(BOLD(f"\nSelected {len(picked)} item(s), {human(sum(i[1] for i in picked))}:"))
        for path, sz, _ in picked:
            print(f"  {path}  {DIM('(' + human(sz) + ')')}")
        if input(RED("Permanently delete these? Type 'delete' to confirm: ")).strip().lower() != "delete":
            print("Not confirmed, nothing deleted.")
            return
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled, nothing deleted.")
        return
    # The review can take a while: ask Transmission again before removing anything.
    freed, failures = delete(picked, get_torrents())
    print(BOLD(f"{human(freed)} freed"))
    if failures:
        die(f"{failures} item(s) could not be deleted (files owned by the container's user may need sudo)")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  %(prog)s --docker-container transmission\n"
               "  %(prog)s --url http://brownfunk.lan:9091/transmission/rpc -u me "
               "--map /downloads=/mnt/t/downloads --map /data=/mnt/t/data\n"
               "  %(prog)s --config ~/my.toml --rm-list\n"
               "  %(prog)s --docker-container transmission --delete",
    )
    ap.add_argument("--config", metavar="FILE", help="TOML config file (see config.example.toml)")
    ap.add_argument("--url", help="Transmission RPC URL (default http://localhost:9091/transmission/rpc)")
    ap.add_argument("-u", "--user", help="RPC user (or env TRANSMISSION_USER)")
    ap.add_argument("-p", "--password", help="RPC password (or env TRANSMISSION_PASS; prefer env/config over the command line)")
    ap.add_argument("--map", action="append", metavar="CONTAINER=HOST",
                    help="container->host path mapping, repeatable; replaces the config's [paths]")
    ap.add_argument("--docker-container", metavar="NAME",
                    help="derive mappings from this container's bind mounts via `docker inspect`")
    ap.add_argument("--scan", action="append", metavar="CONTAINER_DIR",
                    help="container dir(s) to scan, repeatable (default: every mapped dir)")
    ap.add_argument("--exclude", action="append", metavar="CONTAINER_DIR",
                    help="container dir(s) never scanned or reported, repeatable: a whole mount (/config) "
                         "or a subfolder (/data/MUSIC_TO_BEET_IMPORT). With --docker-container, "
                         "only mounts that hold downloads are scanned anyway")
    ap.add_argument("--ignore", action="append", metavar="NAME",
                    help="entry NAME to skip at any depth, repeatable (e.g. @eaDir); use --exclude for a specific path")
    ap.add_argument("--rm-list", action="store_true", help="also print an `rm -rf` block (not executed)")
    ap.add_argument("--incomplete-dir", action="append", metavar="CONTAINER_DIR",
                    help="extra folder holding unfinished torrents, repeatable. Transmission's current "
                         "incomplete-dir is always handled; use this for one it was set to earlier")
    ap.add_argument("--delete", action="store_true",
                    help="review the orphans one by one and delete the ones you pick, after a final confirmation")
    args = ap.parse_args()
    if args.delete and not sys.stdin.isatty():
        die("--delete asks questions, so it needs a terminal")

    cfg = load_config(args.config)

    url = args.url or cfg.get("url") or "http://localhost:9091/transmission/rpc"
    user = args.user or os.environ.get("TRANSMISSION_USER") or cfg.get("user")
    password = args.password or os.environ.get("TRANSMISSION_PASS") or cfg.get("password")
    scan = args.scan or cfg.get("scan")
    ignore = set(args.ignore or cfg.get("ignore", [])) | {"lost+found", ".stfolder"}
    extra_incomplete = [d.rstrip("/") for d in (args.incomplete_dir or cfg.get("incomplete_dirs", []))]
    container = args.docker_container or cfg.get("docker_container")

    auto_mappings = False
    if args.map:
        mappings = {}
        for m in args.map:
            cont, sep, host = m.partition("=")
            if not sep or not host:
                die(f"bad --map '{m}', expected CONTAINER=HOST")
            mappings[cont] = host
    elif cfg.get("paths"):
        mappings = dict(cfg["paths"])
    elif container:
        mappings = docker_mounts(container)
        auto_mappings = True
    else:
        die("no path mapping. Give --map, a [paths] table in the config, or --docker-container "
            "(see --help)")
    mappings = {(k.rstrip("/") or "/"): os.path.expanduser(v) for k, v in mappings.items()}

    auth = f"{user}:{password}" if user else None
    info(f"Querying Transmission RPC at {url} ...")
    session = rpc(url, "session-get", {}, auth)
    info(f"  connected (Transmission {session.get('version', '?')}); fetching torrent list ...")
    fields = ["name", "downloadDir", "leftUntilDone", "haveValid", "haveUnchecked"]

    def get_torrents():
        return rpc(url, "torrent-get", {"fields": fields}, auth)["torrents"]

    torrents = get_torrents()
    print(BOLD(f"{len(torrents)} torrents known to Transmission"), flush=True)
    info("Path mapping (container -> host):")
    for cont, host in sorted(mappings.items()):
        info(f"  {cont} -> {host}" + ("  [excluded]" if any(cont == x or cont.startswith(x.rstrip('/') + '/') for x in (args.exclude or cfg.get('exclude', []))) else ""))

    paths = TorrentPaths(torrents, session, mappings, extra_incomplete)
    for d in sorted(paths.unmapped):
        print(YELLOW(f"  ! no mapping covers {d}: its torrents are ignored"))
    if paths.missing:
        print(YELLOW(f"  ! {len(paths.missing)} unfinished torrent(s) have data that is in neither their download "
                     "folder nor the incomplete folder,\n    so it may be listed below as orphaned. If it sits in "
                     "an older incomplete folder, pass --incomplete-dir:"))
        for name in paths.missing[:5]:
            print(YELLOW(f"      {name}"))
        if len(paths.missing) > 5:
            print(YELLOW(f"      ... and {len(paths.missing) - 5} more"))

    exclude = [x.rstrip("/") for x in (args.exclude or cfg.get("exclude", []))]

    def excluded(cont):
        return any(cont == x or cont.startswith(x + "/") for x in exclude)

    if scan:
        roots = sorted({h for h in (to_host(x, mappings) for x in scan) if h and os.path.isdir(h)})
    else:
        candidates = {cont: host for cont, host in mappings.items() if not excluded(cont)}
        if auto_mappings:
            # docker mounts include /config, /watch, ...: only keep mounts that hold downloads
            used = {t["downloadDir"] for t in torrents} | {session.get("download-dir")} | set(extra_incomplete)
            if session.get("incomplete-dir-enabled"):
                used.add(session.get("incomplete-dir"))
            candidates = {cont: host for cont, host in candidates.items()
                          if any(u and (u == cont or u.startswith(cont.rstrip("/") + "/")) for u in used)}
        roots = sorted({h for h in candidates.values() if os.path.isdir(h)})
    if session.get("incomplete-dir-enabled") and not excluded(session["incomplete-dir"].rstrip("/")):
        inc = to_host(session["incomplete-dir"], mappings)
        if inc and os.path.isdir(inc) and not any(inc == r or inc.startswith(r + "/") for r in roots):
            roots.append(inc)
    if not roots:
        die("none of the mapped host folders exist; check your mappings")

    skip = {h for h in (to_host(x, mappings) for x in exclude) if h}  # excluded subfolders
    # walk into folders holding an excluded one, rather than report (and delete) them whole
    ancestors = paths.ancestors.union(*(parents(h) for h in skip))
    all_orphans = []
    for root in roots:
        clear_status()
        print(f"\n{BLUE('Scanning')} {root}", flush=True)
        counter, found = [0], 0
        for o in find_orphans(root, paths.known, ancestors, ignore, counter, skip):
            found += 1
            kind = "dir " if os.path.isdir(o) else "file"
            sz = size_of(o)
            all_orphans.append((o, sz))
            clear_status()
            print(f"  {RED('✗')} {YELLOW(kind)} {o}  {DIM('(' + human(sz) + ')')}", flush=True)
        clear_status()
        print(DIM(f"  {counter[0]} entries checked, {found} orphan(s)") if found else
              GREEN(f"  ✓ nothing orphaned ({counter[0]} entries checked)"), flush=True)

    total = sum(s for _, s in all_orphans)
    print()
    if all_orphans:
        print(RED(BOLD(f"{len(all_orphans)} orphan(s), {human(total)} reclaimable")) + DIM(" — review before deleting"))
        if args.rm_list:
            print(DIM("\n# review, then run:"))
            for o, _ in all_orphans:
                print("rm -rf -- '" + o.replace("'", "'\\''") + "'")
        if args.delete:
            interactive_delete(all_orphans, lambda: TorrentPaths(
                get_torrents(), rpc(url, "session-get", {}, auth), mappings, extra_incomplete))
    else:
        print(GREEN(BOLD("All clean: every file is tracked by Transmission")))


if __name__ == "__main__":
    main()
