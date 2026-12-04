"""CVAT interoperability (file-level). Converts between "CVAT for video 1.1" XML and das.annotation/v1 items so
spatial work (boxes/polygons/tracks) can be done in a CVAT instance and brought back as an IMPORTED proposal
(never as accepted truth). No CVAT server was available in this build: the XML conversion is unit-tested against
hand-written documents; talking to a live CVAT REST API is not implemented (see docs/integrations.md)."""
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr

from .. import anno

MAX_XML_BYTES = 20 * 1024 * 1024


class CvatError(ValueError):
    pass


def to_items(xml_text: str, fps: float, stream: str, track_key: str = "objects", keyframes_only: bool = True) -> dict:
    """CVAT video XML -> payload with one bbox item per (keyframe) box; polygons become polygon items."""
    if len(xml_text) > MAX_XML_BYTES:
        raise CvatError("CVAT XML is too large")
    if "<!DOCTYPE" in xml_text or "<!ENTITY" in xml_text:
        raise CvatError("XML with DOCTYPE/ENTITY declarations is refused")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise CvatError(f"not valid XML: {e}") from None
    size = root.find("./meta/task/original_size")
    if size is None:
        raise CvatError("missing meta/task/original_size (need frame width/height to normalize coordinates)")
    W, H = float(size.findtext("width")), float(size.findtext("height"))
    if fps <= 0 or W <= 0 or H <= 0:
        raise CvatError("invalid fps or frame size")
    items = []
    for tr in root.findall("track"):
        tid, label = tr.get("id"), tr.get("label")
        for b in tr.findall("box"):
            if b.get("outside") == "1" or (keyframes_only and b.get("keyframe") != "1"):
                continue
            x1, y1, x2, y2 = (float(b.get(k)) for k in ("xtl", "ytl", "xbr", "ybr"))
            f = int(b.get("frame"))
            items.append({"id": f"cvat-t{tid}-f{f}", "track": track_key, "type": "bbox", "label": label, "t": round(f / fps, 4), "stream": stream,
                          "geometry": {"kind": "bbox", "x": round(max(0.0, x1 / W), 6), "y": round(max(0.0, y1 / H), 6),
                                       "w": round(min(x2, W) / W - max(0.0, x1 / W), 6), "h": round(min(y2, H) / H - max(0.0, y1 / H), 6)},
                          "attrs": {"cvat_track_id": tid, "source_frame": f, "occluded": b.get("occluded") == "1"}})
        for p in tr.findall("polygon"):
            if p.get("outside") == "1" or (keyframes_only and p.get("keyframe") != "1"):
                continue
            f = int(p.get("frame"))
            pts = [[round(float(x) / W, 6), round(float(y) / H, 6)] for x, y in (pt.split(",") for pt in p.get("points").split(";"))]
            items.append({"id": f"cvat-t{tid}-p{f}", "track": track_key + "_polygons", "type": "polygon", "label": label, "t": round(f / fps, 4),
                          "stream": stream, "geometry": {"kind": "polygon", "points": pts}, "attrs": {"cvat_track_id": tid, "source_frame": f}})
    return {"format": anno.ANNOTATION_FORMAT, "episode_labels": {}, "items": items}


def from_items(payload: dict, fps: float, width: int, height: int, stream: str, frames: int, name: str = "episode") -> str:
    """das bbox items on one camera -> CVAT video XML (each box becomes a one-keyframe track)."""
    out = ['<?xml version="1.0" encoding="utf-8"?>', "<annotations>", "<version>1.1</version>",
           f"<meta><task><name>{quoteattr(name)[1:-1]}</name><size>{frames}</size><mode>interpolation</mode>"
           f"<original_size><width>{width}</width><height>{height}</height></original_size></task></meta>"]
    n = 0
    for it in payload.get("items", []):
        if it.get("type") != "bbox" or it.get("stream") != stream:
            continue
        g = it["geometry"]
        f = min(frames - 1, max(0, round(it["t"] * fps)))
        out.append(f'<track id="{n}" label={quoteattr(str(it.get("label") or "object"))} source="das">'
                   f'<box frame="{f}" keyframe="1" outside="0" occluded="0" xtl="{g["x"] * width:.2f}" ytl="{g["y"] * height:.2f}" '
                   f'xbr="{(g["x"] + g["w"]) * width:.2f}" ybr="{(g["y"] + g["h"]) * height:.2f}" z_order="0"/></track>')
        n += 1
    out.append("</annotations>")
    return "\n".join(out)
