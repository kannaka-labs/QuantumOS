#!/usr/bin/env python3
"""qos-saves-bucket: carry the sealed saves to a private bucket and back (ADR-0034 slice 3, #281).

`qos_saves.py` keeps sealed QSAV1 blobs in a host directory. This tool is the step after it:
it copies that directory to an object-storage bucket and can bring a bucket back into an empty
directory on a new machine. It speaks the Amazon S3 wire protocol with Signature Version 4,
which is what OCI Object Storage's "Amazon S3 Compatibility API" takes, so the target is an OCI
bucket and a Customer Secret Key; any other S3-compatible store works the same way.

    qos_saves_bucket.py check  --config C            can we list the bucket?
    qos_saves_bucket.py status --config C --dir D    what is here only, there only, in both
    qos_saves_bucket.py push   --config C --dir D    upload what the bucket lacks, read each back
    qos_saves_bucket.py pull   --config C --dir D    download what the directory lacks

There are two ways to reach an OCI bucket, chosen by "api" in the config. The first is the
default. The config is a JSON file only its owner can read:

    {"endpoint":   "https://<namespace>.compat.objectstorage.<region>.oci.customer-oci.com",
     "region":     "us-ashburn-1",
     "bucket":     "qos-saves",
     "prefix":     "desk/",
     "access_key": "<the Customer Secret Key's access key>",
     "secret_key_file": "~/.qos/saves-bucket.secret"}

    {"api":        "oci",
     "oci_config": "/etc/qos-backup/oci.conf",
     "oci_profile": "DEFAULT",
     "namespace":  "<the tenancy's Object Storage namespace>",
     "bucket":     "qos-saves",
     "prefix":     "desk/"}

"api": "oci" uses OCI's own API through the `oci` Python package (pip install oci), signed
with the API key the OCI config file names. It is the same kind of identity
tools/qos-console/backup_saves.py and the provider broker already use, so a host set up for
either needs no second kind of key. With this API an upload carries If-None-Match: *, so the
store itself refuses to replace an object.

What it guarantees:
  * It runs on the host, outside the hub. The bucket credentials are read here and nowhere
    else: not by the guest, not by the hub, not by `qos_saves.py`.
  * Ciphertext only, both ways. `push` re-checks every file (QSAV1 shape, SHA-256 equals its
    name) before it leaves; `pull` does the same to every object before it is kept. A bucket
    object that fails either check is reported and skipped.
  * `push` counts a save as off-site only after reading it back from the bucket and comparing
    the hash.
  * It never deletes and never overwrites, here or there. An id already in the bucket is not
    uploaded again.
  * The secret key is never printed and never placed on a command line. The config and the
    secret file are refused if group or other can read them.
  * https only, except to a loopback address (for a local test server).

An object is named `<prefix><id>/<name>`: the id is the blob's SHA-256, the name the first one
the save was pushed under.

Standard library only. Exit 0 on success; 2 on a refusal or if any save could not be carried.
"""
import argparse
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import stat
import sys
import urllib.parse
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qos_saves  # noqa: E402

Refused = qos_saves.Refused
KEY = re.compile(r"([0-9a-f]{64})/([A-Za-z0-9_][A-Za-z0-9._-]{0,63})")
PREFIX = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*")
BUCKET = re.compile(r"[A-Za-z0-9._-]{1,256}")
REGION = re.compile(r"[a-z0-9-]{1,64}")
PAGE = 1000


def _private(path: str, what: str) -> None:
    """Refuse a credentials file that group or other can read. POSIX only: Windows has no mode bits to trust."""
    if os.name == "posix" and stat.S_IMODE(os.stat(path).st_mode) & 0o077:
        raise Refused(f"{what} is readable by others: chmod 600 {path}")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_config(path: str) -> dict:
    path = os.path.expanduser(path)
    try:
        _private(path, "the config")
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except OSError as e:
        raise Refused(f"cannot read the config: {e.strerror}") from None
    except ValueError:
        raise Refused("the config is not JSON") from None
    if not isinstance(raw, dict):
        raise Refused("the config is not a JSON object")
    api = raw.get("api", "s3")
    if api not in ("s3", "oci"):
        raise Refused("\"api\" is \"s3\" or \"oci\"")
    prefix = raw.get("prefix", "")
    if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
        raise Refused("\"prefix\" is empty or path segments of letters, digits, dot, dash, underscore, each ending in /")
    if api == "oci":
        for field in ("oci_config", "namespace", "bucket"):
            if not isinstance(raw.get(field), str) or not raw[field]:
                raise Refused(f"the config needs a string \"{field}\"")
        if not BUCKET.fullmatch(raw["bucket"]) or not BUCKET.fullmatch(raw["namespace"]):
            raise Refused("\"bucket\" or \"namespace\" holds a character it cannot")
        profile = raw.get("oci_profile", "DEFAULT")
        if not isinstance(profile, str) or not profile:
            raise Refused("\"oci_profile\" is a string")
        oci_config = os.path.expanduser(raw["oci_config"])
        try:
            _private(oci_config, "the OCI config file")
        except OSError:
            raise Refused("cannot read the OCI config file") from None
        return {"api": "oci", "oci_config": oci_config, "oci_profile": profile, "namespace": raw["namespace"],
                "bucket": raw["bucket"], "prefix": prefix}
    for field in ("endpoint", "region", "bucket", "access_key", "secret_key_file"):
        if not isinstance(raw.get(field), str) or not raw[field]:
            raise Refused(f"the config needs a string \"{field}\"")
    if "secret_key" in raw:
        raise Refused("keep the secret in its own file: use \"secret_key_file\", not \"secret_key\"")
    url = urllib.parse.urlsplit(raw["endpoint"])
    if url.scheme not in ("https", "http") or not url.hostname or url.path not in ("", "/") or url.query:
        raise Refused("\"endpoint\" is a bare https URL: scheme, host and optional port")
    if url.scheme == "http" and not _loopback(url.hostname):
        raise Refused("\"endpoint\" must be https (http is taken only for a loopback address)")
    if not BUCKET.fullmatch(raw["bucket"]):
        raise Refused("\"bucket\" holds a character a bucket name cannot")
    if not REGION.fullmatch(raw["region"]):
        raise Refused("\"region\" is a region identifier such as us-ashburn-1")
    secret_path = os.path.expanduser(raw["secret_key_file"])
    try:
        _private(secret_path, "the secret key file")
        with open(secret_path, encoding="ascii") as f:
            secret = f.read().strip()
    except (OSError, ValueError):
        raise Refused("cannot read the secret key file") from None
    if not secret:
        raise Refused("the secret key file is empty")
    return {"api": "s3", "scheme": url.scheme, "host": url.hostname, "port": url.port, "region": raw["region"],
            "bucket": raw["bucket"], "prefix": prefix, "access_key": raw["access_key"], "secret": secret}


# ---- Signature Version 4 ---------------------------------------------------------------------

def _enc(s: str, safe: str = "") -> str:
    return urllib.parse.quote(s, safe="-_.~" + safe)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign(method: str, path: str, query: dict, headers: dict, payload_sha256: str,
         access_key: str, secret: str, region: str, amz_date: str) -> str:
    """The Authorization header for one request. `headers` are the ones to sign, `host` among them."""
    canon_query = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(query.items()))
    low = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    signed = ";".join(sorted(low))
    canon = "\n".join([method, _enc(path, "/"), canon_query,
                       "".join(f"{k}:{low[k]}\n" for k in sorted(low)), signed, payload_sha256])
    scope = f"{amz_date[:8]}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canon.encode("utf-8")).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret).encode("utf-8"), amz_date[:8]), region), "s3"), "aws4_request")
    return (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope},SignedHeaders={signed},"
            f"Signature={hmac.new(key, to_sign.encode('utf-8'), hashlib.sha256).hexdigest()}")


# ---- the bucket ------------------------------------------------------------------------------

class Bucket:
    def __init__(self, cfg: dict, timeout: float = 30.0, clock=None):
        self.cfg = cfg
        self.timeout = timeout
        self.clock = clock or (lambda: datetime.datetime.now(datetime.timezone.utc))

    def _request(self, method: str, key: str, query: dict, body: bytes, limit: int) -> tuple[int, bytes]:
        c = self.cfg
        path = f"/{c['bucket']}" + (f"/{key}" if key else "")
        default = 443 if c["scheme"] == "https" else 80
        host = c["host"] if c["port"] in (None, default) else f"{c['host']}:{c['port']}"
        digest = hashlib.sha256(body).hexdigest()
        amz_date = self.clock().strftime("%Y%m%dT%H%M%SZ")
        headers = {"host": host, "x-amz-content-sha256": digest, "x-amz-date": amz_date}
        headers["Authorization"] = sign(method, path, query, headers, digest, c["access_key"], c["secret"],
                                        c["region"], amz_date)
        if body or method == "PUT":
            headers["Content-Length"] = str(len(body))
        target = _enc(path, "/") + ("?" + "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(query.items()))
                                    if query else "")
        cls = http.client.HTTPSConnection if c["scheme"] == "https" else http.client.HTTPConnection
        conn = cls(c["host"], c["port"], timeout=self.timeout)
        try:
            conn.request(method, target, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read(limit + 1)
            if len(data) > limit:
                raise Refused(f"the bucket answered with more than {limit} bytes")
            return resp.status, data
        except (OSError, http.client.HTTPException) as e:
            raise Refused(f"cannot reach the bucket: {type(e).__name__}") from None
        finally:
            conn.close()

    @staticmethod
    def _why(status: int, data: bytes) -> str:
        """The store's error code if it sent one. Never the body: it may echo request headers."""
        m = re.search(rb"<Code>([A-Za-z0-9]{1,64})</Code>", data[:2048])
        return f"HTTP {status}" + (f" {m.group(1).decode()}" if m else "")

    def listing(self, max_objects: int) -> tuple[dict, list[str]]:
        """({id: (name, size)}, [keys that are not saves]) for everything under the prefix."""
        saves, strays, marker = {}, [], ""
        prefix = self.cfg["prefix"]
        while True:
            query = {"prefix": prefix, "max-keys": str(PAGE)}
            if marker:
                query["marker"] = marker
            status, data = self._request("GET", "", query, b"", 1 << 20)
            if status != 200:
                raise Refused(f"cannot list the bucket: {self._why(status, data)}")
            try:
                root = ET.fromstring(data)
            except ET.ParseError:
                raise Refused("cannot list the bucket: the answer is not XML") from None
            keys, truncated, next_marker = [], False, ""
            for el in root.iter():
                tag = el.tag.rsplit("}", 1)[-1]
                if tag == "Contents":
                    fields = {ch.tag.rsplit("}", 1)[-1]: (ch.text or "") for ch in el}
                    keys.append((fields.get("Key", ""), fields.get("Size", "")))
                elif tag == "IsTruncated":
                    truncated = (el.text or "").strip() == "true"
                elif tag == "NextMarker":
                    next_marker = el.text or ""
            _sort([(k, int(z) if z.isdigit() else -1) for k, z in keys], prefix, saves, strays, max_objects)
            if not truncated:
                return saves, strays
            new = next_marker or (keys[-1][0] if keys else "")
            if not new or new == marker:
                raise Refused("cannot list the bucket: the listing does not advance")
            marker = new

    def put(self, sid: str, name: str, blob: bytes) -> None:
        status, data = self._request("PUT", f"{self.cfg['prefix']}{sid}/{name}", {}, blob, 1 << 16)
        if status not in (200, 201, 204):
            raise Refused(f"upload refused: {self._why(status, data)}")

    def get(self, sid: str, name: str, max_bytes: int) -> bytes:
        status, data = self._request("GET", f"{self.cfg['prefix']}{sid}/{name}", {}, b"", max(max_bytes, 1 << 16))
        if status != 200:
            raise Refused(f"download refused: {self._why(status, data)}")
        return data


def _sort(keys, prefix: str, saves: dict, strays: list, max_objects: int) -> None:
    """File (key, size) pairs from one listing page as saves or strays."""
    for key, size in keys:
        m = KEY.fullmatch(key[len(prefix):]) if key.startswith(prefix) else None
        if m and isinstance(size, int) and size >= 0:
            saves.setdefault(m.group(1), (m.group(2), size))
        else:
            strays.append(key)
        if len(saves) + len(strays) > max_objects:
            raise Refused(f"the bucket holds more than {max_objects} objects under the prefix")


class _NoServiceError(Exception):
    pass


class OciBucket:
    """The same three calls on OCI's own API, through the `oci` package and an API signing key."""

    def __init__(self, cfg: dict, timeout: float = 30.0, client=None, service_error=None):
        self.cfg = cfg
        if client is None:
            try:
                import oci
            except ImportError:
                raise Refused("\"api\": \"oci\" needs the oci package: pip install oci") from None
            try:
                conf = oci.config.from_file(cfg["oci_config"], cfg["oci_profile"])
                client = oci.object_storage.ObjectStorageClient(conf, timeout=(timeout, timeout))
            except Exception as e:  # the SDK raises several unrelated types for a bad config
                raise Refused(f"the OCI config cannot be used: {type(e).__name__}") from None
            service_error = oci.exceptions.ServiceError
        self.client, self.service_error = client, service_error or _NoServiceError

    def _call(self, fn, *args, **kw):
        try:
            return fn(self.cfg["namespace"], self.cfg["bucket"], *args, **kw)
        except self.service_error:
            raise
        except Exception as e:
            raise Refused(f"cannot reach the bucket: {type(e).__name__}") from None

    def _why(self, e) -> str:
        """Status and error code. Never the message: it can carry request details."""
        code = getattr(e, "code", "")
        return f"HTTP {getattr(e, 'status', '?')}" + (f" {code}" if re.fullmatch(r"[A-Za-z0-9]{1,64}", str(code)) else "")

    def listing(self, max_objects: int) -> tuple[dict, list[str]]:
        saves, strays, start = {}, [], None
        prefix = self.cfg["prefix"]
        while True:
            try:
                data = self._call(self.client.list_objects, prefix=prefix, start=start, limit=PAGE,
                                  fields="name,size").data
            except self.service_error as e:
                raise Refused(f"cannot list the bucket: {self._why(e)}") from None
            _sort([(o.name, o.size) for o in data.objects], prefix, saves, strays, max_objects)
            if not data.next_start_with:
                return saves, strays
            if data.next_start_with == start:
                raise Refused("cannot list the bucket: the listing does not advance")
            start = data.next_start_with

    def put(self, sid: str, name: str, blob: bytes) -> None:
        try:
            self._call(self.client.put_object, f"{self.cfg['prefix']}{sid}/{name}", blob, if_none_match="*")
        except self.service_error as e:
            if getattr(e, "status", None) == 412:      # already there: the read-back decides if it is ours
                return
            raise Refused(f"upload refused: {self._why(e)}") from None

    def get(self, sid: str, name: str, max_bytes: int) -> bytes:
        try:
            resp = self._call(self.client.get_object, f"{self.cfg['prefix']}{sid}/{name}")
        except self.service_error as e:
            raise Refused(f"download refused: {self._why(e)}") from None
        data = resp.data.raw.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise Refused(f"too large: more than {max_bytes} bytes")
        return data


def connect(cfg: dict, timeout: float = 30.0):
    return OciBucket(cfg, timeout) if cfg["api"] == "oci" else Bucket(cfg, timeout)


# ---- the three moves -------------------------------------------------------------------------

def _checked(blob: bytes, sid: str, max_bytes: int) -> None:
    if len(blob) > max_bytes:
        raise Refused(f"too large: {len(blob)} bytes")
    if hashlib.sha256(blob).hexdigest() != sid:
        raise Refused("the bytes do not match the id")
    qos_saves.check_sealed(blob)


def status(bucket: Bucket, d: str, max_files: int) -> dict:
    there, strays = bucket.listing(max_files * 4)
    here = {sid: name for sid, _size, name in qos_saves.listing(d)}
    return {"here_only": sorted(set(here) - set(there)), "there_only": sorted(set(there) - set(here)),
            "both": sorted(set(here) & set(there)), "strays": strays, "here": here, "there": there}


def push(bucket: Bucket, d: str, max_bytes: int, max_files: int, say=print) -> tuple[int, int]:
    """Upload what the bucket lacks. Returns (carried, failed)."""
    st = status(bucket, d, max_files)
    carried = failed = 0
    for sid in st["here_only"]:
        name = st["here"][sid] if KEY.fullmatch(f"{sid}/{st['here'][sid]}") else "save"
        try:
            blob = qos_saves.get(d, sid)
            _checked(blob, sid, max_bytes)
            bucket.put(sid, name, blob)
            if hashlib.sha256(bucket.get(sid, name, max_bytes)).hexdigest() != sid:
                raise Refused("read back from the bucket, the bytes differ")
            carried += 1
            say(f"off-site {sid} {len(blob)} {name}")
        except Refused as e:
            failed += 1
            say(f"FAILED   {sid} {e}")
    return carried, failed


def pull(bucket: Bucket, d: str, max_bytes: int, max_files: int, say=print) -> tuple[int, int]:
    """Download what the directory lacks. Returns (carried, failed)."""
    st = status(bucket, d, max_files)
    carried = failed = 0
    for sid in st["there_only"]:
        name, size = st["there"][sid]
        try:
            if size > max_bytes:
                raise Refused(f"too large: {size} bytes")
            blob = bucket.get(sid, name, max_bytes)
            _checked(blob, sid, max_bytes)
            qos_saves.put(d, name, blob, max_bytes, max_files)
            carried += 1
            say(f"restored {sid} {len(blob)} {name}")
        except Refused as e:
            failed += 1
            say(f"FAILED   {sid} {e}")
    return carried, failed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("check", "status", "push", "pull"):
        p = sub.add_parser(cmd)
        p.add_argument("--config", required=True)
        p.add_argument("--timeout", type=float, default=30.0)
        p.add_argument("--max-files", type=int, default=500)
        if cmd != "check":
            p.add_argument("--dir", required=True)
            p.add_argument("--max-bytes", type=int, default=8192)
    a = ap.parse_args(argv)
    try:
        bucket = connect(load_config(a.config), a.timeout)
        if a.cmd == "check":
            saves, strays = bucket.listing(a.max_files * 4)
            print(f"ok: {len(saves)} saves in the bucket, {len(strays)} other objects under the prefix")
            return 0
        d = os.path.expanduser(a.dir)
        if a.cmd == "status":
            st = status(bucket, d, a.max_files)
            print(f"here only {len(st['here_only'])}, bucket only {len(st['there_only'])}, "
                  f"both {len(st['both'])}, other objects {len(st['strays'])}")
            for label, ids in (("here-only", st["here_only"]), ("bucket-only", st["there_only"])):
                for sid in ids:
                    print(f"{label}\t{sid}")
            return 0
        carried, failed = (push if a.cmd == "push" else pull)(bucket, d, a.max_bytes, a.max_files)
        print(f"{a.cmd}: {carried} carried, {failed} failed")
        return 2 if failed else 0
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
