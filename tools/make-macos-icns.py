#!/usr/bin/env python3
"""从仓库 PNG 品牌资源生成 macOS 标准 .icns 图标文件（CueWrie.icns 与 Document.icns）。

跨平台纯 Python 实现：在 Windows、macOS、Linux 上均可直接运行，无需 Xcode / iconutil。
若环境装有 Pillow (PIL)，自动按 Lanczos 生成 16~1024 全套 Retina 图标块；
若未装 Pillow，直接使用仓库现有的 512px / 256px 标准 PNG 块封装合法 ICNS 容器。
"""

from __future__ import annotations

import io
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = ROOT / "src" / "CuePointsCN.App" / "Assets"
OUT_DIR = ROOT / "installer" / "macos"

# Apple ICNS PNG block tags: (OSType, pixel_size)
ICNS_PNG_SLOTS: list[tuple[bytes, int]] = [
    (b"icp4", 16),
    (b"icp5", 32),
    (b"ic11", 32),    # 16pt @2x
    (b"icp6", 64),
    (b"ic12", 64),    # 32pt @2x
    (b"ic07", 128),
    (b"ic08", 256),
    (b"ic13", 256),   # 128pt @2x
    (b"ic09", 512),
    (b"ic14", 512),   # 256pt @2x
    (b"ic10", 1024),  # 512pt @2x
]


def _pack_icns(blocks: list[tuple[bytes, bytes]]) -> bytes:
    body = bytearray()
    for tag, png_bytes in blocks:
        if len(tag) != 4:
            raise ValueError(f"Invalid ICNS tag: {tag!r}")
        if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError(f"Block {tag!r} payload is not a valid PNG")
        body.extend(tag)
        body.extend(struct.pack(">I", 8 + len(png_bytes)))
        body.extend(png_bytes)

    header = b"icns" + struct.pack(">I", 8 + len(body))
    return header + bytes(body)


def build_icns_from_png(primary_png: Path, fallback_256_png: Path | None, output_icns: Path) -> str:
    try:
        from PIL import Image  # type: ignore

        with Image.open(primary_png) as img:
            rgba = img.convert("RGBA")
            rendered_by_size: dict[int, bytes] = {}
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            for _, px in ICNS_PNG_SLOTS:
                if px not in rendered_by_size:
                    resized = rgba.resize((px, px), resample=resample)
                    buf = io.BytesIO()
                    resized.save(buf, format="PNG", optimize=True)
                    rendered_by_size[px] = buf.getvalue()

        blocks = [(tag, rendered_by_size[px]) for tag, px in ICNS_PNG_SLOTS]
        mode = "pillow-full-retina"
    except ImportError:
        png_512 = primary_png.read_bytes()
        png_256 = fallback_256_png.read_bytes() if (fallback_256_png and fallback_256_png.exists()) else png_512
        blocks = [
            (b"ic08", png_256),
            (b"ic13", png_256),
        ]
        if primary_png.name.endswith("512.png"):
            blocks.extend([(b"ic09", png_512), (b"ic14", png_512)])
        mode = "raw-png-container"

    output_icns.parent.mkdir(parents=True, exist_ok=True)
    data = _pack_icns(blocks)
    output_icns.write_bytes(data)
    return f"{output_icns.name} ({len(data)} bytes, {len(blocks)} blocks, {mode})"


def main() -> None:
    logo_512 = ASSETS_DIR / "logo-512.png"
    logo_256 = ASSETS_DIR / "logo-256.png"
    doc_256 = ASSETS_DIR / "file-cuewrie-256.png"

    if not logo_512.exists():
        raise FileNotFoundError(f"Missing source icon: {logo_512}")
    if not doc_256.exists():
        doc_256 = logo_256 if logo_256.exists() else logo_512

    s1 = build_icns_from_png(logo_512, logo_256, OUT_DIR / "CueWrie.icns")
    s2 = build_icns_from_png(doc_256, doc_256, OUT_DIR / "Document.icns")
    print("Generated macOS icons:")
    print("  -", s1)
    print("  -", s2)


if __name__ == "__main__":
    main()
