#!/usr/bin/env python3
"""CueWire macOS .app / .zip / .dmg 跨平台打包器（支持在 Windows 与 macOS 上运行）。

核心职责：
1. 校验 dotnet publish 产出的 Mach-O 64 位二进制头与目标架构（osx-arm64 = ARM64，osx-x64 = X86_64）；
2. 组装标准 CueWire.app 目录结构（Contents/Info.plist、PkgInfo、MacOS/*、Resources/*.icns、THIRD-PARTY-NOTICES.txt、Resources/tools/ffmpeg/*）；
3. 严禁打入 libndi.dylib（保持运行时动态探测策略）及 Windows 专属 .exe/.ps1；
4. 在 macOS 上自动执行逐文件 Ad-hoc 签名（codesign -s -，或读取 APPLE_CODESIGN_IDENTITY 走正式 Developer ID + Hardened Runtime），在 Windows 上若装有 rcodesign 也可签名；
5. 生成保留 Unix 0755 可执行权限位的 .app.zip（Windows 交叉构建后拷到 Mac 解压即具备可执行权限）；
6. 在 macOS 上通过 hdiutil 生成带 /Applications 快捷方式与《首次打开说明.txt》的独立 .dmg 镜像及 .sha256 校验文件。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MACOS_INSTALLER_DIR = ROOT / "installer" / "macos"
ASSETS_DIR = ROOT / "src" / "CuePointsCN.App" / "Assets"

MACHO_MAGIC_64_LE = 0xFEEDFACF
CPU_TYPE_X86_64 = 0x01000007
CPU_TYPE_ARM64 = 0x0100000C

RID_CONFIG = {
    "osx-arm64": {
        "cpu_type": CPU_TYPE_ARM64,
        "arch_priority": "arm64",
        "min_macos": "12.0",
        "label": "Apple Silicon (arm64)",
    },
    "osx-x64": {
        "cpu_type": CPU_TYPE_X86_64,
        "arch_priority": "x86_64",
        "min_macos": "11.0",
        "label": "Intel (x86_64)",
    },
}

WINDOWS_ONLY_SUFFIXES = {".exe", ".ps1", ".cmd", ".bat", ".ico"}


def verify_macho_binary(path: Path, expected_cpu_type: int | None = None) -> tuple[int, int]:
    data = path.read_bytes()[:16]
    if len(data) < 8:
        raise ValueError(f"{path} 文件过小，不是有效的 Mach-O 二进制")
    magic, cpu_type = struct.unpack("<II", data[:8])
    if magic != MACHO_MAGIC_64_LE:
        raise ValueError(f"{path} 不是 64 位 Mach-O 可执行文件 (magic=0x{magic:08X})")
    if expected_cpu_type is not None and cpu_type != expected_cpu_type:
        raise ValueError(
            f"{path} CPU 架构不匹配：期望 0x{expected_cpu_type:08X}，实际 0x{cpu_type:08X}"
        )
    return magic, cpu_type


def is_macho_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 8:
            return False
        with path.open("rb") as f:
            head = f.read(4)
        if len(head) < 4:
            return False
        (magic,) = struct.unpack("<I", head)
        return magic in (MACHO_MAGIC_64_LE, 0xCAFEBABE, 0xBEBAFECA)
    except OSError:
        return False


def ensure_icons() -> None:
    app_icns = MACOS_INSTALLER_DIR / "CueWire.icns"
    doc_icns = MACOS_INSTALLER_DIR / "Document.icns"
    if app_icns.exists() and doc_icns.exists():
        return
    script = ROOT / "tools" / "make-macos-icns.py"
    subprocess.run([sys.executable, str(script)], check=True)


def render_info_plist(version: str, rid: str) -> str:
    cfg = RID_CONFIG[rid]
    template = (MACOS_INSTALLER_DIR / "Info.plist.template").read_text(encoding="utf-8")
    clean_ver = version.lstrip("vV").strip() or "1.0.0"
    rendered = (
        template.replace("{{APP_VERSION}}", clean_ver)
        .replace("{{APP_BUILD_VERSION}}", clean_ver)
        .replace("{{MIN_MACOS_VERSION}}", str(cfg["min_macos"]))
        .replace("{{ARCH_PRIORITY}}", str(cfg["arch_priority"]))
    )
    return rendered.replace("\r\n", "\n")


def should_make_executable(rel_posix: str, full_path: Path) -> bool:
    if rel_posix in ("Contents/MacOS/CueWire", "Contents/MacOS/createdump"):
        return True
    if rel_posix.startswith("Contents/Resources/tools/ffmpeg/"):
        return True
    if full_path.suffix.lower() == ".dylib":
        return True
    return is_macho_file(full_path)


def assemble_app_bundle(
    *,
    rid: str,
    version: str,
    publish_dir: Path,
    out_dir: Path,
    ffmpeg_dir: Path | None = None,
    strip_pdb: bool = True,
) -> Path:
    if rid not in RID_CONFIG:
        raise ValueError(f"不支持的 RID: {rid}（仅支持 {', '.join(RID_CONFIG)}）")

    cfg = RID_CONFIG[rid]
    main_bin = publish_dir / "CueWire"
    if not main_bin.exists():
        raise FileNotFoundError(f"未找到发布主程序: {main_bin}")

    verify_macho_binary(main_bin, int(cfg["cpu_type"]))
    ensure_icons()

    rid_root = out_dir / rid
    app_dir = rid_root / "CueWire.app"
    if app_dir.exists():
        shutil.rmtree(app_dir)

    contents_dir = app_dir / "Contents"
    macos_dir = contents_dir / "MacOS"
    resources_dir = contents_dir / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    resources_dir.mkdir(parents=True, exist_ok=True)

    # 1. Info.plist & PkgInfo（严格 UTF-8 无 BOM + LF）
    (contents_dir / "Info.plist").write_bytes(render_info_plist(version, rid).encode("utf-8"))
    (contents_dir / "PkgInfo").write_bytes(b"APPL????")

    # 2. 复制 dotnet publish 产物到 Contents/MacOS/
    # 注意：Apple codesign 规范要求 Contents/MacOS/ 为纯代码扁平目录，不能包含资源子目录（如 Assets/）；
    # 资源子目录统一归入 Contents/Resources/，避免 codesign --strict 校验报未签名子目录/子组件。
    copied_files = 0
    for src in sorted(publish_dir.rglob("*")):
        if src.is_dir():
            continue
        rel = src.relative_to(publish_dir)
        suffix = src.suffix.lower()
        if suffix in WINDOWS_ONLY_SUFFIXES:
            continue
        if strip_pdb and suffix in (".pdb", ".dbg"):
            continue
        if src.name.lower() == "libndi.dylib":
            continue
        if len(rel.parts) > 1 and rel.parts[0].lower() == "assets":
            # Assets/THIRD-PARTY-NOTICES.txt 在下方步骤 3 已放入 Contents/Resources/；其余 Assets 资源也归入 Resources
            if src.name.upper() != "THIRD-PARTY-NOTICES.TXT":
                res_dst = resources_dir / Path(*rel.parts[1:])
                res_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, res_dst)
            continue
        if len(rel.parts) > 1 and rel.parts[0].lower() == "models":
            # AI 离线 ONNX 模型归入 Contents/Resources/models/，避免 codesign --strict 校验报错
            res_dst = resources_dir / "models" / Path(*rel.parts[1:])
            res_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, res_dst)
            continue

        dst = macos_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied_files += 1

    # 3. 品牌图标与第三方许可声明
    shutil.copy2(MACOS_INSTALLER_DIR / "CueWire.icns", resources_dir / "CueWire.icns")
    shutil.copy2(MACOS_INSTALLER_DIR / "Document.icns", resources_dir / "Document.icns")
    notices = ASSETS_DIR / "THIRD-PARTY-NOTICES.txt"
    if notices.exists():
        shutil.copy2(notices, resources_dir / "THIRD-PARTY-NOTICES.txt")

    # 4. 可选随包 macOS 原生 ffmpeg / ffprobe
    bundled_ffmpeg: list[str] = []
    if ffmpeg_dir and ffmpeg_dir.exists():
        dst_ff_dir = resources_dir / "tools" / "ffmpeg"
        for tool in ("ffmpeg", "ffprobe"):
            candidate = ffmpeg_dir / tool
            if candidate.is_file() and is_macho_file(candidate):
                dst_ff_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate, dst_ff_dir / tool)
                bundled_ffmpeg.append(tool)

    # 5. 在 POSIX 宿主上直接赋予 0755 / 0644 权限位
    if os.name != "nt":
        for path in app_dir.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
            else:
                rel_posix = path.relative_to(app_dir).as_posix()
                path.chmod(0o755 if should_make_executable(rel_posix, path) else 0o644)

    print(
        f"[{rid}] Assembled {app_dir} ({copied_files} runtime files, "
        f"arch={cfg['label']}, bundled_ffmpeg={bundled_ffmpeg or 'none'})"
    )
    return app_dir


def codesign_app_bundle(app_dir: Path, rid: str) -> str:
    entitlements = MACOS_INSTALLER_DIR / "entitlements.plist"
    identity = os.environ.get("APPLE_CODESIGN_IDENTITY", "-").strip() or "-"

    if sys.platform == "darwin":
        is_adhoc = identity == "-"
        base_cmd = ["codesign", "--force"]
        if is_adhoc:
            base_cmd.append("--timestamp=none")
        else:
            base_cmd.extend(["--options", "runtime", "--timestamp"])

        # Apple codesign 规范：Contents/MacOS/ 下的每一个子文件（含 .NET .dll / .dylib / createdump / 配置项）
        # 以及 Contents/Resources/ 下的独立 Mach-O 工具（ffmpeg / ffprobe）都必须先于主可执行文件完成签名，
        # 否则签主程序 CueWire 时会报 "code object is not signed at all In subcomponent: *.dll"。
        main_exec = app_dir / "Contents" / "MacOS" / "CueWire"
        macos_dir = app_dir / "Contents" / "MacOS"
        resources_dir = app_dir / "Contents" / "Resources"

        entitled_helpers: list[Path] = []
        plain_subcomponents: list[Path] = []

        if resources_dir.exists():
            for path in sorted(resources_dir.rglob("*")):
                if path.is_file() and (path.suffix.lower() == ".dylib" or is_macho_file(path)):
                    if path.name in ("ffmpeg", "ffprobe"):
                        entitled_helpers.append(path)
                    else:
                        plain_subcomponents.append(path)

        for path in sorted(macos_dir.rglob("*")):
            if not path.is_file() or path == main_exec:
                continue
            if path.name == "createdump":
                entitled_helpers.append(path)
            else:
                plain_subcomponents.append(path)

        # 批量签名普通子组件（.dylib / .dll / .json 等），每批 40 个兼顾速度与参数长度限制
        chunk_size = 40
        for idx in range(0, len(plain_subcomponents), chunk_size):
            chunk = [str(p) for p in plain_subcomponents[idx : idx + chunk_size]]
            subprocess.run([*base_cmd, "-s", identity, *chunk], check=True)

        for helper_path in entitled_helpers:
            subprocess.run(
                [*base_cmd, "--entitlements", str(entitlements), "-s", identity, str(helper_path)],
                check=True,
            )

        subprocess.run(
            [*base_cmd, "--entitlements", str(entitlements), "-s", identity, str(main_exec)],
            check=True,
        )
        subprocess.run(
            [*base_cmd, "--entitlements", str(entitlements), "-s", identity, str(app_dir)],
            check=True,
        )
        mode = "ad-hoc (-)" if is_adhoc else f"Developer ID ({identity})"
        total_signed = len(plain_subcomponents) + len(entitled_helpers) + 1
        print(f"[{rid}] Signed {app_dir.name} via macOS codesign [{mode}] ({total_signed} components)")
        return mode

    rcodesign = shutil.which("rcodesign")
    if rcodesign:
        subprocess.run(
            [rcodesign, "sign", "--entitlements-xml-path", str(entitlements), str(app_dir)],
            check=True,
        )
        print(f"[{rid}] Signed {app_dir.name} on Windows via rcodesign (ad-hoc)")
        return "rcodesign-adhoc"

    print(
        f"[{rid}] Host is {sys.platform} (no native codesign / rcodesign): "
        "Mach-O .app bundle assembled; Ad-hoc signature will be applied by build-macos.yml CI or release-macos.sh on macOS."
    )
    return "unsigned-cross-host"


def write_sha256_sidecar(artifact: Path) -> Path:
    h = hashlib.sha256()
    with artifact.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    sidecar = Path(str(artifact) + ".sha256")
    sidecar.write_text(f"{digest}  {artifact.name}\n", encoding="utf-8", newline="\n")
    return sidecar


def create_posix_zip(app_dir: Path, zip_path: Path) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()

    if sys.platform == "darwin":
        # macOS 原生 ditto 完整保留 POSIX 0755 权限位与 .dll 上的 com.apple.cs.* 扩展属性签名
        subprocess.run(
            ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app_dir), str(zip_path)],
            check=True,
        )
    else:
        now_tuple = time.localtime()[:6]
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for item in sorted(app_dir.rglob("*")):
                rel_inside_app = item.relative_to(app_dir).as_posix()
                arcname = f"CueWire.app/{rel_inside_app}"
                if item.is_dir():
                    zi = zipfile.ZipInfo(arcname + "/", date_time=now_tuple)
                    zi.create_system = 3  # Unix
                    zi.external_attr = (0o040755 << 16) | 0x10
                    zf.writestr(zi, b"")
                else:
                    exec_bit = should_make_executable(rel_inside_app, item)
                    mode = 0o100755 if exec_bit else 0o100644
                    zi = zipfile.ZipInfo(arcname, date_time=now_tuple)
                    zi.create_system = 3  # Unix
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    zi.external_attr = mode << 16
                    zf.writestr(zi, item.read_bytes())

    write_sha256_sidecar(zip_path)
    print(f"Created POSIX-permission-preserving archive: {zip_path} ({round(zip_path.stat().st_size / 1048576, 1)} MB)")
    return zip_path


def create_dmg(app_dir: Path, dmg_path: Path, version: str, rid: str) -> Path:
    if sys.platform != "darwin":
        raise RuntimeError("hdiutil .dmg 制作仅能在 macOS 宿主或 GitHub Actions macOS Runner 上运行（Windows 请用 --zip 或推送触发 CI）")

    dmg_path.parent.mkdir(parents=True, exist_ok=True)
    if dmg_path.exists():
        dmg_path.unlink()

    clean_ver = version.lstrip("vV").strip() or "1.0.0"
    vol_name = f"CueWire {clean_ver} ({'Apple Silicon' if rid == 'osx-arm64' else 'Intel'})"

    with tempfile.TemporaryDirectory(prefix=f"cuewire-dmg-{rid}-") as stage_raw:
        stage = Path(stage_raw)
        # 必须使用 macOS ditto 拷贝 .app 包（Python shutil.copytree 在 macOS 上不拷贝 xattr，会丢失 .dll 的扩展属性签名）
        subprocess.run(["ditto", str(app_dir), str(stage / "CueWire.app")], check=True)
        os.symlink("/Applications", stage / "Applications")
        readme_src = MACOS_INSTALLER_DIR / "首次打开说明.txt"
        if readme_src.exists():
            shutil.copy2(readme_src, stage / "首次打开说明.txt")

        subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                vol_name,
                "-srcfolder",
                str(stage),
                "-ov",
                "-format",
                "UDZO",
                str(dmg_path),
            ],
            check=True,
        )

    identity = os.environ.get("APPLE_CODESIGN_IDENTITY", "-").strip() or "-"
    if identity != "-":
        subprocess.run(["codesign", "--force", "--timestamp", "-s", identity, str(dmg_path)], check=True)

    write_sha256_sidecar(dmg_path)
    print(f"[{rid}] Created DMG: {dmg_path} ({round(dmg_path.stat().st_size / 1048576, 1)} MB)")
    return dmg_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Assemble CueWire macOS .app / .zip / .dmg distribution package")
    parser.add_argument("--rid", required=True, choices=sorted(RID_CONFIG.keys()))
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--publish-dir", required=True, type=Path)
    parser.add_argument("--out-dir", default=ROOT / "dist" / "macos", type=Path)
    parser.add_argument("--ffmpeg-dir", default=None, type=Path)
    parser.add_argument("--keep-pdb", action="store_true")
    parser.add_argument("--zip", action="store_true", help="Create CueWire-<ver>-<rid>.app.zip with POSIX 0755 permissions")
    parser.add_argument("--dmg", action="store_true", help="Create CueWire-<ver>-<rid>.dmg via hdiutil (macOS only)")
    args = parser.parse_args()

    clean_ver = args.version.lstrip("vV").strip() or "1.0.0"
    app_dir = assemble_app_bundle(
        rid=args.rid,
        version=clean_ver,
        publish_dir=args.publish_dir.resolve(),
        out_dir=args.out_dir.resolve(),
        ffmpeg_dir=args.ffmpeg_dir.resolve() if args.ffmpeg_dir else None,
        strip_pdb=not args.keep_pdb,
    )
    codesign_app_bundle(app_dir, args.rid)

    if args.zip:
        zip_target = args.out_dir.resolve() / f"CueWire-{clean_ver}-{args.rid}.app.zip"
        create_posix_zip(app_dir, zip_target)

    if args.dmg:
        dmg_target = args.out_dir.resolve() / f"CueWire-{clean_ver}-{args.rid}.dmg"
        create_dmg(app_dir, dmg_target, clean_ver, args.rid)


if __name__ == "__main__":
    main()
