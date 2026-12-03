"""Package the panel project and its Ray build as a Smart Life release ZIP."""

import argparse
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


PROJECT_FILES = (
    ".editorconfig",
    ".eslintignore",
    ".eslintrc.js",
    ".gitignore",
    ".npmrc",
    ".prettierrc.js",
    "LICENSE",
    "README.md",
    "package-lock.json",
    "package.json",
    "project.tuya.json",
    "ray.config.ts",
    "tsconfig.check.json",
    "tsconfig.json",
    "typings/index.d.ts",
    "typings/sdm.d.ts",
)
PROJECT_DIRECTORIES = ("src", "tests", "dist/tuya")
BUILD_HASH = "dist/tuya/.buildHash"
BUILD_TIME_FORMAT = "%Y-%m-%d %H:%M:%S:%f"


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel-dir", type=Path, default=root / "panel")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--build-time", required=True, help="Ray build time as YYYY-MM-DD HH:MM:SS:mmm")
    args = parser.parse_args()

    try:
        build_time = datetime.strptime(args.build_time, BUILD_TIME_FORMAT)
    except ValueError:
        parser.error("--build-time must use YYYY-MM-DD HH:MM:SS:mmm")
    if build_time.strftime(BUILD_TIME_FORMAT)[:-3] != args.build_time or build_time.year < 1980:
        parser.error("--build-time must use YYYY-MM-DD HH:MM:SS:mmm and be in 1980 or later")

    panel = args.panel_dir.resolve()
    output = args.output.resolve()
    if output.is_relative_to(panel):
        parser.error("--output must be outside the panel directory")

    files = {name: (panel / name).read_bytes() for name in PROJECT_FILES}
    for name in PROJECT_DIRECTORIES:
        directory = panel / name
        if not directory.is_dir():
            parser.error(f"missing panel directory: {directory}")
        for path in directory.rglob("*"):
            if path.is_file():
                files[path.relative_to(panel).as_posix()] = path.read_bytes()

    if BUILD_HASH not in files:
        parser.error("missing Ray build metadata: run npm run build first")
    ray_version = files[BUILD_HASH].split(b"\n", 1)[0]
    files[BUILD_HASH] = ray_version + b"\n" + args.build_time.encode("ascii")
    archive_date = (build_time.year, build_time.month, build_time.day, 0, 0, 0)

    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w") as archive:
        for name, content in sorted(files.items()):
            entry = ZipInfo(name, archive_date)
            entry.create_system = 0
            entry.external_attr = 0o600 << 16
            archive.writestr(entry, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    print(output)


if __name__ == "__main__":
    main()
