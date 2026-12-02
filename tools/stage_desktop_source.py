"""Export a reviewed desktop source tree into a new, empty directory."""
import argparse
import hashlib
import json
import re
from pathlib import Path

from audit_desktop_release import SECRET, host_patterns, member_name


ROOT = Path(__file__).resolve().parents[1]
FILES = {
    ".gitignore", ".env.example", "pyproject.toml",
    "requirements.txt", "requirements.lock.txt", "requirements-desktop.lock.txt",
    "config/api_config.example.yaml", "config/body_matching.yaml", "config/model_schema.json",
    "config/price_snapshot.json", "config/report_schema.json", "config/risk_rules.yaml", "config/screening_rules.yaml",
    "prompts/screening_prompt.md",
    "src/literature_screen/providers.json",
    "src/literature_screen/resources/handoff-v1.schema.json", "src/literature_screen/resources/body-clue-rules.json",
    "src/literature_screen/resources/app-icon.ico", "src/literature_screen/resources/lung-rct-v1.yaml",
    "src/literature_screen/resources/multi-rct-v1.yaml", "src/literature_screen/resources/config/body_matching.yaml",
    "src/literature_screen/ui/app-icon.png", "tests/conftest.py",
    "tools/audit_desktop_release.py", "tools/build_desktop_release.ps1", "tools/create_desktop_venv.py",
    "tools/installer.iss", "tools/local_attachment_ocr.ps1", "tools/scansci_supplementary_worker.py",
    "tools/stage_desktop_source.py",
    "docs/Windows绿色版使用说明.txt", "docs/Windows客户端发布.md", "docs/user-guide.md", "docs/faq.md",
}
GUIDE_IMAGES = (
    "ai-batch", "attachment-choice", "body-check", "delivery", "delivery-package", "delivery-target",
    "exclude-reasons", "intake", "list-preview", "onboarding", "project-create", "rule-diff", "rules",
    "screening", "settings", "supplement-files", "supplements", "update", "update-release", "update-source",
)
CODE = {".py", ".html", ".js", ".css"}
TEST_CODE = {".py", ".ps1", ".cjs"}
PROFILE_PATH = re.compile(rb"(?i)[a-z]:[\\/]+(?:users|documents and settings)[\\/]+")
PROJECT_ID = re.compile(rb"\bprj_[a-f0-9]{16}\b")


def selected_files(root):
    files = {Path(p): Path(p) for p in FILES}
    release_readme = Path("README.github.md")
    files[Path("README.md")] = release_readme if (root / release_readme).is_file() else Path("README.md")
    for name in GUIDE_IMAGES:
        image = Path("docs/guide-images") / f"{name}.png"
        files[image] = image
    for folder, suffixes in (
        ("src/literature_screen", CODE),
        ("src/deepseek_screening", CODE),
        ("tests/desktop", TEST_CODE),
        ("docs/desktop_redesign/prototype", {".css"}),
    ):
        for path in (root / folder).rglob("*"):
            if path.is_file() and path.suffix in suffixes:
                relative = path.relative_to(root)
                files[relative] = relative
    return files


def stage(root, destination):
    if destination.exists() or destination.is_relative_to(root / "src"):
        raise ValueError("请选择尚未存在的独立源码暂存目录。")
    host = host_patterns()
    payload = {}
    for target, relative in sorted(selected_files(root).items()):
        if target.as_posix() != ".env.example":
            member_name(target.as_posix())
        source = root / relative
        if not source.is_file() or source.resolve() != source:
            raise ValueError(f"发布文件缺失或使用了链接：{relative}")
        data = source.read_bytes()
        if target.suffix not in {".ico", ".png"}:
            content = data.decode("utf-8-sig").encode("utf-8")
            if (SECRET.search(content) or PROFILE_PATH.search(content) or PROJECT_ID.search(content)
                    or any(pattern in content.lower() for pattern in host)):
                raise ValueError(f"源码成员疑似含本机身份、路径或凭据：{relative}")
        payload[target] = data

    destination.mkdir(parents=True)
    for target, data in payload.items():
        output = destination / target
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(data)
    return {p.as_posix(): hashlib.sha256(data).hexdigest() for p, data in payload.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--inventory", type=Path)
    args = parser.parse_args()
    destination = args.destination.resolve()
    inventory = args.inventory.resolve() if args.inventory else None
    if inventory and (inventory.exists() or inventory.is_relative_to(destination)):
        parser.error("审计清单须写到新的文件，且位于待发布源码目录之外。")
    try:
        manifest = stage(ROOT, destination)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    if inventory:
        inventory.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Staged {len(manifest)} audited source files.")
