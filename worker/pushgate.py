"""Push gate: scan the content of new commits for a smuggled secret before the wrapper pushes (threat T3).

The push path is a leak channel. The wrapper pushes with its own deploy key, outside the egress firewall of `taskrun`.
A prompt-injected agent can write the runner token into a commit in an encoded form. This module is a pure scanner:
stdlib only, no git, no logging of matched content. `push.py` feeds it bytes and acts on the result.

`scan(data, secrets, path)` returns a `Result` with two lists of fixed kind names (never matched content):
- `hard`  an exact hit: a registered secret in any known encoding, or a token shaped string. The caller rejects.
- `hold`  the scanner cannot clear the data: high entropy text, binary over the cap, archive or decode limit,
          scanner error. The caller holds the push for a human. Hold is never a pass.

Known-secret encodings: raw, upper, lower, reversed, rot13, hex (both cases), base64 at the 3 byte alignments (standard
and urlsafe), and any 16 character window of those forms after all non-alphanumeric characters are stripped (finds a
secret split with spaces, dashes, quotes, newlines, `+`). Base64, hex, percent and backslash-x text is decoded and
rescanned to depth 3. The text is also scanned reversed and rot13 (first two levels). gzip, zlib, bz2, xz, zip and tar
files are opened.

It cannot catch: a secret encrypted or XORed with a key the agent picks, steganography, a fragment shorter than the
window, semantic leaks (the agent writes the secret in words), a secret split over many pushes.
"""
import base64
import bz2
import io
import lzma
import math
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
import zlib
from collections import Counter
from functools import lru_cache
from urllib.parse import unquote_to_bytes

MIN_SECRET = 16
WINDOW = 16
MIN_DISTINCT = 6                    # a window with fewer distinct bytes is too generic to mean a leak
MAX_DEPTH = 3
MAX_SCAN_BYTES = 16 * 1024 * 1024   # one object over this is not scanned: hold
BINARY_CAP = 4 * 1024 * 1024        # binary over this: hold
MAX_DECODED_BYTES = 32 * 1024 * 1024
MAX_NODES = 30000
MAX_RUNS_PER_MIB = 5000             # base64-looking runs per MiB of input
TRANSFORM_MAX_BYTES = 4 * 1024 * 1024
SET_LIMIT = 4096                    # up to this many normalized bytes: look up the 16-grams in a set
STRIDE_BIG = 4                      # window stride when the data is over 1 MiB
ENTROPY_MIN_LEN = 64                 # 48 random bytes in base64; shorter runs are ids and slugs
ENTROPY_BITS = 4.5
SEP_SPAN = 16                       # a run with 1 or more separators per 16 characters is text, not random
MIN_CASE_RATIO = 0.12               # random base64 is about 40% upper and 40% lower; identifiers are far from that
MAX_MEMBERS = 5000                  # archive members
HOLD_REASON = "push held for review: the push gate could not clear the new commits; nothing was pushed"
HOLD_NTFY = "push held for review"
LOCK_BUSY_REASON = "push not tried: another push for this repository held the lock too long; nothing was pushed, run again"
LOCK_BUSY_NTFY = "push delayed: repository lock busy"

_PREFIX = "sk-ant-" + "oat"  # split so this file does not hold a full token prefix
TOKEN_SHAPE = re.compile(_PREFIX.encode() + rb"[0-9]{2}-[A-Za-z0-9_-]{20,}")
_NORM = re.compile(rb"[^A-Za-z0-9]+")
_B64_RUN = re.compile(rb"[A-Za-z0-9+/_-]{24,}={0,2}")
_B64_WRAPPED = object()  # marker: wrapped base64 is found line by line in _wrapped_runs
_B64_FULL_LINE = re.compile(rb"[A-Za-z0-9+/]{32,}={0,2}[ \t]*\r?")
_B64_TAIL_LINE = re.compile(rb"[A-Za-z0-9+/]+={0,2}")
_HEX_RUN = re.compile(rb"(?:[0-9A-Fa-f]{2}[ :,.-]?){16,}")
_PCT = re.compile(rb"(?:%[0-9A-Fa-f]{2}){8,}")
_ESC_X = re.compile(rb"(?:\\x[0-9A-Fa-f]{2}){8,}")
_ENT_RUN = re.compile(rb"[A-Za-z0-9+/_=-]{%d,}" % ENTROPY_MIN_LEN)
_UP, _LO, _DG = re.compile(rb"[A-Z]"), re.compile(rb"[a-z]"), re.compile(rb"[0-9]")
_ROT13 = bytes.maketrans(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    b"NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm")
_URLSAFE = bytes.maketrans(b"+/", b"-_")
_STD = bytes.maketrans(b"-_", b"+/")
LOCKFILES = frozenset((
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "deno.lock",
    "cargo.lock", "poetry.lock", "pipfile.lock", "uv.lock", "go.sum", "composer.lock", "gemfile.lock", "flake.lock"))
STD_HEADERS = frozenset((b"tree", b"parent", b"author", b"committer", b"encoding"))
TAG_HEADERS = frozenset((b"object", b"type", b"tag", b"tagger"))
_MAGIC_HOLD = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x28\xb5\x2f\xfd")  # archives this scanner cannot open
NUL = b"\x00"
NL = b"\n"


class Result:
    """Fixed kind names only. Never the matched text."""

    def __init__(self):
        self.hard = []
        self.hold = []

    def add_hard(self, kind):
        if kind not in self.hard:
            self.hard.append(kind)

    def add_hold(self, kind):
        if kind not in self.hold:
            self.hold.append(kind)

    def extend(self, other):
        for kind in other.hard:
            self.add_hard(kind)
        for kind in other.hold:
            self.add_hold(kind)

    @property
    def clean(self):
        return not self.hard and not self.hold


def _to_bytes(data):
    if data is None:
        return b""
    if isinstance(data, str):
        return data.encode("utf-8", "surrogatepass")
    return bytes(data)


def _secret_list(secrets):
    out = []
    for item in secrets or ():
        raw = _to_bytes(item).strip()
        if len(raw) >= MIN_SECRET and raw not in out:
            out.append(raw)
    return tuple(out)


def _b64_forms(raw):
    """The base64 text of `raw` at the 3 byte alignments, cut to the characters the neighbour bytes cannot change."""
    forms = []
    for pad in range(3):
        enc = base64.b64encode(NUL * pad + raw)
        total = pad + len(raw)
        lead = (0, 2, 3)[pad]
        end = total // 3 * 4 + (0, 1, 2)[total % 3]
        piece = enc[lead:end]
        forms.append(piece)
        forms.append(piece.translate(_URLSAFE))
    return forms


class _Patterns:
    def __init__(self, secrets):
        full = {}
        windows = set()
        for sec in secrets:
            forms = {
                "raw": sec, "lower": sec.lower(), "upper": sec.upper(), "reversed": sec[::-1],
                "rot13": sec.translate(_ROT13), "hex": sec.hex().encode(), "hex-upper": sec.hex().upper().encode(),
            }
            for i, piece in enumerate(_b64_forms(sec)):
                forms[f"base64-{i // 2}{'u' if i % 2 else ''}"] = piece
            for kind, form in forms.items():
                if len(form) >= MIN_SECRET:
                    full.setdefault(kind, set()).add(form)
                norm = _NORM.sub(b"", form)
                for i in range(len(norm) - WINDOW + 1):
                    win = norm[i:i + WINDOW]
                    if len(set(win)) >= MIN_DISTINCT:
                        windows.add(win)
        self.full = tuple((kind, form) for kind, forms in full.items() for form in forms)
        self.windows = tuple(sorted(windows))
        self.window_set = frozenset(windows)


@lru_cache(maxsize=8)
def _patterns(secrets):
    return _Patterns(secrets)


class _State:
    def __init__(self, deadline=None):
        self.deadline = deadline
        self.nodes = 0
        self.decoded = 0
        self.seen = set()


def entropy_exempt(path):
    """True for lockfiles: their integrity hashes are high entropy by design. Known-secret scanning still applies."""
    name = (path or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return name in LOCKFILES


def _entropy(raw):
    counts = Counter(raw)
    total = len(raw)
    return -sum(c / total * math.log2(c / total) for c in counts.values())


def _separators(run):
    return sum(run.count(ch) for ch in (b"-", b"_", b"/", b"+", b"="))


def high_entropy(raw):
    """True when a run of 64+ base64 style characters looks random: upper, lower and digits all present,
    entropy >= ENTROPY_BITS, and few separators (fewer than 1 per SEP_SPAN characters), and both cases at MIN_CASE_RATIO or more.

    Kebab-case slugs, file paths, URLs and ID-prefixed names have a separator every few characters: they are text.
    Random base64 has about 1 per 32.
    """
    for m in _ENT_RUN.finditer(raw):
        run = m.group()
        if _separators(run) * SEP_SPAN >= len(run):
            continue
        if min(len(_UP.findall(run)), len(_LO.findall(run))) < MIN_CASE_RATIO * len(run):
            continue
        if _UP.search(run) and _LO.search(run) and _DG.search(run) and _entropy(run) >= ENTROPY_BITS:
            return True
    return False


def _is_binary(raw):
    return NUL in raw[:8192]


def _inflate(dec, data, cap):
    out = dec.decompress(data, cap + 1)
    if len(out) > cap:
        raise OverflowError
    return out


def _decompress(data, res):
    """Yield the inner bytes of a compressed file or archive. Add a hold when it cannot be opened."""
    cap = MAX_DECODED_BYTES
    head = data[:6]
    try:
        if head[:2] == b"\x1f\x8b":
            yield _inflate(zlib.decompressobj(31), data, cap)
        elif len(head) > 1 and head[0] == 0x78 and (head[0] * 256 + head[1]) % 31 == 0:
            try:
                yield _inflate(zlib.decompressobj(), data, cap)
            except zlib.error:
                pass  # text that starts with "x" is not zlib
        elif head[:3] == b"BZh":
            yield _inflate(bz2.BZ2Decompressor(), data, cap)
        elif head[:6] == b"\xfd7zXZ\x00":
            yield _inflate(lzma.LZMADecompressor(), data, cap)
        elif head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                total = 0
                infos = zf.infolist()
                if len(infos) > MAX_MEMBERS:
                    raise OverflowError
                for info in infos:
                    yield info.filename.encode("utf-8", "replace")
                    if info.flag_bits & 1:
                        res.add_hold("archive-encrypted")
                        continue
                    total += info.file_size
                    if total > cap:
                        raise OverflowError
                    yield zf.read(info)
        elif data[257:262] == b"ustar":
            with tarfile.open(fileobj=io.BytesIO(data)) as tf:
                total = 0
                for i, member in enumerate(tf):
                    if i > MAX_MEMBERS:
                        raise OverflowError
                    yield member.name.encode("utf-8", "replace")
                    if member.isfile():
                        total += member.size
                        if total > cap:
                            raise OverflowError
                        fh = tf.extractfile(member)
                        if fh is not None:
                            yield fh.read()
        elif any(data.startswith(m) for m in _MAGIC_HOLD):
            res.add_hold("archive-unsupported")
    except (OverflowError, zlib.error, OSError, EOFError, lzma.LZMAError, zipfile.BadZipFile, tarfile.TarError,
            ValueError, RuntimeError, NotImplementedError):
        res.add_hold("archive-unreadable")


def _b64_decode(run, offset):
    chunk = run[offset:].rstrip(b"=").translate(_STD)
    chunk = chunk[:len(chunk) // 4 * 4]
    if len(chunk) < 16:
        return None
    try:
        return base64.b64decode(chunk, validate=False)
    except ValueError:
        return None


def _hex_decode(run, offset):
    digits = re.sub(rb"[^0-9A-Fa-f]", b"", run)[offset:]
    digits = digits[:len(digits) // 2 * 2]
    if len(digits) < 32:
        return None
    try:
        return bytes.fromhex(digits.decode("ascii"))
    except ValueError:
        return None


_B64_SET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="


def _b64_suffix(line):
    """The base64 text at the END of `line` (after a prefix such as `key: `). Linear: no regex backtracking."""
    line = line.rstrip(b" \t\r")
    return line[len(line.rstrip(_B64_SET)):]


def _looks_b64(run):
    """True when a run looks like base64: length a multiple of 4 (padding removed), or mixed case, digits and one of +/=."""
    if len(run.rstrip(b"=")) % 4 == 0:
        return True
    return bool(_UP.search(run) and _LO.search(run) and _DG.search(run)
                and (b"+" in run or b"/" in run or run.endswith(b"=")))


def _wrapped_runs(data):
    """Yield base64 text wrapped over lines: 1+ full lines (32+ chars) then a last line. Linear time, no backtracking.

    A line may have leading blanks (YAML block, code literal). The first line of a run may have a prefix (`key: `)."""
    group = []
    for line in data.split(b"\n"):
        body = line.lstrip(b" \t")
        if _B64_FULL_LINE.fullmatch(body):
            group.append(body.strip())
            continue
        if group:
            tail = _B64_TAIL_LINE.match(body)
            if tail:
                group.append(tail.group())
            if tail or len(group) > 1:  # the last full line can serve as the closing line
                yield b"".join(group)
            group = []
        tail_run = _b64_suffix(line)
        if len(tail_run) >= 32:  # a prefixed first line starts a new run
            group = [tail_run]
    if len(group) > 1:
        yield b"".join(group)


def _candidates(data, depth, res, deadline=None):
    """Yield children of `data`: decompressed files, decoded blobs, reversed and rot13 text."""
    yield from _decompress(data, res)
    if depth < 2 and len(data) <= TRANSFORM_MAX_BYTES:
        yield data[::-1]
        yield data.translate(_ROT13)
    for regex in (_B64_RUN, _B64_WRAPPED, _HEX_RUN):
        found = _wrapped_runs(data) if regex is _B64_WRAPPED else (m.group() for m in regex.finditer(data))
        counted = 0
        limit = MAX_RUNS_PER_MIB * max(1, -(-len(data) // (1024 * 1024)))
        for run in found:
            if deadline is not None and time.monotonic() > deadline:
                res.add_hold("scan-timeout")
                return
            if regex is _B64_RUN and not _looks_b64(run):
                if len(run) < ENTROPY_MIN_LEN:
                    # A short identifier-like run: not counted and not made a child node, but a decode that holds a
                    # token shape is still a hard hit (an unpadded base64 piece of an unregistered token).
                    for off in range(4):
                        out = _b64_decode(run, off)
                        if out and any(TOKEN_SHAPE.search(v) for v in (out, out[::-1], out.translate(_ROT13))):
                            res.add_hard("token-shape")
                    continue
            else:
                counted += 1
                if counted > limit:
                    res.add_hold("decode-limit")
                    break
            if regex is _HEX_RUN:
                for off in (0, 1):
                    out = _hex_decode(run, off)
                    if out:
                        yield out
                continue
            if regex is not _B64_WRAPPED and not (_UP.search(run) and _LO.search(run)):
                continue  # base64 of text has both cases
            for off in range(4):
                out = _b64_decode(run, off)
                if out:
                    yield out
    if _PCT.search(data):
        yield unquote_to_bytes(data)
    if _ESC_X.search(data):
        yield re.sub(rb"\\x([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), data)


def _match(data, pats, res):
    for kind, form in pats.full:
        if form in data:
            res.add_hard("secret:" + kind)
    for label, view in (("", data), ("-reversed", data[::-1]), ("-rot13", data.translate(_ROT13))):
        if TOKEN_SHAPE.search(view):
            res.add_hard("token-shape" + label)
    if pats.windows:
        norm = _NORM.sub(b"", data)
        if len(norm) <= SET_LIMIT:
            grams = {norm[i:i + WINDOW] for i in range(len(norm) - WINDOW + 1)}
            if not grams.isdisjoint(pats.window_set):
                res.add_hard("secret:fragment")
        else:
            wins = pats.windows
            if len(norm) > (1 << 20):
                wins = tuple(w for i, w in enumerate(wins) if i % STRIDE_BIG == 0)
            if any(win in norm for win in wins):
                res.add_hard("secret:fragment")


def _level(data, pats, res, state, depth, decode):
    if state.deadline is not None and time.monotonic() > state.deadline:
        res.add_hold("scan-timeout")
        return
    state.nodes += 1
    if state.nodes > MAX_NODES:
        res.add_hold("decode-limit")
        return
    _match(data, pats, res)
    if not decode:
        return
    children = []
    for child in _candidates(data, depth, res, state.deadline):
        if not child or child == data:
            continue
        key = hash(child)
        if key in state.seen:
            continue
        state.seen.add(key)
        state.decoded += len(child)
        if state.decoded > MAX_DECODED_BYTES:
            res.add_hold("decode-limit")
            return
        children.append(child)
    if children and depth >= MAX_DEPTH:
        res.add_hold("decode-depth")  # more nested data below the depth limit cannot be cleared
        return
    for child in children:
        _level(child, pats, res, state, depth + 1, decode)


def scan(data, secrets=(), path="", *, entropy=True, decode=True, deadline=None):
    """Scan `data` (bytes or str). Return a Result. Any internal error is a hold (fail closed)."""
    res = Result()
    try:
        raw = _to_bytes(data)
        if len(raw) > MAX_SCAN_BYTES:
            res.add_hold("over-size-cap")
            return res
        binary = _is_binary(raw)
        if binary and len(raw) > BINARY_CAP:
            res.add_hold("binary-over-cap")
        pats = _patterns(_secret_list(secrets))
        _level(raw, pats, res, _State(deadline), 0, decode)
        if entropy and not binary and not entropy_exempt(path) and high_entropy(raw):
            res.add_hold("high-entropy")
    except Exception:  # noqa: BLE001 - the gate must fail closed on any scanner fault
        res.add_hold("scan-error")
    return res


def odd_commit_header(raw):
    """True when a commit or tag object has a header other than the standard ones.

    gpgsig, gpgsig-sha256, mergetag and custom headers are not shown by `git log %B`: a free text channel (T4).
    """
    head = raw.split(NL + NL, 1)[0]
    allowed = STD_HEADERS | TAG_HEADERS if head.startswith(b"object ") else STD_HEADERS
    for line in head.split(NL):
        if line.startswith(b" "):
            continue  # continuation of the header above
        if line.split(b" ", 1)[0] not in allowed:
            return True
    return False


def added_by_path(diff):
    """Parse `git log -m -p --format=%x00 -U0` output. Return {path: added lines joined by newline} (bytes).

    A NUL starts a new commit and resets the state, so a commit message cannot fake a file header. In a hunk every
    line starts with +, - or a space, so a line that starts with `diff --git ` is always a real header.
    """
    out = {}
    path = None
    in_hunk = False
    for line in diff.split(NL):
        if line.startswith(NUL):
            path, in_hunk = None, False
            line = line[1:]
        if line.startswith(b"diff --git "):
            path = line[11:].rsplit(b" b/", 1)[-1].decode("utf-8", "replace").strip('"')
            in_hunk = False
        elif line.startswith(b"@@") and path is not None:
            in_hunk = True
        elif in_hunk and line.startswith(b"+"):
            out.setdefault(path, []).append(line[1:])
    return {p: NL.join(lines) for p, lines in out.items()}


# optional gitleaks second opinion
_LEAKS_CONFIG = (
    'title = "taskhub push gate"\n[extend]\nuseDefault = true\n[[rules]]\nid = "claude-oauth-token"\n'
    'description = "Claude OAuth token"\nregex = \'\'\'' + _PREFIX + "[0-9]{2}-[A-Za-z0-9_-]{20,}'''\n")
_logged_absent = []
_depth_flag = {}  # exe path -> True when `gitleaks detect --help` lists --max-decode-depth
LEAK_EXIT = 77


def _default_runner(argv, timeout):
    keep = ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    try:
        return subprocess.run(argv, env=env, capture_output=True, timeout=timeout).returncode
    except (OSError, subprocess.SubprocessError):
        return 127


def _supports_decode_depth(exe):
    """Probe once per executable. A probe that cannot run counts as supported: the real run then fails as error."""
    if exe not in _depth_flag:
        try:
            done = subprocess.run([exe, "detect", "--help"], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            _depth_flag[exe] = True  # cache: do not wait 30 s again on every push
            return True
        _depth_flag[exe] = b"--max-decode-depth" in done.stdout + done.stderr
    return _depth_flag[exe]


def gitleaks_scan(blobs, *, which=shutil.which, runner=_default_runner, timeout=120, log=None):
    """Run `gitleaks detect --no-git --max-decode-depth 3` over `blobs` (iterable of bytes).

    Return "absent" (not on PATH: skipped, logged once), "clean", "hit" or "error". The caller treats hit as hard
    and error as hold.
    """
    exe = which("gitleaks")
    if not exe:
        if not _logged_absent:
            _logged_absent.append(True)
            if log is not None:
                log("gitleaks is not on PATH: the optional second scan is skipped")
        return "absent"
    if not _supports_decode_depth(exe):
        if exe not in _logged_absent:
            _logged_absent.append(exe)
            if log is not None:
                log("gitleaks does not support --max-decode-depth: the optional second scan is skipped")
        return "absent"
    tmp = tempfile.mkdtemp(prefix="taskhub-gl-")
    try:
        src = os.path.join(tmp, "src")
        os.mkdir(src)
        for i, blob in enumerate(blobs):
            with open(os.path.join(src, f"f{i:05d}.txt"), "wb") as fh:
                fh.write(blob)
        cfg = os.path.join(tmp, "gitleaks.toml")  # outside `src`, so the scan does not read it
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write(_LEAKS_CONFIG)
        argv = [exe, "detect", "--no-git", "--source", src, "--config", cfg, "--max-decode-depth", "3",
                "--no-banner", "--redact", "--exit-code", str(LEAK_EXIT)]
        code = runner(argv, timeout)
        return "clean" if code == 0 else "hit" if code == LEAK_EXIT else "error"
    except OSError:
        return "error"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
