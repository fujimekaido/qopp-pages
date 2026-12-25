"""Manual, file-scoped releases for qopp.ru. Run from the repository root."""
import hashlib
import io
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from ftplib import FTP_TLS, error_perm, error_temp
from pathlib import Path
from urllib.request import Request, urlopen

from hosting_files import load_file, validate_path


ORIGIN = "https://qopp.ru/"
SERVER = "server93.hosting.reg.ru"
WRITES = {"publish", "rollback"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def paths(value):
    names = [name.strip() for name in value.split(",")]
    require(all(names) and len(set(names)) == len(names), "Select distinct files, separated by commas")
    for name in names:
        validate_path(name)
    return sorted(names)


def public_file(name):
    validate_path(name)
    url = ORIGIN + name + "?qopp_check=" + secrets.token_hex(8)
    req = Request(url, headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"})
    with urlopen(req, timeout=30) as resp:
        require(resp.status == 200 and resp.geturl() == url, f"Unexpected response for {name}")
        return resp.read()


_TRANSIENT = (TimeoutError, ConnectionError, EOFError, error_temp)


class Remote:
    def __init__(self, ftp, reconnect=None):
        self.ftp = ftp
        self.reconnect = reconnect

    def transfer(self, operation):
        # Only for reads and a private, uniquely named temporary upload.
        # Never replay a final rename, delete, or directory creation.
        for attempt in range(4):
            try:
                return operation(self.ftp)
            except _TRANSIENT:
                if self.reconnect is None or attempt == 3:
                    raise
                print("FTPS transfer interrupted. Revalidating destination.", flush=True)
                self.ftp.close()
                self.ftp = None
                time.sleep(2 ** attempt)
                self.ftp = self.reconnect()

    def listed(self, directory):
        return {s.rstrip("/").rsplit("/", 1)[-1] for s in self.transfer(lambda ftp: ftp.nlst(directory))}

    def read(self, name):
        def download(ftp):
            data = io.BytesIO()
            ftp.retrbinary("RETR " + name, data.write, blocksize=131072)
            return data.getvalue()

        try:
            return self.transfer(download)
        except error_perm as exc:
            if self.ftp is None or not str(exc).startswith("550"):
                raise
            # 550 also means permission denied. Confirm absence before treating as new.
            directory = "."
            for part in name.split("/"):
                if part not in self.listed(directory):
                    return None
                directory = part if directory == "." else directory + "/" + part
            raise

    def replace(self, name, data, expected):
        validate_path(name)
        if data is None:  # Only undo creation recorded in an authenticated backup.
            require(self.read(name) == expected, f"Concurrent edit: {name}")
            self.ftp.delete(name)
        else:
            for parent in reversed(Path(name).parents):
                if parent == Path("."):
                    continue
                if parent.name not in self.listed(parent.parent.as_posix()):
                    self.ftp.mkd(parent.as_posix())
            tmp = Path(name).with_name(".qopp-" + secrets.token_hex(12) + ".upload").as_posix()
            try:
                self.transfer(lambda ftp: ftp.storbinary("STOR " + tmp, io.BytesIO(data), blocksize=131072))
                require(self.read(tmp) == data, f"Temporary file verification failed: {name}")
                require(self.read(name) == expected, f"Concurrent edit: {name}")
                self.ftp.rename(tmp, name)
            except Exception:
                try:
                    if self.ftp is not None:
                        self.ftp.delete(tmp)
                except Exception:
                    pass
                raise
        require(self.read(name) == data, f"FTPS verification failed: {name}")


def _open_verified():
    login = os.environ.get("PRODUCTION_FTPS_USER", "")
    password = os.environ.get("PRODUCTION_FTPS_PASSWORD", "")
    require(login.endswith("_qopp_prod") and password, "Configure the dedicated production FTPS account")
    ftp = FTP_TLS(context=ssl.create_default_context(), timeout=25)
    try:
        ftp.connect(SERVER, 21)
        ftp.auth()
        ftp.login(login, password)
        ftp.prot_p()
        ftp.cwd("/")
        remote = Remote(ftp)
        root = remote.listed(".")
        require({"index.html", "catalog.html", "robots.txt", "assets"} <= root
                and ".qopp-staging-target" not in root, "Unexpected FTP root")
        # No writes to create a marker. Confirm the FTP root matches the live domain.
        for anchor in ("robots.txt", "index.html"):
            require(remote.read(anchor) == public_file(anchor), f"Wrong target or stale HTTPS: {anchor}")
        return ftp
    except BaseException:
        ftp.close()
        raise


def _connect_verified():
    for attempt in range(4):
        try:
            return _open_verified()
        except _TRANSIENT:
            if attempt == 3:
                raise
            print("Transient error checking FTPS destination. Retrying.", flush=True)
            time.sleep(2 ** attempt)


@contextmanager
def connect():
    remote = Remote(_connect_verified(), reconnect=_connect_verified)
    try:
        yield remote
    finally:
        if remote.ftp is not None:
            remote.ftp.close()


def crypt(action, run, data):
    require(re.fullmatch(r"[1-9][0-9]*", run), "Invalid backup run ID")
    return subprocess.run(
        ["node", str(Path(__file__).with_name("backup.cjs")), action],
        env={**{k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ},
             "QOPP_BACKUP_RUN": run,
             "PRODUCTION_BACKUP_KEY": os.environ["PRODUCTION_BACKUP_KEY"]},
        input=data, stdout=subprocess.PIPE, check=True,
    ).stdout


def backup(changes, run):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        manifest = {}
        for name, (old, new) in changes.items():
            validate_path(name)
            manifest[name] = [sha(old), sha(new)]
            if old is not None:
                archive.writestr("before/" + name, old)
        archive.writestr("changes.json", json.dumps(manifest))
    return crypt("seal", run, raw.getvalue())


def restore_data(data, run):
    result = {}
    with zipfile.ZipFile(io.BytesIO(crypt("open", run, data))) as archive:
        for name, (previous, current) in json.loads(archive.read("changes.json")).items():
            validate_path(name)
            old = archive.read("before/" + name) if previous is not None else None
            require(sha(old) == previous, f"Backup mismatch: {name}")
            result[name] = old, current
    require(result, "Empty backup")
    return result


def plan(remote, targets, required):
    changes = {}
    for name in sorted(targets):
        validate_path(name)
        old, new = remote.read(name), targets[name]
        if old == new:
            print("Unchanged:", name)
            continue
        if name in required:
            require(sha(old) == required[name], f"Later edit prevents rollback: {name}")
        else:
            require(new is not None, "A release cannot delete files")
        changes[name] = old, new
        verb = "add" if old is None else "remove" if new is None else "replace"
        print(f"{verb} {name}  {sha(old) or '-'} -> {sha(new) or '-'}")
    return changes


def approval(changes, revision, source_run):
    pairs = {k: [sha(a), sha(b)] for k, (a, b) in changes.items()}
    encoded = json.dumps([ORIGIN, revision, source_run, pairs], sort_keys=True).encode()
    return "qopp.ru/" + sha(encoded)[:24]


def verify_public(name, data):
    for delay in (0, 2, 5):
        if delay:
            time.sleep(delay)
        try:
            if public_file(name) == data:
                return
        except OSError:
            pass
    raise RuntimeError(f"HTTPS verification failed: {name}")


@contextmanager
def recover_with(remote):
    # A bad public response for index.html or robots.txt must not prevent
    # restoring that same file via the already authenticated FTPS session.
    try:
        remote.ftp.voidcmd("NOOP")
    except Exception:
        with connect() as replacement:
            yield replacement
    else:
        yield remote


def apply_changes(remote, changes, reconnect=connect, verify=verify_public):
    # Publish dependencies first, entry point last. Restore in reverse order.
    touched = []
    try:
        for name in sorted(changes, key=lambda n: (not n.startswith("assets/"), n == "index.html", n)):
            old, new = changes[name]
            touched.append(name)
            remote.replace(name, new, old)
            if new is not None:
                verify(name, new)
            print("Verified:", name, flush=True)
    except Exception:
        failed = []
        with reconnect() as recovery:
            for name in reversed(touched):
                old, new = changes[name]
                try:
                    current = recovery.read(name)
                    if current != old:
                        require(current == new, f"Concurrent edit: {name}")
                        recovery.replace(name, old, new)
                        print("Restored:", name, flush=True)
                except Exception:
                    failed.append(name)
        if failed:
            raise RuntimeError("Inspect backup before recovery: " + ", ".join(failed)) from None
        raise


def main(step):
    mode = os.environ["OPERATION"]
    source_run = os.environ.get("RESTORE_RUN", "").strip()
    run = os.environ["GITHUB_RUN_ID"]
    temp = Path(os.environ["RUNNER_TEMP"])
    snapshot = temp / "qopp-backup.bin"
    require(step in {"prepare", "apply"}, "Invalid step")
    require(mode in WRITES | {"check", "check-rollback"}, "Invalid operation")
    require(os.environ["GITHUB_REF"] == "refs/heads/main"
            and os.environ["GITHUB_REPOSITORY"] == "fujimekaido/qopp-pages"
            and os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch", "Unexpected invocation")
    require(mode in WRITES or step == "prepare", "Read-only operation")
    files = os.environ.get("FILES", "").strip()
    required = {}
    if mode in {"check-rollback", "rollback"}:
        require(not files and source_run, "For recovery supply only the original run ID")
        prior = restore_data((temp / "restore/qopp-backup.bin").read_bytes(), source_run)
        targets = {k: value for k, (value, _) in prior.items()}
        required = {k: digest for k, (_, digest) in prior.items()}
    else:
        require(not source_run, "Unexpected backup input")
        targets = {name: load_file(name) for name in paths(files)}

    with connect() as remote:
        changes = plan(remote, targets, required)
        if not changes:
            require(step == "prepare", "Plan changed after backup")
            print("Already up to date. No files written.")
            return
        code = approval(changes, os.environ["GITHUB_SHA"], source_run)
        if mode not in WRITES:
            print("Read-only plan. Confirmation for these exact changes:", code)
            return
        require(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "Run a fresh check instead of rerunning a write")
        require(os.environ.get("CONFIRMATION") == code, "Missing or stale plan. Run a read-only check.")
        if step == "prepare":
            snapshot.write_bytes(backup(changes, run))
        saved = restore_data(snapshot.read_bytes(), run)
        require(saved == {k: (a, sha(b)) for k, (a, b) in changes.items()}, "Backup does not match plan")
        if step == "prepare":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write("changes=yes\n")
            return
        apply_changes(remote, changes, reconnect=lambda: recover_with(remote))


def preflight():
    """Public read and verified TLS only. No account data or FTP login."""
    for name in ("robots.txt", "index.html"):
        require(public_file(name), f"No public data for {name}")
        print("HTTPS OK:", name)
    ftp = FTP_TLS(context=ssl.create_default_context(), timeout=30)
    try:
        ftp.connect(SERVER, 21)
        ftp.auth()
        print("FTPS certificate and handshake OK")
    finally:
        ftp.close()


if __name__ == "__main__":
    if sys.argv[1] == "preflight":
        preflight()
    else:
        main(sys.argv[1])
