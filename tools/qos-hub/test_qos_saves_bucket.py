"""qos_saves_bucket: sealed saves reach an S3-compatible bucket and come back, ciphertext only.

The signer is pinned to the three worked examples in Amazon's Signature Version 4 documentation.
The bucket here is a small server that checks every request's signature from the bytes it
received, with its own code, so a client that signs one thing and sends another is refused.
"""
import hashlib
import hmac
import http.server
import json
import os
import sys
import threading
import urllib.parse
from xml.sax.saxutils import escape

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
import qos_saves as qs  # noqa: E402
import qos_saves_bucket as qb  # noqa: E402
import qsave_check  # noqa: E402

KEY = bytes(range(32))
ACCESS, SECRET, REGION = "test-access-key", "test/secret+key", "us-ashburn-1"
AWS_ACCESS, AWS_SECRET = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
EMPTY = hashlib.sha256(b"").hexdigest()


def sealed(text: bytes) -> bytes:
    return qsave_check.seal(KEY, text, hashlib.sha256(text).digest()[:16])


# ---- the signer, against Amazon's published examples ----------------------------------------

def aws(method, path, query, extra, payload_hash):
    headers = {"host": "examplebucket.s3.amazonaws.com", "x-amz-content-sha256": payload_hash,
               "x-amz-date": "20130524T000000Z", **extra}
    auth = qb.sign(method, path, query, headers, payload_hash, AWS_ACCESS, AWS_SECRET, "us-east-1", "20130524T000000Z")
    return auth.rsplit("Signature=", 1)[1]


def test_the_signer_reproduces_amazons_get_object_example():
    assert aws("GET", "/test.txt", {}, {"range": "bytes=0-9"}, EMPTY) == \
        "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"


def test_the_signer_reproduces_amazons_put_object_example():
    body = hashlib.sha256(b"Welcome to Amazon S3.").hexdigest()
    extra = {"date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"}
    assert aws("PUT", "/test$file.text", {}, extra, body) == \
        "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"


def test_the_signer_reproduces_amazons_list_objects_example():
    assert aws("GET", "/", {"max-keys": "2", "prefix": "J"}, {}, EMPTY) == \
        "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"


# ---- a bucket that checks signatures from the wire ------------------------------------------

def wire_signature_ok(method, raw_target, headers, body) -> bool:
    """Recompute SigV4 from the request as received. Written apart from qb.sign on purpose."""
    auth = headers.get("Authorization", "")
    if not auth.startswith("AWS4-HMAC-SHA256 "):
        return False
    parts = dict(p.strip().split("=", 1) for p in auth[len("AWS4-HMAC-SHA256 "):].split(","))
    access, day, region, service, term = parts["Credential"].split("/")
    if (access, region, service, term) != (ACCESS, REGION, "s3", "aws4_request"):
        return False
    if headers.get("x-amz-content-sha256") != hashlib.sha256(body).hexdigest():
        return False
    names = parts["SignedHeaders"].split(";")
    if not {"host", "x-amz-content-sha256", "x-amz-date"} <= set(names):
        return False
    raw_path, _, raw_query = raw_target.partition("?")
    pairs = sorted(p.split("=", 1) for p in raw_query.split("&")) if raw_query else []
    lines = [method, raw_path, "&".join(f"{k}={v}" for k, v in pairs)]
    lines += [f"{n}:{headers[n].strip()}" for n in names] + ["", ";".join(names), headers["x-amz-content-sha256"]]
    stamp = headers["x-amz-date"]
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, f"{day}/{region}/s3/aws4_request",
                         hashlib.sha256("\n".join(lines).encode()).hexdigest()])
    k = ("AWS4" + SECRET).encode()
    for piece in (day, region, "s3", "aws4_request"):
        k = hmac.new(k, piece.encode(), hashlib.sha256).digest()
    return stamp.startswith(day) and hmac.compare_digest(
        hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest(), parts["Signature"])


class FakeBucket(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, status, body=b"", ctype="application/xml"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        srv = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        srv.seen.append((self.command, self.path))
        if not wire_signature_ok(self.command, self.path, self.headers, body):
            return self._send(403, b"<Error><Code>SignatureDoesNotMatch</Code><Message>secret echo</Message></Error>")
        raw_path, _, raw_query = self.path.partition("?")
        path = urllib.parse.unquote(raw_path)
        query = dict(urllib.parse.parse_qsl(raw_query, keep_blank_values=True))
        if not path.startswith("/" + srv.bucket):
            return self._send(404, b"<Error><Code>NoSuchBucket</Code></Error>")
        key = path[len(srv.bucket) + 2:]
        if self.command == "GET" and not key:
            names = sorted(k for k in srv.objects if k.startswith(query.get("prefix", "")) and k > query.get("marker", ""))
            page, rest = names[:srv.page], names[srv.page:]
            xml = "".join(f"<Contents><Key>{escape(k)}</Key><Size>{len(srv.objects[k])}</Size></Contents>" for k in page)
            return self._send(200, (f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>{srv.bucket}</Name>'
                                    f"<IsTruncated>{'true' if rest else 'false'}</IsTruncated>{xml}</ListBucketResult>").encode())
        if self.command == "GET":
            if key not in srv.objects:
                return self._send(404, b"<Error><Code>NoSuchKey</Code></Error>")
            return self._send(200, srv.serve(key, srv.objects[key]), "application/octet-stream")
        if self.command == "PUT" and key:
            srv.objects[key] = srv.keep(key, body)
            return self._send(200)
        return self._send(405, b"<Error><Code>MethodNotAllowed</Code></Error>")

    do_GET = do_PUT = do_DELETE = do_POST = do_HEAD = _handle


@pytest.fixture
def bucket(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeBucket)
    srv.bucket, srv.objects, srv.seen, srv.page = "qos-saves", {}, [], 2
    srv.keep = lambda key, body: body
    srv.serve = lambda key, body: body
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    secret = tmp_path / "secret"
    secret.write_text(SECRET + "\n")
    os.chmod(secret, 0o600)
    cfg = tmp_path / "bucket.json"
    srv.config = {"endpoint": f"http://127.0.0.1:{srv.server_address[1]}", "region": REGION, "bucket": srv.bucket,
                  "prefix": "desk/", "access_key": ACCESS, "secret_key_file": str(secret)}
    cfg.write_text(json.dumps(srv.config))
    os.chmod(cfg, 0o600)
    srv.cfg_path, srv.secret_path = str(cfg), str(secret)
    yield srv
    srv.shutdown()
    srv.server_close()


def fill(d, n):
    ids = {}
    for i in range(n):
        blob = sealed(b"machine %d" % i)
        ids[qs.put(str(d), f"m{i}.img", blob, 8192, 500)[0]] = blob
    return ids


def run(srv, cmd, d, capsys):
    rc = qb.main([cmd, "--config", srv.cfg_path, "--dir", str(d), "--timeout", "5"])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_push_carries_every_save_then_a_new_machine_pulls_them_back_and_opens_them(bucket, tmp_path, capsys):
    here, there = tmp_path / "here", tmp_path / "new-machine"
    ids = fill(here, 5)                                    # 5 saves, listing pages of 2: the marker is used
    rc, out, _ = run(bucket, "push", here, capsys)
    assert rc == 0 and "push: 5 carried, 0 failed" in out
    assert {k: v for k, v in bucket.objects.items()} == {f"desk/{s}/m{i}.img": b for i, (s, b) in enumerate(ids.items())}
    rc, out, _ = run(bucket, "pull", there, capsys)
    assert rc == 0 and "pull: 5 carried, 0 failed" in out
    for i, (sid, blob) in enumerate(ids.items()):
        assert qs.get(str(there), sid) == blob
        assert qsave_check.open_blob(qs.get(str(there), sid), KEY) == b"machine %d" % i
    assert sorted(n for _s, _z, n in qs.listing(str(there))) == [f"m{i}.img" for i in range(5)]


def test_a_second_push_uploads_nothing_and_nothing_is_ever_deleted(bucket, tmp_path, capsys):
    here = tmp_path / "here"
    fill(here, 3)
    assert run(bucket, "push", here, capsys)[0] == 0
    bucket.seen.clear()
    rc, out, _ = run(bucket, "push", here, capsys)
    assert rc == 0 and "push: 0 carried, 0 failed" in out
    assert {m for m, _p in bucket.seen} == {"GET"}
    for cmd in ("push", "pull", "status"):
        run(bucket, cmd, here, capsys)
    assert not any(m in ("DELETE", "POST") for m, _p in bucket.seen) and len(bucket.objects) == 3


def test_a_wrong_secret_is_refused_and_the_secret_is_never_shown(bucket, tmp_path, capsys):
    here = tmp_path / "here"
    fill(here, 1)
    with open(bucket.secret_path, "w") as f:
        f.write("not-the-secret")
    rc, out, err = run(bucket, "push", here, capsys)
    assert rc == 2 and "SignatureDoesNotMatch" in err and bucket.objects == {}
    assert "not-the-secret" not in out + err and "secret echo" not in out + err


def test_push_does_not_count_a_save_the_bucket_gives_back_changed(bucket, tmp_path, capsys):
    here = tmp_path / "here"
    fill(here, 2)
    bucket.keep = lambda key, body: body[:-1] + bytes([body[-1] ^ 1])      # the store corrupts what it keeps
    rc, out, _ = run(bucket, "push", here, capsys)
    assert rc == 2 and "push: 0 carried, 2 failed" in out and "the bytes differ" in out


def test_pull_keeps_only_sealed_saves_whose_bytes_match_their_name(bucket, tmp_path, capsys):
    good, other = sealed(b"good"), sealed(b"other")
    gid, oid = hashlib.sha256(good).hexdigest(), hashlib.sha256(other).hexdigest()
    plain = b"plaintext that someone left in the bucket, long enough to hold a header........"
    bucket.objects = {
        f"desk/{gid}/good.img": good,
        f"desk/{oid}/swapped.img": good,                                   # right shape, wrong bytes for the id
        f"desk/{hashlib.sha256(plain).hexdigest()}/plain.txt": plain,      # hash matches, not a sealed save
        f"desk/{'a' * 64}/big.img": b"x" * 9000,                           # over the size bound
        "desk/notes.txt": b"not a save",                                   # a stray object
        f"elsewhere/{oid}/other.img": other,                               # outside the prefix
    }
    there = tmp_path / "there"
    rc, out, _ = run(bucket, "pull", there, capsys)
    assert rc == 2 and "pull: 1 carried, 3 failed" in out
    assert [s for s, _z, _n in qs.listing(str(there))] == [gid]
    assert sorted(os.listdir(there)) == sorted([gid + ".qsav", "index.tsv"])
    rc, out, _ = run(bucket, "status", there, capsys)
    assert "here only 0, bucket only 3, both 1, other objects 1" in out


def test_push_refuses_a_local_file_that_no_longer_matches_its_name(bucket, tmp_path, capsys):
    here = tmp_path / "here"
    (sid,) = fill(here, 1)
    with open(here / (sid + ".qsav"), "r+b") as f:
        f.seek(70)
        f.write(b"\xff")
    rc, out, _ = run(bucket, "push", here, capsys)
    assert rc == 2 and "push: 0 carried, 1 failed" in out and bucket.objects == {}


def test_check_lists_the_bucket(bucket, capsys):
    assert qb.main(["check", "--config", bucket.cfg_path]) == 0
    assert "ok: 0 saves in the bucket" in capsys.readouterr().out


def rewrite(srv, **changes):
    cfg = {**srv.config, **changes}
    with open(srv.cfg_path, "w") as f:
        json.dump({k: v for k, v in cfg.items() if v is not None}, f)


@pytest.mark.parametrize("changes,why", [
    ({"endpoint": "http://objectstorage.example.com"}, "must be https"),
    ({"endpoint": "https://objectstorage.example.com/bucket"}, "bare https URL"),
    ({"endpoint": "ftp://127.0.0.1"}, "bare https URL"),
    ({"secret_key": "inline"}, "its own file"),
    ({"prefix": "../up/"}, "prefix"),
    ({"prefix": "no-slash"}, "prefix"),
    ({"bucket": "a/b"}, "bucket"),
    ({"region": "US East"}, "region"),
    ({"access_key": None}, "access_key"),
])
def test_a_config_that_could_leak_or_wander_is_refused(bucket, capsys, changes, why):
    rewrite(bucket, **changes)
    assert qb.main(["check", "--config", bucket.cfg_path]) == 2
    err = capsys.readouterr().err
    assert why in err and SECRET not in err and not bucket.seen


@pytest.mark.skipif(os.name != "posix", reason="mode bits")
@pytest.mark.parametrize("which", ["cfg_path", "secret_path"])
def test_credentials_others_can_read_are_refused(bucket, capsys, which):
    os.chmod(getattr(bucket, which), 0o644)
    assert qb.main(["check", "--config", bucket.cfg_path]) == 2
    assert "readable by others" in capsys.readouterr().err and not bucket.seen


def test_an_unreachable_bucket_is_a_refusal_not_a_traceback(bucket, capsys):
    rewrite(bucket, endpoint="http://127.0.0.1:1")
    assert qb.main(["check", "--config", bucket.cfg_path, "--timeout", "2"]) == 2
    assert "cannot reach the bucket" in capsys.readouterr().err
