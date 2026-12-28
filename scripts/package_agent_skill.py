"""Build the portable Agensi skill archive from an explicit text-file allowlist."""

import argparse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "pr-review-agent"
FILES = (
    "LICENSE",
    "SKILL.md",
    "references/review-policy.md",
    "scripts/review.py",
    "templates/review-report.md",
)


def package(output: Path) -> Path:
    files = {}
    for name in FILES:
        path = SKILL / name
        if any(p.is_symlink() for p in (path, *path.parents) if p == SKILL or SKILL in p.parents):
            raise ValueError(f"Symbolic links are not permitted: {name}")
        if not path.is_file():
            raise ValueError(f"Missing package file: {name}")
        data = path.read_bytes()
        data.decode("utf-8")
        if name.endswith(".py") and len(data) >= 20_000:
            raise ValueError(f"Script exceeds marketplace guideline: {name}")
        files[name] = data
    manifest = files["SKILL.md"].decode()
    if not manifest.startswith("---\nname: pr-review-agent\ndescription:"):
        raise ValueError("Invalid skill frontmatter")
    if sum(map(len, files.values())) > 5_000_000:
        raise ValueError("Package exceeds text upload limit")
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "pr-review-agent-skill.zip")
    print(package(parser.parse_args().output))
