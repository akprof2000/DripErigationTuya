"""Build the Yandex Cloud Functions deployment ZIP."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


FILES = (
    "index.py",
    "mapping.py",
    "dialog.py",
    "voice_control.py",
    "tuya_api.py",
    "direct.py",
    "direct_store.py",
    "requirements.txt",
)


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    source = root / "alice"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=root / "firmware" / "dist" / "drip-alice-direct.zip",
                        help="Deployment ZIP path (default: firmware/dist/drip-alice-direct.zip)")
    output = parser.parse_args().output
    files = [(name, (source / name).read_bytes()) for name in FILES]
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in files:
            item = ZipInfo(name)  # Fixed timestamp and permissions on every host.
            item.create_system = 3
            item.external_attr = 0o100644 << 16
            archive.writestr(item, content.replace(b"\r\n", b"\n"), compress_type=ZIP_DEFLATED)
    print(output)


if __name__ == "__main__":
    main()
