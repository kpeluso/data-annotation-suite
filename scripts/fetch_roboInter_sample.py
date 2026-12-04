#!/usr/bin/env python3
"""Fetch 2 complete RoboInter (DROID-derived subset) LeRobot v2.1 episodes WITHOUT downloading a chunk tar:
walk the uncompressed tar headers with 512-byte Range requests, then range-fetch only the needed members.
All bytes go through scripts/fetch_sample.py's budget ledger."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_sample as fs  # noqa: E402

DS = "roboInter"
BASE = ("https://huggingface.co/datasets/InternRobotics/RoboInter-Data/resolve/0208b79c34eca4d214cdb5d07f5ae0f7cc634340/"
        "Annotation_with_action_lerobotv21/lerobot_droid_anno")
TARGETS = {"episode_000119": 1024, "episode_000586": 316928}   # parquet data offsets found with `tarls`
SIZES = {"episode_000119": 315370, "episode_000586": 122046}
OUT = "roboInter/lerobot_droid_anno"


def save(rel, data):
    dest = os.path.join(fs.ROOT, OUT, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    os.chmod(dest, 0o444)
    print("saved", rel, len(data), flush=True)


def main():
    for ep, off in TARGETS.items():
        save(f"data/chunk-000/{ep}.parquet", fs.fetch(DS, BASE + "/data/chunk-000.tar", (off, off + SIZES[ep] - 1), what=f"{ep}.parquet"))
    url = BASE + "/videos/chunk-000.tar"
    need = {(cam, ep) for ep in TARGETS for cam in ("observation.images.primary", "observation.images.wrist")}
    off, n = 0, 0
    while need and n < 2100:
        h = fs.fetch(DS, url, (off, off + 511), what="video tar header")
        n += 1
        if h.strip(b"\0") == b"":
            break
        name = h[:100].rstrip(b"\0").decode(errors="replace")
        size = int(h[124:136].strip(b"\0 ") or b"0", 8)
        parts = name.split("/")
        if len(parts) == 3 and (parts[1], parts[2][:-4]) in need:
            if size > 20_000_000:
                sys.exit("unexpectedly large member; stopping")
            save(f"videos/chunk-000/{parts[1]}/{parts[2]}", fs.fetch(DS, url, (off + 512, off + 512 + size - 1), what=name))
            need.discard((parts[1], parts[2][:-4]))
        off += 512 + ((size + 511) // 512) * 512
        time.sleep(0.05)
    print("headers walked:", n, "missing:", need, "totals:", fs.totals(), flush=True)


if __name__ == "__main__":
    main()
