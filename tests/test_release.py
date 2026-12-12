import json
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
        for files in (w.namelist(), s.getnames()):
            assert any(n.endswith("LICENSE") for n in files)
            assert not any("tests" in n.split("/") or "pytest" in n for n in files)
        for f in ["core.py", "__init__.py"]:
            name = "LockFileSemaphore/" + f
            assert w.read(name) == s.extractfile(source.name[:-7] + "/" + name).read() == (root/name).read_bytes()
