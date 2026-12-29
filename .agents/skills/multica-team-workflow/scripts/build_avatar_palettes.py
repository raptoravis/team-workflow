"""Build bundled user-color frames offline. Installation never runs this builder."""

import argparse
import hashlib
import json
from pathlib import Path

from avatar_palettes import PALETTES


ROOT = Path(__file__).resolve().parents[1] / "avatars"
ROLES = ("dev", "review", "verify", "qa")


def build(output):
    try:
        from PIL import Image, ImageDraw
        from PIL.PngImagePlugin import PngInfo
    except ImportError:
        raise ValueError("仅预生成头像需要 Pillow：python -m pip install -r requirements-avatar-build.txt") from None
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    entries = []
    for role in ROLES:
        source = ROOT / (role + ".png")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        with Image.open(source) as opened:
            original = opened.convert("RGB").resize((800, 800), Image.Resampling.LANCZOS)
        mask = Image.new("L", (800, 800), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 799, 799), fill=255)
        for key, (label, color) in PALETTES.items():
            accent = tuple(bytes.fromhex(color[1:]))
            pale = tuple(round(channel * 0.14 + 255 * 0.86) for channel in accent)
            canvas = Image.new("RGB", (1024, 1024), pale)
            drawing = ImageDraw.Draw(canvas)
            drawing.ellipse((16, 16, 1007, 1007), fill=pale, outline=accent, width=48)
            canvas.paste(original, (112, 112), mask)
            final = canvas.resize((512, 512), Image.Resampling.LANCZOS)
            metadata = PngInfo()
            metadata.add_text("MTW_AVATAR_PALETTE", key)
            metadata.add_text("MTW_AVATAR_ROLE", role)
            metadata.add_text("MTW_AVATAR_SOURCE_SHA256", digest)
            path = output / f"{role}-{key}.png"
            final.save(path, format="PNG", pnginfo=metadata, optimize=True)
            entries.append(dict(file=path.name, role=role, palette=key, label=label, accent=color,
                                source_sha256=digest, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    (output / "user-palettes.json").write_text(
        json.dumps(dict(format="mtw-user-avatar-palettes-v1", files=entries), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print("Built", len(entries), "prebuilt PNG portraits in", output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT)
    args = parser.parse_args()
    build(args.output_dir)


if __name__ == "__main__":
    main()
