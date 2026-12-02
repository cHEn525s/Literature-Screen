"""Verify the frozen application and compare the ZIP against the audited directory."""
import argparse
import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

from PyInstaller.archive.readers import CArchiveReader

PRIVATE_FILES = {"secrets.json", "settings.json", "pointer.json", "project.json", "ledger.sqlite3",
                 "batch_storage.json", "snapshot.json", "submitted.json", "bindings.json", "逐条结果.jsonl"}
PRIVATE_DIRS = {".git", ".venv", ".trash", "projects", "deliveries", "manual_inbox", "screening/decisions",
                "01_文献批次", "03_历史归档"}
DRIVE = re.compile(rb"(?<![a-z0-9])[a-z]:[\\/]+[a-z0-9_\x80-\xff]", re.I)
UNC = re.compile(rb"(?<!\\)\\\\[a-z0-9_.-]+\\[a-z0-9_$.-]+\\", re.I)
APP = Path(__file__).resolve().parents[1]
STATIC = APP / "src/literature_screen"
ASSETS = {f"literature_screen/ui/{p.name}" for p in (STATIC/"ui").iterdir()
          if p.suffix in {".html", ".css", ".js", ".png"}}
ASSETS.update({"literature_screen/providers.json", "literature_screen/resources/lung-rct-v1.yaml",
               "literature_screen/resources/multi-rct-v1.yaml", "literature_screen/resources/config/body_matching.yaml",
               "literature_screen/resources/app-icon.ico", "literature_screen/resources/handoff-v1.schema.json",
               "literature_screen/resources/body-clue-rules.json",
               "tools/local_attachment_ocr.ps1", "tools/scansci_supplementary_worker.py"})
CHANNEL_ASSET = "literature_screen/resources/release-channel.json"
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|"
    rb"(?:sk-(?:proj-|svcacct-)?[a-z0-9_-]{24,}|gh[pousr]_[a-z0-9]{30,}|"
    rb"github_pat_[a-z0-9_]{40,}|(?:AKIA|ASIA)[A-Z0-9]{16})(?![a-z0-9_-])", re.I,
)


def host_patterns(build_roots=()):
    roots = {Path.home(), APP, APP.parent.parent, Path(sys.base_prefix), Path(sys.prefix), Path(tempfile.gettempdir())}
    roots.update(Path(p).resolve() for p in build_roots)
    for key in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "VIRTUAL_ENV", "PYTHONPATH"):
        roots.update(Path(p) for p in os.environ.get(key, "").split(os.pathsep) if p and Path(p).is_absolute())
    patterns = set()
    for path in roots:
        for spelling in {str(path), path.as_posix(), str(path).replace("\\", "\\\\"),
                         json.dumps(str(path), ensure_ascii=True)[1:-1]}:
            for encoding in ("utf-8", "utf-16le", "gb18030"):
                patterns.add(spelling.encode(encoding).lower())
    return patterns


def member_name(name):
    path = PurePosixPath(name.replace("\\", "/"))
    lower = path.as_posix().casefold()
    if (path.is_absolute() or PureWindowsPath(name).drive or ".." in path.parts or
            any(part in PRIVATE_DIRS or part.startswith(".env") or part in PRIVATE_FILES or
                "__prj_" in part for part in lower.split("/")) or
            any("/"+d+"/" in "/"+lower+"/" for d in PRIVATE_DIRS) or
            path.suffix.lower() in {".xlsx", ".xls", ".docx", ".pdf", ".sqlite", ".sqlite3", ".jsonl"}):
        raise ValueError(f"禁止分发的成员 {name}")


def audit(folder, build_roots=()):
    host = host_patterns([folder, *build_roots])
    counts = dict(files=0, zip_members=0, frozen_modules=0)
    manifest = {}

    def check(name, data, owned=False):
        member_name(name)
        lower = data.lower()
        if any(path in lower for path in host):
            raise ValueError(f"成员含构建机绝对路径：{name}")
        # Detect plain and UTF-16 path literals in our shipped resources and frozen code.
        binary_image = PurePosixPath(name.replace("\\", "/")).suffix.lower() in {".ico", ".png"}
        candidate = data.replace(b"\x00", b"") if owned and not binary_image and b"\x00" in data else data
        if owned and not binary_image and (DRIVE.search(candidate) or UNC.search(candidate)):
            raise ValueError(f"程序资源含硬编码绝对路径：{name}")
        if owned and not binary_image and SECRET.search(candidate):
            raise ValueError(f"程序资源疑似含凭据：{name}")
        if data.startswith(b"PK\x03\x04"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for entry in archive.infolist():
                    counts["zip_members"] += 1
                    check(entry.filename, archive.read(entry), owned)

    for p in sorted(folder.rglob("*")):
        relative = p.relative_to(folder).as_posix()
        member_name(relative)
        if relative.split("/",1)[0] not in {"_internal","Literature-Screen.exe","使用说明.txt"}:
            raise ValueError(f"绿色目录含未登记的顶层文件：{relative}")
        if not p.is_file():
            continue
        data = p.read_bytes()
        asset = relative.removeprefix("_internal/")
        owned = asset.startswith(("literature_screen/", "tools/"))
        if owned and asset not in ASSETS and asset != CHANNEL_ASSET:
            raise ValueError(f"程序资源不在分发清单：{relative}")
        check(relative, data, owned or relative == "使用说明.txt")
        counts["files"] += 1
        manifest[relative] = hashlib.sha256(data).hexdigest()
    missing = {"_internal/" + asset for asset in ASSETS} - manifest.keys()
    if missing or "_internal/pypdfium2_raw/pdfium.dll" not in manifest or "使用说明.txt" not in manifest:
        raise ValueError(f"分发资源不全：{sorted(missing)} / PDFium")

    exe = folder/"Literature-Screen.exe"
    pe = exe.read_bytes()
    offset = struct.unpack_from("<I", pe, 0x3c)[0]
    if pe[offset:offset+4] != b"PE\0\0" or struct.unpack_from("<H",pe,offset+24+68)[0] != 2:
        raise ValueError("可执行文件未使用 Windows GUI 子系统。")
    frozen = CArchiveReader(str(exe))
    for name, entry in frozen.toc.items():
        member_name(name)
        if entry[-1] == "z":
            pyz = frozen.open_embedded_archive(name)
            for module in pyz.toc:
                data = pyz.extract(module, raw=True)
                if data:
                    check(module, data, module.startswith(("literature_screen.", "deepseek_screening.")))
                counts["frozen_modules"] += 1
        else:
            check(name, frozen.extract(name))
    return counts, manifest


def verify_archive(archive, folder, manifest):
    with zipfile.ZipFile(archive) as reader:
        actual = {}
        for entry in reader.infolist():
            name = entry.filename.replace("\\", "/")
            member_name(name)
            if not name.startswith(folder.name + "/"):
                raise ValueError("绿色压缩包根目录不正确。")
            if entry.is_dir():
                continue
            relative = name.split("/", 1)[1]
            if relative in actual:
                raise ValueError(f"绿色压缩包成员重复：{relative}")
            with reader.open(entry) as stream:
                actual[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != manifest:
            raise ValueError("绿色压缩包解压内容与已审计目录不一致。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--zip", type=Path)
    parser.add_argument("--build-root", type=Path, action="append", default=[])
    args = parser.parse_args()
    counts, manifest = audit(args.folder, args.build_root)
    if args.zip:
        verify_archive(args.zip, args.folder, manifest)
    print(json.dumps({**counts, "gui_subsystem":True, "verified_zip":bool(args.zip)}, ensure_ascii=False))
