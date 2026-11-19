"""Publish the tracked static preview into a dedicated, restricted FTPS account."""

import argparse
from ftplib import FTP_TLS, error_perm
import hashlib
from io import BytesIO
import os
from pathlib import Path
import ssl
import subprocess


FTP_HOST = "server93.hosting.reg.ru"
TARGET_MARKER = ".qopp-staging-target"
TARGET_VALUE = b"test.qopp.ru/preview"
STATIC_ASSETS = {".avif", ".gif", ".ico", ".jpeg", ".jpg", ".mp4", ".png",
                 ".svg", ".webm", ".webp", ".woff", ".woff2", ".css", ".js"}


def preview_files():
    tracked = subprocess.check_output(["git", "ls-files", "-z"]).decode("utf-8")
    files = []
    for name in tracked.split("\0"):
        if not name:
            continue
        path = Path(name)
        if any(part.startswith(".") or "\r" in part or "\n" in part for part in path.parts):
            continue
        extension = path.suffix.lower()
        is_page = len(path.parts) == 1 and extension == ".html"
        is_icon = len(path.parts) == 1 and extension in {".png", ".ico"}
        is_asset = path.parts[0] == "assets" and extension in STATIC_ASSETS
        if is_page or is_icon or is_asset:
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"Expected a regular tracked file: {path}")
            files.append(path)
    if Path("index.html") not in files:
        raise ValueError("Missing index.html in preview files")
    return sorted(files, key=lambda p: (p == Path("index.html"), len(p.parts) == 1, p))


def read_remote(ftp, name):
    data = BytesIO()
    ftp.retrbinary(f"RETR {name}", data.write)
    return data.getvalue()


def upload_preview(ftp, files):
    ftp.cwd("/")
    try:
        marker = read_remote(ftp, TARGET_MARKER)
    except error_perm as exc:
        raise RuntimeError(f"Create {TARGET_MARKER} in the restricted FTP root before deploying") from exc
    if marker.strip() != TARGET_VALUE:
        raise RuntimeError("Unexpected FTPS directory marker. Upload stopped before writing any files.")

    created = set()
    for path in files:
        for folder in reversed(path.parents):
            if folder == Path(".") or folder in created:
                continue
            try:
                ftp.mkd(folder.as_posix())
            except error_perm:
                ftp.cwd(folder.as_posix())  # Confirm the folder exists and is accessible.
                ftp.cwd("/")
            created.add(folder)
        destination = path.as_posix()
        temporary = path.with_name(f".{path.name}.upload").as_posix()
        with path.open("rb") as body:
            ftp.storbinary(f"STOR {temporary}", body, blocksize=128 * 1024)
        ftp.rename(temporary, destination)

    published = read_remote(ftp, "index.html")
    if published != Path("index.html").read_bytes():
        raise RuntimeError("Uploaded index.html does not match the build")
    print(f"Verified index.html over FTPS (SHA-256 {hashlib.sha256(published).hexdigest()})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="List payload totals without uploading")
    args = parser.parse_args()
    files = preview_files()
    print(f"Prepared {len(files)} static files ({sum(p.stat().st_size for p in files):,} bytes)")
    if args.check:
        return

    user = os.environ.get("STAGING_FTPS_USER")
    password = os.environ.get("STAGING_FTPS_PASSWORD")
    if not user or not password:
        raise RuntimeError("Set both FTPS secrets on the qopp-staging environment")
    with FTP_TLS(context=ssl.create_default_context(), timeout=30) as ftp:
        ftp.connect(FTP_HOST, 21)
        ftp.auth()
        ftp.login(user, password)
        ftp.prot_p()
        upload_preview(ftp, files)


if __name__ == "__main__":
    main()
