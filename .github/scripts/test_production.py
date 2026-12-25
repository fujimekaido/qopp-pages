"""Offline tests for the qopp.ru release workflow. Run at the checkout root."""
import io
import os
import secrets
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hosting_files
import production as prod


class MemoryFTP:
    def __init__(self):
        self.files = {"buy.html": b"original", "index.html": b"home",
                      "catalog.html": b"catalog", "robots.txt": b"robots"}
        self.dirs = {"assets"}
        self.writes = []

    def nlst(self, directory):
        return [name for name in self.dirs | self.files.keys()
                if Path(name).parent.as_posix() == directory]

    def retrbinary(self, command, write, blocksize):
        name = command.removeprefix("RETR ")
        if name not in self.files:
            raise prod.error_perm("550 Missing")
        write(self.files[name])

    def storbinary(self, command, stream, blocksize):
        name = command.removeprefix("STOR ")
        self.writes.append(name)
        self.files[name] = stream.read()

    def rename(self, source, target):
        self.writes.append(target)
        self.files[target] = self.files.pop(source)

    def delete(self, name):
        self.writes.append(name)
        del self.files[name]

    def mkd(self, name):
        self.writes.append(name)
        self.dirs.add(name)

    def connect(self, *args):
        pass

    login = auth = prot_p = cwd = close = connect


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snapshot = self.root / "qopp-backup.bin"
        self.ftp = MemoryFTP()
        self.original = self.ftp.files.copy()
        self.env = {
            **{k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ},
            "RUNNER_TEMP": tmp.name,
            "GITHUB_OUTPUT": str(self.root / "output"), "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": "fujimekaido/qopp-pages", "FILES": "buy.html",
            "PRODUCTION_FTPS_USER": "test_qopp_prod", "PRODUCTION_FTPS_PASSWORD": "fake",
            "PRODUCTION_BACKUP_KEY": secrets.token_hex(32),
        }
        mocks = patch.multiple(prod, os=SimpleNamespace(environ=self.env),
                               FTP_TLS=lambda **_: self.ftp, public_file=self.ftp.files.get,
                               time=SimpleNamespace(sleep=lambda _: None))
        mocks.start()
        self.addCleanup(mocks.stop)

    def invoke(self, action, step="prepare", confirmation=""):
        self.env.update(OPERATION=action, CONFIRMATION=confirmation)
        with redirect_stdout(io.StringIO()) as log:
            prod.main(step)
        return log.getvalue()

    def check(self, action="check"):
        code = self.invoke(action).strip().split()[-1]
        self.assertRegex(code, r"^qopp\.ru/[0-9a-f]{24}$")
        return code

    def test_check_and_wrong_approvals_do_not_write(self):
        code = self.check()
        for invalid in ("", "qopp.ru/" + "0" * 24):
            with self.assertRaises(ValueError):
                self.invoke("publish", confirmation=invalid)
        self.env["GITHUB_SHA"] = "b" * 40
        with self.assertRaises(ValueError):
            self.invoke("publish", confirmation=code)
        with self.assertRaises(ValueError):
            self.invoke("check", "apply")
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(self.ftp.writes, [])

    def test_publish_and_explicit_rollback(self):
        self.env["FILES"] = "buy.html, assets/logo-mark.png"
        code = self.check()
        self.invoke("publish", confirmation=code)
        self.assertEqual(self.ftp.writes, [])
        self.assertEqual(prod.restore_data(self.snapshot.read_bytes(), "123"), {
            name: (self.original.get(name), prod.sha(prod.load_file(name)))
            for name in prod.paths(self.env["FILES"])})
        self.invoke("publish", "apply", code)
        for name in prod.paths(self.env["FILES"]):
            self.assertEqual(self.ftp.files[name], prod.load_file(name))
        self.assertNotIn("qopp.ru/", self.invoke("check"))
        restore = self.root / "restore"
        restore.mkdir()
        self.snapshot.rename(restore / self.snapshot.name)
        self.env.update(GITHUB_RUN_ID="124", FILES="", RESTORE_RUN="123")
        undo = self.check("check-rollback")
        self.assertNotEqual(undo, code)
        self.invoke("rollback", confirmation=undo)
        self.invoke("rollback", "apply", undo)
        self.assertEqual(self.ftp.files, self.original)

    def test_tampering_and_wrong_run_are_rejected(self):
        code = self.check()
        self.invoke("publish", confirmation=code)
        data = self.snapshot.read_bytes()
        with self.assertRaises(subprocess.CalledProcessError):
            prod.restore_data(data, "124")
        self.snapshot.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke("publish", "apply", code)
        self.assertEqual(self.ftp.writes, [])

    def test_automatic_recovery_on_verification_failure(self):
        self.env["FILES"] = "buy.html,assets/logo-mark.png"
        code = self.check()
        self.invoke("publish", confirmation=code)

        def stale(name):
            return b"stale" if name == "buy.html" else self.ftp.files.get(name)

        with patch.object(prod, "public_file", stale), self.assertRaises(RuntimeError):
            self.invoke("publish", "apply", code)
        self.assertIn("buy.html", self.ftp.writes)
        self.assertIn("assets/logo-mark.png", self.ftp.writes)
        self.assertEqual(self.ftp.files, self.original)

    def test_concurrent_edit_never_overwritten(self):
        code = self.check()
        self.invoke("publish", confirmation=code)
        self.ftp.files["buy.html"] = b"another release"
        with self.assertRaises(ValueError):
            self.invoke("publish", "apply", code)
        self.assertEqual(self.ftp.writes, [])
        remote = prod.Remote(self.ftp)
        with self.assertRaises(ValueError):
            remote.replace("buy.html", b"mine", self.original["buy.html"])
        with self.assertRaises(ValueError):
            prod.plan(remote, {"buy.html": b"old"}, {"buy.html": prod.sha(b"mine")})
        self.assertEqual(self.ftp.files, {**self.original, "buy.html": b"another release"})

    def test_block_wrong_target_and_trigger(self):
        self.env["GITHUB_REF"] = "refs/heads/staging"
        with self.assertRaises(ValueError):
            self.invoke("check")
        self.env["GITHUB_REF"] = "refs/heads/main"
        self.ftp.files[".qopp-staging-target"] = b"test"
        with self.assertRaises(ValueError):
            self.invoke("check")
        self.assertEqual(self.ftp.writes, [])

    def test_retry_uses_fresh_buffers_and_rechecks_target(self):
        original_listing = self.ftp.nlst
        original_download = self.ftp.retrbinary
        original_upload = self.ftp.storbinary
        pending = {"root", "list", "read", "upload"}

        def list_once(directory):
            key = "root" if directory == "." else "list"
            if key in pending:
                pending.remove(key)
                raise TimeoutError
            return original_listing(directory)

        def read_once(command, write, blocksize):
            if command == "RETR buy.html" and "read" in pending:
                pending.remove("read")
                write(b"partial")
                raise TimeoutError
            original_download(command, write, blocksize)

        def upload_once(command, stream, blocksize):
            if "upload" in pending:
                pending.remove("upload")
                self.ftp.files[command[5:]] = stream.read(2)
                raise TimeoutError
            original_upload(command, stream, blocksize)

        with patch.multiple(self.ftp, nlst=list_once, retrbinary=read_once, storbinary=upload_once):
            with prod.connect() as remote:
                self.assertEqual(remote.listed("assets"), set())
                self.assertEqual(remote.read("buy.html"), b"original")
                remote.replace("buy.html", b"complete", b"original")
        self.assertEqual(pending, set())
        self.assertEqual(self.ftp.files["buy.html"], b"complete")
        self.assertEqual(self.ftp.writes.count("buy.html"), 1)

    def test_retry_refuses_a_changed_root(self):
        with prod.connect() as remote:
            self.ftp.files[".qopp-staging-target"] = b"wrong"
            with patch.object(self.ftp, "storbinary", side_effect=TimeoutError):
                with self.assertRaisesRegex(ValueError, "Unexpected FTP root"):
                    remote.replace("buy.html", b"new", b"original")
        self.assertEqual(self.ftp.writes, [])

    def test_qled_documentation_release(self):
        names = ["guides/index.html", "guides/heatsink/index.html",
                 "assets/qled/qled-20261225.pdf", "assets/qled/step-1-v2.webp"]
        # Backups made before this update still need to validate.
        self.assertEqual(prod.paths("assets/qled/qled-20261224.pdf"), ["assets/qled/qled-20261224.pdf"])
        for bad in ("guides/other/index.html", "guides/heatsink/other.html",
                    "assets/qled/other.pdf", "assets/qled/qled-20261224.php.pdf"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                prod.paths(bad)
        self.env["FILES"] = ",".join(names)
        code = self.check()
        self.assertEqual(self.ftp.writes, [])
        self.invoke("publish", confirmation=code)
        self.invoke("publish", "apply", code)
        for name in names:
            self.assertEqual(self.ftp.files[name], Path(name).read_bytes())

    def test_file_selection_and_hosting_conversion(self):
        for bad in ("", "/buy.html", "../buy.html", "buy.html,buy.html", "send.php",
                    ".htaccess", "wa/index.html", "assets/../file.js", "assets/a.php.jpg",
                    "assets//a.png", "assets/.hidden.jpg", "assets/a.js\r\nDELE x"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                prod.paths(bad)
        with self.assertRaises(ValueError):
            hosting_files.load_file("not-a-tracked-qopp-file.html")
        self.assertIn(b'<base href="/">', hosting_files.load_file("404.html"))
        partners = hosting_files.load_file("partners.html")
        self.assertIn(b"fetch('send.php'", partners)
        self.assertNotIn(b"githubPages", partners)
        self.assertEqual(hosting_files.load_file("buy.html"), Path("buy.html").read_bytes())


if __name__ == "__main__":
    unittest.main()
