import json
from email.parser import BytesParser
from importlib.metadata import distribution
from pathlib import Path
import tarfile
import zipfile
import LockFileSemaphore


def test_installed():
    dist = distribution("LockFileSemaphore")
    manifest = Path(__file__).resolve().parents[1] / ".release-please-manifest.json"
    expected_version = json.loads(manifest.read_text(encoding="utf-8"))["."]
    assert dist.version == expected_version
    assert not dist.requires
    assert Path(LockFileSemaphore.__file__).resolve() == Path(dist.locate_file("LockFileSemaphore/__init__.py")).resolve()


def test_archives():
    root = Path(__file__).resolve().parents[1]
    wheel, = (root / "dist").glob("*.whl")
    source, = (root / "dist").glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as w, tarfile.open(source) as s:
        source_files = [m.name.split("/", 1)[1] for m in s if m.isfile()]
        for files in (w.namelist(), source_files):
            assert any(n.endswith("LICENSE") for n in files)
            assert not any(n.startswith(("ci/", ".github/")) for n in files)
            assert not any("__pycache__" in n or ".pytest_cache" in n for n in files)
        assert not any("tests" in n.split("/") for n in w.namelist())
        expected = {p.relative_to(root).as_posix() for p in (root / "tests").rglob("*.py")}
        assert {n for n in source_files if n.startswith("tests/")} == expected
        wheel_metadata = w.read(next(n for n in w.namelist() if n.endswith(".dist-info/METADATA")))
        source_metadata = s.extractfile(source.name[:-7] + "/PKG-INFO").read()
        for metadata in (wheel_metadata, source_metadata):
            headers = BytesParser().parsebytes(metadata)
            assert headers["License-Expression"] == "MIT"
            assert not headers.get_all("Requires-Dist")
        for f in ["core.py", "__init__.py"]:
            name = "LockFileSemaphore/" + f
            assert w.read(name) == s.extractfile(source.name[:-7] + "/" + name).read() == (root/name).read_bytes()
