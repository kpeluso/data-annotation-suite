#!/usr/bin/env python3
"""Fetch at most 3 episodes from each gated psdn-ai/*-samples dataset on Hugging Face (stdlib only).

Needs HF_TOKEN in .env from an account that has accepted each dataset's terms. Sizes come from the Hub's file listing,
so every download is checked against the budget (scripts/fetch_sample.py: 1.2 GB total, 500 MB per dataset) BEFORE it is
requested, and every byte is written to dataset-samples/LEDGER.tsv. The token is sent to huggingface.co only: it is
dropped when the Hub redirects to its storage host. Files are untrusted data and are never executed.
    scripts/fetch_psdn_samples.py [dataset ...]
"""
import json
import os
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_sample as fs  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT = ["first-person-task-video-samples", "egocentric-activity-video-samples", "behavioral-multimodal-video-samples",
           "humanoid-robot-manipulation-samples"]
MAX_EPISODES = 3


def token():
    for line in open(os.path.join(REPO_ROOT, ".env")):
        if line.startswith("HF_TOKEN="):
            return line.split("=", 1)[1].strip().strip("\"'")
    sys.exit("HF_TOKEN is not set in .env")


class DropAuthOnOtherHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).hostname != "huggingface.co":
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


OPENER = urllib.request.build_opener(DropAuthOnOtherHost)


def get(url, tok):
    return OPENER.open(urllib.request.Request(url, headers={"Authorization": "Bearer " + tok, "User-Agent": fs.UA}), timeout=300)


def main():
    tok = token()
    for ds in sys.argv[1:] or DEFAULT:
        key = "psdn-" + ds.replace("-video-samples", "").replace("-samples", "")
        dest = os.path.join(fs.ROOT, "psdn", ds)
        os.makedirs(dest, exist_ok=True)
        with get(f"https://huggingface.co/api/datasets/psdn-ai/{ds}/tree/main?recursive=true", tok) as r:
            raw = r.read()
        fs.record(key, len(raw), f"file listing psdn-ai/{ds}")
        files = [f for f in json.loads(raw) if f["type"] == "file"]
        small = [f for f in files if not f["path"].endswith(".mp4") and not f["path"].startswith(".")]
        videos = sorted((f for f in files if f["path"].endswith(".mp4")), key=lambda f: f["size"])[:MAX_EPISODES]
        for f in small + sorted(videos, key=lambda f: f["path"]):
            out = os.path.join(dest, os.path.basename(f["path"]))
            if os.path.exists(out) and os.path.getsize(out) == f["size"]:
                continue
            fs.check(key, f["size"])
            n = 0
            with get(f"https://huggingface.co/datasets/psdn-ai/{ds}/resolve/main/{urllib.parse.quote(f['path'])}", tok) as r, open(out + ".part", "wb") as w:
                while chunk := r.read(1 << 20):
                    n += len(chunk)
                    if n > f["size"]:
                        sys.exit(f"REFUSED: {f['path']} is larger than listed")
                    w.write(chunk)
            os.replace(out + ".part", out)
            fs.record(key, n, f"psdn-ai/{ds}/{f['path']}")
            print(f"{ds}: {f['path']} ({n / 1e6:.1f} MB)")
    agg, per = fs.totals()
    print(f"TOTAL {agg} / {fs.AGG_CAP} bytes ({agg / fs.AGG_CAP:.1%})")


if __name__ == "__main__":
    main()
