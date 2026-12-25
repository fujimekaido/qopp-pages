"""Static files allowed on qopp.ru, from a single Git checkout at the working directory."""

import re
import stat
import subprocess
from functools import lru_cache
from pathlib import Path


_EXACT = {
    "apple-touch-icon.png", "favicon-32.png", "favicon.ico", "icon-192.png",
    "robots.txt", "sitemap.xml", "sw.js", "assets/fonts/LICENSE.txt",
    "guides/index.html", "guides/heatsink/index.html",
    "assets/qled/qled-20261224.pdf", "assets/qled/qled-20261225.pdf",
}
_ASSETS = {"jpg", "jpeg", "webp", "png", "mp4", "woff2", "svg", "ico", "css", "js"}
_WORD = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")


def validate_path(name: str) -> str:
    """Reject ambiguous names rather than normalizing FTPS or HTTP paths."""
    if not isinstance(name, str) or not name or len(name) > 255:
        raise ValueError("Invalid production path")
    if name in _EXACT:
        return name
    *folders, filename = name.split("/")
    stem, _, suffix = filename.partition(".")
    # One extension only: Apache may interpret any extension in a multi-suffix name.
    if all(_WORD.fullmatch(part) for part in [*folders, stem]):
        if not folders and suffix == "html":
            return name
        if folders and folders[0] == "assets" and suffix in _ASSETS:
            return name
    raise ValueError("Only plain HTML, approved static assets and site metadata can be deployed")


@lru_cache(maxsize=1)
def _tracked(root: Path) -> frozenset[bytes]:
    # Take one index snapshot per checkout. Match the bytes even on case-insensitive systems.
    listing = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=root)
    names = set()
    for entry in listing.split(b"\0"):
        if entry:
            header, name = entry.split(b"\t", 1)
            mode, _, stage = header.split()
            if mode in (b"100644", b"100755") and stage == b"0":
                names.add(name)
    return frozenset(names)


def _replace_once(text: str, old: str, new: str, name: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"{name}: unexpected GitHub Pages markup, review hosting conversion")
    return text.replace(old, new)


# Restrict conversion to the exact known Pages guard. Never guess where the JS block ends.
_PAGES_FORM = """    const githubPages=location.hostname==='fujimekaido.github.io';
    if(!githubPages){
      try{
        const r=await fetch('send.php',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
          who:WHO[st.who],detail:st.detail,cats:st.cats.join(', '),company:st.who==='blog'?'':st.company,city:st.city,inn:st.inn,
          name:st.name,email:st.email,phone:st.phone,ok:st.ok,site:$('wz-site').value,ms:Date.now()-T0,page:location.pathname})});
        ok=r.ok&&(await r.json()).ok===true;
      }catch(e){}
    }"""
_HOST_FORM = "\n".join(line[2:] for line in _PAGES_FORM.splitlines()[2:-1])
_PAGES_MESSAGE = "githubPages?'Отправьте заявку по почте':'Не получилось отправить с сайта'"


def _convert(name: str, data: bytes) -> bytes:
    if name == "404.html":
        text = _replace_once(data.decode("utf-8"), '<base href="/qopp-pages/">', '<base href="/">', name)
        if len(re.findall(r"<base\b", text, re.I)) != 1 or "/qopp-pages/" in text:
            raise ValueError("404.html: unexpected base URL")
    elif name == "partners.html":
        text = _replace_once(data.decode("utf-8"), _PAGES_FORM, _HOST_FORM, name)
        text = _replace_once(text, _PAGES_MESSAGE, "'Не получилось отправить с сайта'", name)
        if "githubPages" in text or "fujimekaido.github.io" in text:
            raise ValueError("partners.html: unexpected Pages-only logic")
    else:
        return data
    return text.encode("utf-8")


def load_file(name: str) -> bytes:
    """Return production bytes without modifying the checkout or following links."""
    validate_path(name)
    path = Path.cwd()
    if name.encode("ascii") not in _tracked(path):
        raise ValueError(f"{name}: not a tracked regular file with this exact case")
    parts = name.split("/")
    for i, part in enumerate(parts):
        path /= part
        info = path.lstat()
        kind = stat.S_ISREG if i == len(parts) - 1 else stat.S_ISDIR
        if not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"{name}: invalid file type or linked path")
    return _convert(name, path.read_bytes())
