"""qos_saves: the store keeps sealed saves only, by content address, within bounds."""
import hashlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
import qos_saves as qs  # noqa: E402
import qsave_check  # noqa: E402  (the independent QSAV1 implementation)

KEY = bytes(range(32))


def sealed(text: bytes = b"a saved machine", rng: bytes = b"\x07" * 16) -> bytes:
    return qsave_check.seal(KEY, text, rng)


def test_a_sealed_save_is_stored_under_its_hash_and_read_back(tmp_path):
    blob = sealed()
    sid, new = qs.put(str(tmp_path), "machine.img", blob, 8192, 500)
    assert new and sid == hashlib.sha256(blob).hexdigest()
    assert qs.get(str(tmp_path), sid) == blob
    assert qsave_check.open_blob(qs.get(str(tmp_path), sid), KEY) == b"a saved machine"
    assert qs.listing(str(tmp_path)) == [(sid, len(blob), "machine.img")]
    assert oct(os.stat(tmp_path / (sid + ".qsav")).st_mode & 0o777) == "0o600"


def test_plaintext_and_malformed_blobs_are_refused_and_nothing_is_written(tmp_path):
    good = sealed()
    for bad in (b"this is a plaintext save, long enough to pass the length check " * 2,   # no magic
                good[:40],                                                                  # shorter than a header
                good + b"x",                                                                # trailing byte
                good[:-1],                                                                  # truncated
                good[:4] + b"\x02\x00" + good[6:],                                          # unknown version
                good[:6] + b"\x09\x00" + good[8:]):                                         # unknown suite
        with pytest.raises(qs.Refused):
            qs.put(str(tmp_path), "x", bad, 8192, 500)
    assert not tmp_path.exists() or os.listdir(tmp_path) == []


def test_the_same_blob_twice_is_one_file_and_is_never_overwritten(tmp_path):
    blob = sealed()
    sid, first = qs.put(str(tmp_path), "one", blob, 8192, 500)
    path = tmp_path / (sid + ".qsav")
    before = os.stat(path).st_mtime_ns
    _sid, second = qs.put(str(tmp_path), "two", blob, 8192, 500)
    assert first and not second and os.stat(path).st_mtime_ns == before
    assert qs.listing(str(tmp_path)) == [(sid, len(blob), "one")]


def test_bounds_on_size_and_count(tmp_path):
    with pytest.raises(qs.Refused, match="too large"):
        qs.put(str(tmp_path), "big", sealed(b"x" * 200), 100, 500)
    qs.put(str(tmp_path), "a", sealed(b"a"), 8192, 2)
    qs.put(str(tmp_path), "b", sealed(b"b"), 8192, 2)
    with pytest.raises(qs.Refused, match="full"):
        qs.put(str(tmp_path), "c", sealed(b"c"), 8192, 2)
    assert len(qs.listing(str(tmp_path))) == 2


def test_names_cannot_leave_the_directory(tmp_path):
    for bad in ("../x", "a/b", ".hidden", "", "a b", "x" * 65, "-rf\n"):
        with pytest.raises(qs.Refused):
            qs.put(str(tmp_path), bad, sealed(), 8192, 500)
    for bad in ("../" + "a" * 61, "A" * 64, "a" * 63, "a" * 64 + "/"):
        with pytest.raises(qs.Refused):
            qs.get(str(tmp_path), bad)


def test_a_file_changed_on_disk_is_refused_on_read(tmp_path):
    blob = sealed()
    sid, _ = qs.put(str(tmp_path), "m", blob, 8192, 500)
    path = tmp_path / (sid + ".qsav")
    os.chmod(path, 0o600)
    path.write_bytes(blob[:-1] + bytes([blob[-1] ^ 1]))
    with pytest.raises(qs.Refused, match="no longer match"):
        qs.get(str(tmp_path), sid)


def test_rm_removes_and_a_missing_id_is_refused(tmp_path):
    sid, _ = qs.put(str(tmp_path), "m", sealed(), 8192, 500)
    qs.remove(str(tmp_path), sid)
    assert qs.listing(str(tmp_path)) == []
    for fn in (qs.get, qs.remove):
        with pytest.raises(qs.Refused, match="no save"):
            fn(str(tmp_path), sid)


def test_the_command_line(tmp_path, capsys):
    blob = sealed()
    assert qs.main(["put", "--dir", str(tmp_path), "--name", "m", "--hex", blob.hex()]) == 0
    sid = capsys.readouterr().out.split()[0]
    assert sid == hashlib.sha256(blob).hexdigest()
    assert qs.main(["get", "--dir", str(tmp_path), "--id", sid]) == 0
    assert capsys.readouterr().out.strip() == blob.hex()
    assert qs.main(["put", "--dir", str(tmp_path), "--name", "m", "--hex", "00" * 80]) == 2
    assert "refused" in capsys.readouterr().err
    assert qs.main(["put", "--dir", str(tmp_path), "--name", "m", "--hex", "zz"]) == 2
    capsys.readouterr()
    assert qs.main(["list", "--dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == f"{sid}\t{len(blob)}\tm"
