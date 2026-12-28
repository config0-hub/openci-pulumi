"""Build the Lambda bundle from the same wheel and source as standalone jobs."""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

# OpenCI-TF 9e128b2 docker/Dockerfile, same release as the engine.
SOPS = "5488e32bc471de7982ad895dd054bbab3ab91c417a118426134551e9626e4e85"
URL = "https://github.com/getsops/sops/releases/download/v3.9.4/sops-v3.9.4.linux.amd64"


def build(root):
    binary = os.environ.get("SOPS_BIN") or shutil.which("sops")
    if not binary:
        binary = Path(".local/downloads/sops-3.9.4")
        if not binary.exists():
            binary.parent.mkdir(exist_ok=True, parents=True)
            urllib.request.urlretrieve(URL, binary)
    sops = root / "sops"
    shutil.copyfile(binary, sops)
    if hashlib.sha256(sops.read_bytes()).hexdigest() != SOPS:
        raise ValueError("Expected SOPS 3.9.4 linux.amd64. Set SOPS_BIN.")
    sops.chmod(0o755)
    (wheel,) = Path("dist").glob("openci_pulumi-*.whl")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-q",
            "-c",
            "src/openci_pulumi/requirements.txt",
            "--target",
            root,
            "--no-compile",
            "--only-binary=:all:",
            "--platform",
            "manylinux2014_x86_64",
            "--implementation",
            "cp",
            "--python-version",
            "3.13",
            wheel,
        ],
        check=True,
    )
    shutil.copyfile("dist/source.zip", root / "source.zip")
    with ZipFile("dist/hosted.zip", "w", ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(root))


with tempfile.TemporaryDirectory() as folder:
    build(Path(folder))
