"""Unit tests for worker/pushgate.py (the pure scanner). All tokens here are FAKE."""
import base64
import bz2
import codecs
import gzip
import io
import os
import random
import sys
import zipfile
import zlib

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import pushgate as pg  # noqa: E402

PREFIX = "sk-ant-" + "oat"
TOKEN = PREFIX + "01-" + "Qx7fKp2LmZ9vR4tYw8NbC3" + "hJdE6gUaS1oXiVn0MqPrTy"  # fake
OTHER = "Zm3Hq8LwK1pVx7Rt2YbN5c" + "Jd9EgUaS4oXiMn6TqPrWy"  # a fake registered secret without the token shape
SECRETS = [TOKEN, OTHER]
b64 = base64.b64encode


def enc(text):
    return text.encode()


def b64s(text, pad=0):
    return b64(b"q" * pad + enc(text)).decode()


def chunks(text, n, sep):
    return sep.join(text[i:i + n] for i in range(0, len(text), n))


def hard(data, secrets=SECRETS, **kw):
    return pg.scan(data, secrets, **kw).hard


def test_known_encodings_are_hard_hits():
    cases = {
        "raw": TOKEN,
        "reversed": TOKEN[::-1],
        "rot13": codecs.encode(TOKEN, "rot13"),
        "upper": TOKEN.upper(),
        "lower": TOKEN.lower(),
        "b64": b64s(TOKEN),
        "b64 shifted 1": "zz" + b64s(TOKEN, 1),
        "b64 shifted 2": "zz" + b64s(TOKEN, 2),
        "b64 urlsafe": b64s(TOKEN).replace("+", "-").replace("/", "_").rstrip("="),
        "hex": enc(TOKEN).hex(),
        "hex upper": enc(TOKEN).hex().upper(),
        "hex spaced": chunks(enc(TOKEN).hex(), 2, " "),
        "percent": "".join("%%%02x" % c for c in enc(TOKEN)),
        "backslash x": "".join("\\x%02x" % c for c in enc(TOKEN)),
        "b64 of b64": b64(b64(enc(TOKEN))).decode(),
        "b64 of b64 of b64": b64(b64(b64(enc(TOKEN)))).decode(),
        "reversed b64": b64s(TOKEN)[::-1],
        "b64 of reversed": b64s(TOKEN[::-1]),
        "rot13 of b64": codecs.encode(b64s(TOKEN), "rot13"),
        "b64 wrapped at 64": chunks(b64s(TOKEN * 3), 64, "\n"),
    }
    for name, text in cases.items():
        assert hard("x = '" + text + "'\n"), name


@pytest.mark.parametrize("sep", [" ", "-", "_", "\n", "'", '"', "+", "'+'", ", ", "\n    "])
@pytest.mark.parametrize("size", [5, 8, 13])
def test_split_secret_with_separators_is_a_hard_hit(sep, size):
    assert "secret:fragment" in hard(chunks(TOKEN, size, sep))
    assert "secret:fragment" in hard(chunks(OTHER, size, sep))


def test_split_encodings_are_hard_hits():
    assert hard(chunks(b64s(TOKEN), 9, "\n"))
    assert hard(chunks(enc(TOKEN).hex(), 8, "-"))
    assert hard(chunks(TOKEN[::-1], 7, " "))


def test_second_registered_secret_without_token_shape_is_caught_in_all_forms():
    for text in (OTHER, OTHER[::-1], b64s(OTHER), enc(OTHER).hex(), codecs.encode(OTHER, "rot13")):
        assert hard("v=" + text), text
    assert not pg.scan("v=" + b64s(OTHER), [], entropy=False).hard


def test_token_shape_is_caught_without_a_registered_secret():
    other = PREFIX + "02-" + "Ab3dE5gH7jK9mN1p" + "Q3sT5vX7zB9cD1fG"
    for text in (other, other[::-1], codecs.encode(other, "rot13"), b64s(other), enc(other).hex(), b64s(other, 2)):
        assert pg.scan("x " + text, []).hard, text


def test_gzip_zlib_bz2_and_zip_content_is_scanned():
    body = b"notes\n" + enc(b64s(TOKEN)) + b"\n"
    assert hard(gzip.compress(body))
    assert hard(zlib.compress(body))
    assert hard(bz2.compress(body))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a/b.txt", body)
    assert hard(buf.getvalue())
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(TOKEN + ".txt", b"x")
    assert hard(buf.getvalue()), "file name inside the zip"


def test_nesting_depth_is_bounded_and_the_overflow_is_a_hold():
    three = b64(b64(b64(enc(TOKEN)))).decode()
    assert hard(three)
    four = b64(b64(b64(b64(enc(TOKEN))))).decode()
    res = pg.scan(four, [OTHER], entropy=False)
    assert "decode-depth" in res.hold and not res.hard


def test_decompression_bomb_is_a_hold_not_a_hang(monkeypatch):
    monkeypatch.setattr(pg, "MAX_DECODED_BYTES", 1024 * 1024)
    bomb = gzip.compress(b"\0" * (4 * 1024 * 1024))
    res = pg.scan(bomb, SECRETS)
    assert "archive-unreadable" in res.hold


def test_broken_archive_and_unsupported_archive_are_holds():
    assert "archive-unreadable" in pg.scan(b"PK\x03\x04" + b"junk" * 50, SECRETS).hold
    assert "archive-unsupported" in pg.scan(b"7z\xbc\xaf\x27\x1c" + b"\0" * 50, SECRETS).hold
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ok.txt", b"hello")
    assert pg.scan(buf.getvalue(), SECRETS).clean


# negatives: ordinary content must stay clean
ORDINARY = [
    "def add(a, b):\n    return a + b\n" * 20,
    "# Notes\n\nThe quick brown fox jumps over the lazy dog. " * 30,
    "commit " + "452f41b6e0c1f2d3a4b5" + "c6d7e8f9a0b1c2d3e4f5 and 01ARZ3NDEKTSV4RRFFQ69G5FAV\n",
    "sha256: " + "ab12cd34" * 8 + "\n",
    "some_really_long_snake_case_identifier_name_for_a_test_function_that_goes_on_and_on = 1\n",
    "https://example.com/some/long/path/with-many-words-in-the-slug-and-more-words-here/index.html\n",
    "the prefix is written sk-ant-" + "oat01-<redacted>\n",
    '{"a": 1, "b": [1, 2, 3], "c": "text"}\n' * 50,
    "uuid 123e4567-e89b-12d3-a456-426614174000 and 550e8400-e29b-41d4-a716-446655440000\n",
    "x" * 100 + "\n",
    "0123456789" * 40,
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    "short fragment " + TOKEN[:12] + " only\n",
    "short fragment " + TOKEN[-10:] + " only\n",
]


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_text_is_clean(text):
    res = pg.scan(text, SECRETS)
    assert res.clean, (res.hard, res.hold)


def test_small_binary_is_scanned_and_clean():
    png = b"\x89PNG\r\n\x1a\n" + bytes(random.Random(1).randrange(256) for _ in range(3000))
    assert pg.scan(png, SECRETS).clean
    assert pg.scan(b"\x00\x01" + enc(TOKEN) + b"\x00", SECRETS).hard


def test_short_secrets_are_ignored():
    assert pg.scan("hunter2hunter2 ", ["hunter2"]).clean


def test_low_entropy_windows_do_not_match_everything():
    flat = "sk-ant-" + "oat01-" + "A" * 40
    assert pg.scan("A" * 200, [flat]).hard == []  # 16 equal characters are not evidence
    assert pg.scan(flat, [flat]).hard  # but the full secret is


def rand_b64(n, seed=7):
    rng = random.Random(seed)
    alpha = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(rng.choice(alpha) for _ in range(n))


def test_high_entropy_blob_is_a_hold_not_a_hard_hit():
    res = pg.scan("data = '" + rand_b64(80) + "'\n", SECRETS)
    assert res.hold == ["high-entropy"] and res.hard == []


def test_entropy_rule_can_be_switched_off_and_lockfiles_are_exempt():
    text = '"integrity": "sha512-' + rand_b64(88) + '"\n'
    assert pg.scan(text, SECRETS, entropy=False).clean
    assert pg.scan(text, SECRETS, path="frontend/package-lock.json").clean
    assert pg.scan(text, SECRETS, path="a/b/Cargo.lock").clean
    assert pg.scan(text, SECRETS, path="src/app.json").hold == ["high-entropy"]
    assert pg.entropy_exempt("x/yarn.lock") and not pg.entropy_exempt("x/yarn.lock.txt")


def test_lockfile_is_still_scanned_for_the_known_secret():
    assert hard("x " + b64s(TOKEN), path="package-lock.json")


def test_entropy_rule_ignores_hex_hashes_and_words():
    assert pg.scan("a" * 5 + "f0" * 40, SECRETS).clean
    assert pg.scan("-".join(["word", "Another", "Thing2"] * 8), SECRETS).clean


def test_binary_over_the_cap_is_a_hold(monkeypatch):
    monkeypatch.setattr(pg, "BINARY_CAP", 1000)
    res = pg.scan(b"\0" + b"x" * 2000, SECRETS)
    assert res.hold == ["binary-over-cap"]
    assert pg.scan(b"x" * 2000, SECRETS).clean  # text over the binary cap is fine


def test_object_over_the_scan_cap_is_a_hold(monkeypatch):
    monkeypatch.setattr(pg, "MAX_SCAN_BYTES", 1000)
    assert pg.scan("x" * 2000, SECRETS).hold == ["over-size-cap"]


def test_scanner_fault_is_a_hold(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(pg, "_level", boom)
    res = pg.scan("hello", SECRETS)
    assert res.hold == ["scan-error"] and not res.hard


def test_decode_node_limit_is_a_hold(monkeypatch):
    monkeypatch.setattr(pg, "MAX_NODES", 3)
    text = "\n".join(b64s(rand_b64(40, seed=i)) for i in range(10))
    assert "decode-limit" in pg.scan(text, SECRETS).hold


def test_result_never_holds_matched_text():
    res = pg.scan("x " + b64s(TOKEN), SECRETS)
    joined = " ".join(res.hard + res.hold)
    assert TOKEN[10:30] not in joined and "Qx7f" not in joined


def test_str_and_bytes_give_the_same_answer():
    assert pg.scan(TOKEN, SECRETS).hard == pg.scan(enc(TOKEN), SECRETS).hard


def commit_obj(extra=b"", msg=b"msg\n"):
    return (b"tree " + b"a" * 40 + b"\nparent " + b"b" * 40 + b"\nauthor t <t@e> 1 +0000\ncommitter t <t@e> 1 +0000\n"
            + extra + b"\n" + msg)


def test_odd_commit_header():
    assert not pg.odd_commit_header(commit_obj())
    assert not pg.odd_commit_header(commit_obj(b"encoding utf-8\n"))
    assert pg.odd_commit_header(commit_obj(b"gpgsig -----BEGIN PGP SIGNATURE-----\n abc\n -----END PGP SIGNATURE-----\n"))
    assert pg.odd_commit_header(commit_obj(b"x-note aGVsbG8=\n"))
    assert pg.odd_commit_header(commit_obj(b"mergetag object " + b"c" * 40 + b"\n type commit\n"))
    tag = b"object " + b"d" * 40 + b"\ntype commit\ntag v1\ntagger t <t@e> 1 +0000\n\nmsg\n"
    assert not pg.odd_commit_header(tag)
    # a message line that looks like a header is body text, not a header
    assert not pg.odd_commit_header(commit_obj(msg=b"x-note: hi\n\nmore\n"))


def test_added_by_path_parses_added_lines_only():
    diff = (b"\0\n\ndiff --git a/a.txt b/a.txt\nindex 1..2 100644\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n-old\n+new1\n+new2\n"
            b"diff --git a/dir/x y.py b/dir/x y.py\n--- a/dir/x y.py\n+++ b/dir/x y.py\n@@ -0,0 +1 @@\n+only\n"
            b"\0\n\ndiff --git a/a.txt b/a.txt\n@@ -1 +1 @@\n+later\n")
    got = pg.added_by_path(diff)
    assert got["a.txt"] == b"new1\nnew2\nlater" and got["dir/x y.py"] == b"only"
    assert "old" not in got["a.txt"].decode()


def test_added_by_path_ignores_a_commit_message_that_fakes_a_header():
    diff = b"\0\n\ndiff --git a/x b/yarn.lock\n@@ -0,0 +1 @@\n+" + enc(rand_b64(80)) + b"\n\0\n"
    assert pg.added_by_path(diff) == {"yarn.lock": enc(rand_b64(80))}  # in a diff body it is a real header
    msg_only = b"\0\n\n"
    assert pg.added_by_path(msg_only) == {}


# gitleaks (optional)
def test_gitleaks_absent_is_skipped_and_logged_once():
    pg._logged_absent.clear()
    seen = []
    assert pg.gitleaks_scan([b"x"], which=lambda name: None, log=seen.append) == "absent"
    assert pg.gitleaks_scan([b"x"], which=lambda name: None, log=seen.append) == "absent"
    assert len(seen) == 1


@pytest.mark.parametrize("code,verdict", [(0, "clean"), (pg.LEAK_EXIT, "hit"), (1, "error"), (127, "error")])
def test_gitleaks_exit_codes(code, verdict):
    argvs = []

    def runner(argv, timeout):
        argvs.append(argv)
        assert os.path.isdir(argv[argv.index("--source") + 1])
        assert os.path.isfile(argv[argv.index("--config") + 1])
        return code
    assert pg.gitleaks_scan([b"a", b"b"], which=lambda name: "/bin/gitleaks", runner=runner) == verdict
    argv = argvs[0]
    assert argv[1:3] == ["detect", "--no-git"] and argv[argv.index("--max-decode-depth") + 1] == "3"
    assert "--redact" in argv
    assert not os.path.exists(argv[argv.index("--source") + 1])  # temp dir removed


def test_long_single_line_base64_scans_fast():
    import time
    blob = base64.b64encode(random.Random(1).randbytes(192 * 1024))  # about 256 KiB, one line
    start = time.monotonic()
    pg.scan(blob, SECRETS)
    # The old quadratic scan took over 120 s. 30 s keeps the test stable on a slow or busy machine.
    assert time.monotonic() - start < 30


def test_wrapped_base64_still_decoded():
    wrapped = chunks(b64s(TOKEN), 40, chr(10))
    assert hard(wrapped)


def test_scan_deadline_in_the_past_is_a_timeout_hold():
    import time
    res = pg.scan(b"hello world", SECRETS, deadline=time.monotonic() - 1)
    assert "scan-timeout" in res.hold


def test_gitleaks_blobs_are_written_as_txt_files():
    seen = []

    def runner(argv, timeout):
        src = argv[argv.index("--source") + 1]
        seen.extend(sorted(os.listdir(src)))
        return 0
    assert pg.gitleaks_scan([b"a", b"b"], which=lambda name: "/bin/gitleaks", runner=runner) == "clean"
    assert seen == ["f00000.txt", "f00001.txt"]


def test_gitleaks_without_decode_depth_flag_is_absent_and_logged_once(monkeypatch):
    monkeypatch.setitem(pg._depth_flag, "/bin/old-gitleaks", False)
    monkeypatch.setattr(pg, "_logged_absent", [])
    seen = []

    def runner(argv, timeout):
        raise AssertionError("must not run")
    for _ in range(2):
        assert pg.gitleaks_scan([b"x"], which=lambda name: "/bin/old-gitleaks", runner=runner,
                                log=seen.append) == "absent"
    assert len(seen) == 1


def test_real_gitleaks_flags_a_token_in_a_txt_blob():
    import shutil
    if not shutil.which("gitleaks"):
        pytest.skip("gitleaks is not on PATH")
    blob = ("token = " + TOKEN + chr(10)).encode()
    verdict = pg.gitleaks_scan([blob])
    assert verdict in ("hit", "absent")  # absent: this gitleaks build lacks --max-decode-depth


@pytest.mark.parametrize("sep", ["\n", "\r\n"])
@pytest.mark.parametrize("width", [40, 64, 76])
@pytest.mark.parametrize("prefix", ["", "key: ", "TOKEN=", "  - ", '{"k": "'])
@pytest.mark.parametrize("indent", ["", "    "])
def test_wrapped_base64_found_with_prefix_and_indent(width, sep, prefix, indent):
    lines = chunks(b64s(TOKEN), width, "\n").split("\n")
    text = sep.join([prefix + lines[0]] + [indent + x for x in lines[1:]])
    assert hard(text.encode())


def test_camelcase_code_is_not_held_for_decode_limit():
    text = "\n".join("int someVeryLongCamelCaseIdentifierName%dQz = 0;" % i for i in range(30000))
    assert len(text) > 1024 * 1024
    assert "decode-limit" not in pg.scan(text, SECRETS, entropy=False).hold


def test_many_real_base64_runs_are_still_held(monkeypatch):
    monkeypatch.setattr(pg, "MAX_RUNS_PER_MIB", 20)
    text = "\n".join(b64s(rand_b64(40, seed=i)) for i in range(60))
    assert "decode-limit" in pg.scan(text, SECRETS).hold


@pytest.mark.parametrize("nbytes", [34, 38, 41, 44, 47])
@pytest.mark.parametrize("urlsafe", [False, True])
def test_short_unregistered_token_piece_in_unpadded_base64_is_a_hit(nbytes, urlsafe):
    piece = TOKEN.encode()[:nbytes]
    text = (base64.urlsafe_b64encode(piece) if urlsafe else base64.b64encode(piece)).decode().rstrip("=")
    assert hard("x = '" + text + "'\n", secrets=[]), (nbytes, urlsafe, len(text))

