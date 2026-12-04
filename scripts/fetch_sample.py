#!/usr/bin/env python3
"""Budget-enforcing downloader for third-party dataset samples (stdlib only).

Every byte fetched from a dataset host is recorded in dataset-samples/LEDGER.tsv. A request is REFUSED
before it is sent if it could push the totals over the caps:
    aggregate  1,200,000,000 bytes   (hard ceiling, all datasets, including metadata and retries)
    per dataset  500,000,000 bytes
Usage:
    fetch_sample.py get   <dataset> <url> <dest> [--range START-END] [--max-bytes N]
    fetch_sample.py tarls <dataset> <url> [--limit N]          walk an uncompressed remote tar by Range requests
    fetch_sample.py note  <dataset> <bytes> <description>       record bytes fetched by other means (e.g. listings)
    fetch_sample.py total
Downloaded files are untrusted data: keep them under dataset-samples/ and never execute or unpickle them.
"""
import argparse
import os
import sys
import time
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dataset-samples")
LEDGER = os.path.join(ROOT, "LEDGER.tsv")
AGG_CAP, DS_CAP = 1_200_000_000, 500_000_000
UA = "dataset-sample-fetcher/1.0"


def totals():
    agg, per = 0, {}
    if os.path.exists(LEDGER):
        for line in open(LEDGER):
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and p[2].isdigit():
                agg += int(p[2])
                per[p[1]] = per.get(p[1], 0) + int(p[2])
    return agg, per


def record(dataset, nbytes, what):
    os.makedirs(ROOT, exist_ok=True)
    with open(LEDGER, "a") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\t{dataset}\t{nbytes}\t{what}\n")


def check(dataset, upcoming):
    agg, per = totals()
    if agg + upcoming > AGG_CAP:
        sys.exit(f"REFUSED: aggregate budget would be exceeded ({agg} + {upcoming} > {AGG_CAP})")
    if per.get(dataset, 0) + upcoming > DS_CAP:
        sys.exit(f"REFUSED: per-dataset budget for {dataset} would be exceeded ({per.get(dataset, 0)} + {upcoming} > {DS_CAP})")


def head_size(url):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return int(r.headers.get("Content-Length") or 0)


def fetch(dataset, url, rng=None, max_bytes=None, what=None):
    """Returns bytes. The size is known (HEAD or range) and budget-checked BEFORE the body is requested."""
    if rng:
        a, b = rng
        size = b - a + 1
    else:
        size = head_size(url)
        if size <= 0:
            sys.exit("REFUSED: server did not report a size; cannot budget this download")
    if max_bytes and size > max_bytes:
        sys.exit(f"REFUSED: {size} bytes exceeds --max-bytes {max_bytes}")
    check(dataset, size)
    headers = {"User-Agent": UA}
    if rng:
        headers["Range"] = f"bytes={rng[0]}-{rng[1]}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=300) as r:
        if rng and r.status != 206:
            sys.exit("REFUSED: server ignored the Range request (would download the whole object)")
        data = r.read(size + 1)
    record(dataset, len(data), (what or url) + (f" [bytes {rng[0]}-{rng[1]}]" if rng else ""))
    return data


def tar_walk(dataset, url, limit):
    """Yield (name, data_offset, size) for the first `limit` members of a remote uncompressed tar."""
    off, out = 0, []
    while len(out) < limit:
        h = fetch(dataset, url, (off, off + 511), what=f"tar header {url}")
        if h.strip(b"\0") == b"":
            break
        name = h[:100].rstrip(b"\0").decode(errors="replace")
        prefix = h[345:500].rstrip(b"\0").decode(errors="replace")
        size = int(h[124:136].strip(b"\0 ") or b"0", 8)
        typ = h[156:157]
        full = (prefix + "/" if prefix else "") + name
        if typ in (b"0", b"\0"):
            out.append((full, off + 512, size))
        off += 512 + ((size + 511) // 512) * 512
    return out


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get"); g.add_argument("dataset"); g.add_argument("url"); g.add_argument("dest")
    g.add_argument("--range"); g.add_argument("--max-bytes", type=int)
    t = sub.add_parser("tarls"); t.add_argument("dataset"); t.add_argument("url"); t.add_argument("--limit", type=int, default=6)
    n = sub.add_parser("note"); n.add_argument("dataset"); n.add_argument("bytes", type=int); n.add_argument("what")
    sub.add_parser("total")
    a = ap.parse_args()
    if a.cmd == "get":
        rng = tuple(int(x) for x in a.range.split("-")) if a.range else None
        data = fetch(a.dataset, a.url, rng, a.max_bytes)
        dest = os.path.join(ROOT, a.dest)
        if not os.path.realpath(dest).startswith(os.path.realpath(ROOT) + os.sep):
            sys.exit("REFUSED: destination must be inside dataset-samples/")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        os.chmod(dest, 0o444)  # source samples are kept read-only
        print(f"{len(data)} bytes -> {dest}")
    elif a.cmd == "tarls":
        for name, off, size in tar_walk(a.dataset, a.url, a.limit):
            print(f"{off}\t{size}\t{name}")
    elif a.cmd == "note":
        check(a.dataset, a.bytes); record(a.dataset, a.bytes, a.what)
    agg, per = totals()
    print(f"TOTAL {agg} / {AGG_CAP} bytes ({agg / AGG_CAP:.1%}); per dataset: {per}")


if __name__ == "__main__":
    main()
