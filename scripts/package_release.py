"""Package only redistributable program inputs, never workspace data."""

import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

if __package__:
    from .restore_runtime import require_runtime
else:
    from restore_runtime import require_runtime

BASE = Path(__file__).resolve().parents[1]
ROOT_FILES = (
    "README.md",
    "使用指南.md",
    "THIRD_PARTY_NOTICES.md",
    "docs/task-plan.png",
    "docs/quality-release.png",
    ".gitattributes",
    "offline/SOURCES.txt",
    "offline/manifest.json",
    "offline/runtime-files.json",
    "backend/assets/manifest.json",
    "backend/assets/YuNet-LICENSE.txt",
    "backend/assets/rapidocr/PaddleOCR-LICENSE",
    "backend/assets/plate/LICENSE",
    "backend/assets/plate/NOTICE.txt",
    "验收记录.md",
    "启动.ps1",
    "requirements.txt",
    "requirements-dev.txt",
    ".gitignore",
    "start.cmd",
    "start.py",
    "start-conda.ps1",
    "start-portable.cmd",
    "environment.yml",
    "model-providers.json",
)
SOURCE_PATTERNS = (
    "backend/**/*.py",
    "backend/skills/*/SKILL.md",
    "frontend/**/*.html",
    "frontend/**/*.js",
    "frontend/**/*.css",
    "frontend/**/*.svg",
    "scripts/**/*.py",
    "tests/**/*.py",
)
SAMPLES = (
    "contact-card.png",
    "contacts.csv",
    "contacts.json",
    "contacts.txt",
    "quality-release.json",
    "service-brief.pptx",
    "service-clip.mp4",
    "service-contacts.xlsx",
    "service-record.docx",
    "service-record.pdf",
)


def main():
    out = BASE / "发布"
    out.mkdir(exist_ok=True)
    name = out / "AI-data-agent-2.3.0-windows-x64.zip"
    temp = name.with_suffix(".tmp")
    files = {BASE / f for f in ROOT_FILES}
    files.update(BASE / "fixtures" / n for n in SAMPLES)
    files.update(BASE / n for n in require_runtime())
    for pattern in SOURCE_PATTERNS:
        files.update(p for p in BASE.glob(pattern) if p.is_file())
    with ZipFile(temp, "w", ZIP_DEFLATED) as z:
        for p in sorted(files):
            if not p.resolve().is_relative_to(BASE) or any(
                part in {".local", ".git", "__pycache__"} for part in p.relative_to(BASE).parts
            ):
                raise ValueError(f"不能打包工作区或外部文件 {p}")
            z.write(p, p.relative_to(BASE))
    with ZipFile(temp) as z:
        if z.testzip() is not None:
            raise RuntimeError("发行包完整性验证失败")
    temp.replace(name)
    with name.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    name.with_suffix(".zip.sha256").write_text(
        f"{digest}  {name.name}\n", encoding="ascii", newline="\n"
    )
    print(name, name.stat().st_size, "bytes", digest)


if __name__ == "__main__":
    main()
