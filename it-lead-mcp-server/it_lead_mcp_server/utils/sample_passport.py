"""Sample passport: deterministic metadata extraction from requestor-attached
images (EXIF capture time, dimensions, format...). No LLM involved - this is
a factual passport of the sample set that rides ahead to the spec writer,
the coder (as test fixtures) and the QA contract planner. What the task
does WITH the samples (recognize, index, restamp...) is the task's business,
not the platform's.
"""
import json
import os
import time

IMG_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "svg", "bmp"}
# the fields people build date-extraction systems around
EXIF_KEYS = {
    306: "DateTime",            # modification time
    36867: "DateTimeOriginal",  # capture time (what EXIF readers want)
    36868: "DateTimeDigitized",
    271: "Make", 272: "Model",
    282: "XResolution", 305: "Software",
}


def _one(path):
    entry = {"name": os.path.basename(path),
             "size": os.path.getsize(path)}
    try:
        from PIL import Image, ExifTags
        with Image.open(path) as im:
            entry["format"] = im.format
            entry["width"], entry["height"] = im.size
            exif = im.getexif()
            if exif:
                try:
                    exif = {ExifTags.TAGS.get(k, k): v
                            for k, v in exif.items()}
                except Exception:
                    exif = {}
                keep = {}
                for k in ("DateTimeOriginal", "DateTimeDigitized", "DateTime",
                          "Make", "Model", "Software"):
                    if exif.get(k):
                        keep[k] = str(exif[k])[:40]
                if keep:
                    entry["exif"] = keep
    except Exception as e:
        entry["unreadable"] = str(e)[:80]
    return entry


def generate_passport(att_dir):
    """att_dir -> (passport dict, markdown summary) or (None, '') when there
    are no readable images."""
    if not att_dir or not os.path.isdir(att_dir):
        return None, ""
    files = [os.path.join(att_dir, f) for f in sorted(os.listdir(att_dir))
             if f.rsplit(".", 1)[-1].lower() in IMG_EXTS]
    if not files:
        return None, ""
    entries = [_one(p) for p in files]
    with_exif = [e for e in entries if e.get("exif", {}).get("DateTimeOriginal")
                 or e.get("exif", {}).get("DateTime")]
    models = sorted({f"{e['exif'].get('Make', '')} {e['exif'].get('Model', '')}".strip()
                     for e in entries if e.get("exif")
                     if e["exif"].get("Make") or e["exif"].get("Model")})
    passport = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(entries),
        "with_capture_time": len(with_exif),
        "devices": models[:10],
        "formats": sorted({e.get("format", os.path.splitext(e["name"])[1])
                           .upper() for e in entries}),
        "files": entries,
    }
    lines = [f"Sample set passport: {len(entries)} images, "
             f"{len(with_exif)} carry EXIF capture time. "
             f"Devices: {', '.join(models[:5]) or 'не определены'}. "
             f"Formats: {', '.join(passport['formats'])}."]
    for e in entries[:5]:
        ex = e.get("exif") or {}
        lines.append(f"- {e['name']}: {e.get('format', '?')} "
                     f"{e.get('width', '?')}x{e.get('height', '?')}, "
                     f"DateTimeOriginal={ex.get('DateTimeOriginal', '—')}, "
                     f"DateTime={ex.get('DateTime', '—')}")
    if len(entries) > 5:
        lines.append(f"- ... ещё {len(entries) - 5} (полный список в passport.json)")
    return passport, "\n".join(lines)


def write_passport(att_dir):
    """Generate and persist passport.json next to the samples. Returns
    (passport, markdown)."""
    passport, md = generate_passport(att_dir)
    if passport:
        with open(os.path.join(att_dir, "passport.json"), "w") as f:
            json.dump(passport, f, ensure_ascii=False, indent=1)
    return passport, md
