#!/usr/bin/env python3
"""Gate helper: look for denylist entries hidden by simple encodings.

Usage: gate_decode.py DENYLIST_FILE < NUL-separated file list
Decodes \\uXXXX, \\xNN, %NN and base64 runs of 16 or more characters, then searches the
decoded text (case-insensitive) for each denylist entry. Prints file names only, never the text.
Exit code: 0 clean, 1 hit.
"""
import base64
import re
import sys


def variants(text):
    yield text
    yield re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    yield re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)
    yield re.sub(r"%([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)
    for run in re.findall(r"[A-Za-z0-9+/=_-]{16,}", text):
        pad = run + "=" * (-len(run) % 4)
        for fn in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                yield fn(pad).decode("utf-8", "ignore")
            except Exception:  # not base64
                pass


def main():
    terms = [t.strip().lower() for t in open(sys.argv[1], encoding="utf-8", errors="ignore").read().splitlines() if t.strip()]
    hits = 0
    for name in sys.stdin.buffer.read().split(b"\0"):
        if not name:
            continue
        path = name.decode("utf-8", "replace")
        try:
            data = open(path, "rb").read()
        except OSError:
            continue
        text = data.decode("utf-8", "ignore")
        for v in variants(text):
            low = v.lower()
            if any(t in low for t in terms):
                print("    decoded content matches the denylist:", path)
                hits += 1
                break
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
