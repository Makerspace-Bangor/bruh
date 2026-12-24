#!/usr/bin/env python3
"""List the tabs open in Firefox, one URL per line.

Needs nothing beyond Python 3.7+. There are two ways to get the tabs:

* The session file Firefox keeps on disk. Works with no setup, but Firefox
  never writes private windows to it.
* The BroTab extension, which can see private windows. Firefox starts this same
  script as the extension's helper (see helper()), and it passes the tab list on
  through a Unix socket. Used whenever the extension is there.
"""
import argparse
import configparser
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config")
FLATPAK = HOME / ".var/app/org.mozilla.firefox"

# Every place a Linux Firefox keeps its profiles.
PROFILE_ROOTS = [
    HOME / ".mozilla/firefox",                      # distro package, tarball
    CONFIG / "mozilla/firefox",                     # same, newer Firefox (XDG)
    HOME / "snap/firefox/common/.mozilla/firefox",  # Snap
    FLATPAK / ".mozilla/firefox",                   # Flatpak
    FLATPAK / "config/mozilla/firefox",             # Flatpak, newer Firefox
]

ADDON_ID = "brotab_mediator@example.org"
ADDON_URL = "https://addons.mozilla.org/en-US/firefox/addon/brotab/"
HELPER_NAME = "brotab_mediator"  # the helper the extension asks Firefox for

BLANK_PAGES = {"about:blank", "about:home", "about:newtab",
               "about:firefoxview", "about:privatebrowsing"}


class Error(Exception):
    """A problem to show the user without a traceback."""


def note(message):
    print("bruh-tabs: " + message, file=sys.stderr)


# --- reading Firefox's session file ----------------------------------------

def lz4_decompress(src, size):
    """Decompress one raw LZ4 block (Python has no LZ4 in its stdlib)."""
    out = bytearray()
    pos = 0

    def extend(length):
        nonlocal pos
        if length == 15:
            while True:
                byte = src[pos]
                pos += 1
                length += byte
                if byte != 255:
                    break
        return length

    while pos < len(src):
        token = src[pos]
        pos += 1
        literals = extend(token >> 4)
        out += src[pos:pos + literals]
        pos += literals
        if pos >= len(src):
            break  # the last sequence has no match part
        offset = src[pos] | src[pos + 1] << 8
        pos += 2
        length = extend(token & 15) + 4
        if not 0 < offset <= len(out):
            raise ValueError("bad LZ4 offset")
        chunk = out[-offset:][:length]
        if offset < length:  # the match overlaps itself: repeat it
            chunk = (chunk * (length // offset + 1))[:length]
        out += chunk
    if len(out) != size:
        raise ValueError("truncated LZ4 data")
    return bytes(out)


def read_session(path):
    """Parse a .jsonlz4 file: 8-byte magic, 4-byte size, one LZ4 block."""
    data = path.read_bytes()
    if data[:8] != b"mozLz40\0":
        raise ValueError("not a Firefox session file")
    size = struct.unpack("<I", data[8:12])[0]
    return json.loads(lz4_decompress(data[12:], size).decode("utf-8"))


def is_running(profile):
    """True if a Firefox holds this profile's lock.

    Asks the kernel about the lock rather than checking a PID, since PIDs in
    the profile are meaningless for sandboxed (Flatpak) Firefoxes.
    """
    layout = "hhqqi0q"  # struct flock
    query = struct.pack(layout, fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
    try:
        with open(str(profile / ".parentlock"), "rb") as lock:
            reply = fcntl.fcntl(lock, fcntl.F_GETLK, query)
    except OSError:
        return False
    return struct.unpack(layout, reply)[0] != fcntl.F_UNLCK


def start_time(profile):
    """When the running Firefox started; older files are a past session's.

    Uses the "lock" symlink because .parentlock's timestamp also changes when
    a second `firefox` is launched on the same profile.
    """
    try:
        return (profile / "lock").lstat().st_mtime
    except OSError:
        return 0


def session_files(profile):
    """This profile's session files as (mtime, path), newest first."""
    found = []
    for name in ("sessionstore.jsonlz4",                      # after quitting
                 "sessionstore-backups/recovery.jsonlz4",     # while running
                 "sessionstore-backups/recovery.baklz4"):
        try:
            found.append(((profile / name).stat().st_mtime, profile / name))
        except OSError:
            pass
    return sorted(found, reverse=True)


def find_profiles():
    profiles = set()
    for root in PROFILE_ROOTS:
        if not root.is_dir():
            continue
        candidates = list(root.iterdir())
        # profiles.ini is only needed for profiles stored somewhere else.
        ini = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            ini.read(str(root / "profiles.ini"), encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            pass
        for section in ini.sections():
            if ini[section].get("Path"):
                candidates.append(root / ini[section]["Path"])
        profiles.update(p.resolve() for p in candidates
                        if session_files(p) or is_running(p))
    return sorted(profiles)


def load_profile(profile, running):
    files = session_files(profile)
    if running:
        started = start_time(profile)
        files = [f for f in files if f[0] >= started]
    problem = None
    for _, path in files:
        try:
            return read_session(path)
        except (OSError, ValueError, IndexError) as error:
            problem = problem or "cannot read {}: {}".format(path, error)
    raise Error(problem or (
        "Firefox has not saved its tabs yet ({}).\n"
        "If it just started, try again in 15 seconds. If you only have private "
        "windows open, those are never saved. To include them: "
        "bruh-tabs --install".format(profile)))


def session_tabs(profile, running):
    """Return [(title, url)] from the session file; no private windows."""
    tabs = []
    for window in load_profile(profile, running).get("windows", []):
        for tab in window.get("tabs", []):
            entries = tab.get("entries")
            if entries:
                # "index" is the 1-based current page in the tab's history.
                current = min(max(tab.get("index", len(entries)), 1), len(entries))
                entry = entries[current - 1]
                tabs.append((entry.get("title") or "", entry.get("url", "")))
    return tabs


# --- asking the BroTab extension, which can see private windows -------------

def socket_folder():
    """Where helpers put their sockets; only this user can get in."""
    base = Path(os.environ.get("XDG_RUNTIME_DIR")
                or "/run/user/{}".format(os.getuid()))
    if base.is_dir():
        folder = base / "bruh-tabs"
    else:
        folder = Path(tempfile.gettempdir()) / "bruh-tabs-{}".format(os.getuid())
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise Error("{} is not private to you; delete it.".format(folder))
    return folder


def read_exact(fd, count):
    data = b""
    while len(data) < count:
        chunk = os.read(fd, count - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


def helper():
    """Run by Firefox, for the BroTab extension, for as long as Firefox runs.

    Firefox's side is stdin/stdout, carrying JSON messages that each start with
    a 4-byte length. Every connection to our socket gets one tab list.
    The extension cannot recover from its helper quitting, so only quit when
    Firefox closes the pipe.
    """
    def read_message():
        return read_exact(0, struct.unpack("@I", read_exact(0, 4))[0])

    request = json.dumps({"name": "list_tabs"}).encode()
    request = struct.pack("@I", len(request)) + request
    path = socket_folder() / "{}-{}.sock".format(os.getppid(), os.getpid())
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(5)
    try:
        while True:
            if 0 in select.select([0, server], [], [])[0]:
                read_message()  # an answer that came too late, or EOF
                continue
            client = server.accept()[0]
            with client:
                client.settimeout(5)
                os.write(1, request)
                if select.select([0], [], [], 5)[0]:
                    answer = read_message()
                    try:
                        client.sendall(answer)
                    except OSError:
                        pass  # whoever asked has gone away
    except (EOFError, BrokenPipeError):
        pass
    finally:
        server.close()
        path.unlink()


def find_helpers(running):
    """Map running profiles to the socket of the helper each one started."""
    by_pid = {}
    for profile in running:
        try:  # "lock" points at "<ip address>:+<pid>"
            pid = os.readlink(str(profile / "lock")).rpartition("+")[2]
        except OSError:
            continue
        by_pid[pid] = profile

    found = {}
    strays = []
    for path in socket_folder().glob("*.sock"):
        parent, _, own = path.stem.partition("-")
        if not Path("/proc", own).exists():
            path.unlink()  # left behind by a helper that was killed
        elif parent in by_pid:
            found[by_pid[parent]] = path
        else:
            strays.append(path)

    # A Snap Firefox starts helpers through the desktop portal, so the parent
    # is not Firefox. Only pair them up when there is no doubt.
    snaps = [p for p in running if p not in found and HOME / "snap" in p.parents]
    if len(snaps) == 1 and len(strays) == 1:
        found[snaps[0]] = strays[0]
    return found


def extension_tabs(path):
    """Return [(title, url)] from the extension, via its helper."""
    data = b""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect(str(path))
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
    tabs = []
    for line in json.loads(data.decode("utf-8")):
        fields = line.split("\t")  # "window.tab", title, url
        tabs.append((" ".join(fields[1:-1]), fields[-1]))
    return tabs


def private_allowed(profile):
    """Has the user let the extension see private windows?"""
    try:
        text = (profile / "extension-preferences.json").read_text("utf-8")
        permissions = json.loads(text)[ADDON_ID]["permissions"]
    except (OSError, ValueError, KeyError):
        return False
    return "internal:privateBrowsingAllowed" in permissions


# --- putting the two together -----------------------------------------------

def open_tabs(profile=None, last=False):
    """Return ([(title, url)], problem) for every running Firefox.

    With last=True and no Firefox running, use the most recent session instead.
    problem is None, or why the list is missing something it should have.
    """
    if profile:
        profiles = [Path(profile).expanduser().resolve()]
        if not session_files(profiles[0]) and not is_running(profiles[0]):
            raise Error("no Firefox session in {}".format(profiles[0]))
    else:
        profiles = find_profiles()
        if not profiles:
            raise Error("no Firefox profile found. Looked in:\n  "
                        + "\n  ".join(map(str, PROFILE_ROOTS))
                        + "\nUse --profile DIR (see about:profiles in Firefox).")

    running = [p for p in profiles if is_running(p)]
    if running:
        chosen = running
        helpers = find_helpers(running)
    elif last:
        chosen = [max(profiles, key=lambda p: session_files(p)[0][0])]
        helpers = {}
    else:
        raise Error("Firefox is not running, so it has no open tabs.\n"
                    "For the tabs it had when it last quit: bruh-tabs --last")

    tabs = []
    problem = None
    for path in chosen:
        found = None
        if path in helpers:
            try:
                found = extension_tabs(helpers[path])
            except (OSError, ValueError):
                pass
        if found is None:
            if running and private_allowed(path):
                problem = ("cannot reach the BroTab extension, so private "
                           "windows are missing.\nRestart Firefox; if that does "
                           "not help, run: bruh-tabs --install")
            found = session_tabs(path, bool(running))
        tabs += [tab for tab in found if tab[1] and tab[1] not in BLANK_PAGES]
    return tabs, problem


# --- commands ---------------------------------------------------------------

def install():
    on_path = os.environ.get("PATH", "").split(os.pathsep)
    choices = [HOME / ".local/bin", HOME / "bin"]
    folder = next((c for c in choices if str(c) in on_path), choices[0])
    target = folder / "bruh-tabs"
    source = Path(__file__).resolve()
    if source != target.resolve():
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(source), str(target))
        target.chmod(0o755)
    print("Installed {}".format(target))

    found = shutil.which("bruh-tabs")
    if not found:
        print("{0} is not in your PATH. Add this to your shell's startup file:\n"
              '  export PATH="{0}:$PATH"'.format(folder))
    elif Path(found).resolve() != target.resolve():
        print("Another copy, {}, comes first in your PATH. Delete it to use "
                  "this one.".format(found))

    install_helper(target)


def install_helper(target):
    """Tell Firefox to run this script when the BroTab extension asks."""
    # Firefox looks here even if its profiles are in ~/.config/mozilla.
    path = HOME / ".mozilla/native-messaging-hosts" / (HELPER_NAME + ".json")
    try:
        current = json.loads(path.read_text("utf-8")).get("path", "")
    except (OSError, ValueError, AttributeError):
        current = ""
    # "bruh-tabs-brotab" is where older versions of this script put BroTab.
    if current and "bruh-tabs" not in current:
        raise Error("BroTab's own helper is already set up in\n  {}\n"
                    "and the extension can only use one. To use this one, "
                    "delete that file\nand run --install again (the bt "
                    "command will then stop working).".format(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "name": HELPER_NAME,
        "description": "Lists open tabs for bruh-tabs",
        "path": str(target),
        "type": "stdio",
        "allowed_extensions": [ADDON_ID],
    }, indent=2) + "\n", "utf-8")
    print("Installed {}".format(path))
    print("\nTo include private windows, do this once in Firefox:\n"
          "  1. Click Add to Firefox on the BroTab page: {}\n"
          '  2. In about:addons, open BroTab and set "Run in Private Windows" '
          "to Allow.\n"
          "If you already had the extension, restart Firefox.".format(ADDON_URL))
    # Only now: the extension looks for its helper once, when it is added.
    if open_in_firefox(ADDON_URL):
        print("\nOpening the BroTab page in Firefox...")
    else:
        print("\nCould not start Firefox; open the BroTab page yourself.")


def open_in_firefox(url):
    """Open a page without waiting for Firefox, which may run for hours."""
    if shutil.which("firefox"):
        command = ["firefox", url]
    elif FLATPAK.is_dir() and shutil.which("flatpak"):
        command = ["flatpak", "run", "org.mozilla.firefox", url]
    else:
        return False
    try:
        subprocess.Popen(command, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)  # outlives this terminal
    except OSError:
        return False
    return True


def save(text):
    folder = HOME / "Tabs"
    folder.mkdir(exist_ok=True)
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    number = 1
    while True:
        suffix = "" if number == 1 else "_{}".format(number)
        path = folder / "{}{}.txt".format(stamp, suffix)
        try:
            # Never overwrite; readable only by you.
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            number += 1
    with open(fd, "w", encoding="utf-8", errors="replace") as out:
        out.write(text)
    return path


def notify(message):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "Firefox tabs", message],
                       stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(
        prog="bruh-tabs", description="List the tabs open in Firefox.")
    parser.add_argument("--urls", action="store_true",
                        help="print one URL per line (the default)")
    parser.add_argument("--titles", action="store_true",
                        help="print title, tab, URL instead")
    parser.add_argument("--save", action="store_true",
                        help="write the list to a dated file in ~/Tabs")
    parser.add_argument("--last", action="store_true",
                        help="if Firefox is closed, list the tabs it had when "
                             "it last quit")
    parser.add_argument("--profile", metavar="DIR",
                        help="read this Firefox profile folder")
    parser.add_argument("--install", action="store_true",
                        help="copy this script into your PATH, set up private "
                             "windows, and open the BroTab extension page")
    args = parser.parse_args()

    try:
        if args.install:
            if os.geteuid() == 0:
                raise Error("run this as your desktop user, without sudo.")
            return install()

        tabs, problem = open_tabs(args.profile, args.last)
        if not tabs:
            raise Error(problem or "no open tabs found. (Private windows need: "
                        "bruh-tabs --install)")
        if args.titles:
            lines = [" ".join(title.split()) + "\t" + url for title, url in tabs]
        else:
            lines = [url for _, url in tabs]
        text = "\n".join(lines) + "\n"

        if args.save:
            path = save(text)
            print(path)
            notify("Saved {} tabs in {}".format(len(tabs), path))
        else:
            sys.stdout.buffer.write(text.encode("utf-8", "replace"))
        if problem:  # like ls: print what we have, but say it failed
            sys.stdout.flush()
            raise Error(problem)
    except (Error, OSError) as error:
        note(str(error))
        if args.save:
            notify("Save failed: {}".format(error))
        return 1


if __name__ == "__main__":
    # Firefox runs helpers as: <script> <path to manifest> <extension id>
    if len(sys.argv) == 3 and sys.argv[2] == ADDON_ID:
        sys.exit(helper())
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # behave in `| head`
    sys.exit(main())
