"""Install into an isolated directory. Also runs from the source zip using stdlib only."""

import hashlib
import os
import platform
import shutil
import subprocess
import tarfile
import urllib.request
import venv
from pathlib import Path

CLI = "3.225.1"
AWS = "7.20.0"
SDK_ARCHIVE = f"sdk/pulumi-v{CLI}-linux-x64.tar.gz"
AWS_ARCHIVE = f"plugins/pulumi-resource-aws-v{AWS}-linux-amd64.tar.gz"
DIGESTS = {
    SDK_ARCHIVE: "637cda64b914604455bed4b3374ee43997e2bbfa6ec7ac3cc49e68335992ab79",
    AWS_ARCHIVE: "0a01eda57861ae7fcf4c07228f7629954ff88fa7b0c9232deb92b230c8c2ace2",
}


def archive(name, cache):
    path = cache / Path(name).name
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".part")
        url = "https://get.pulumi.com/releases/" + name
        with urllib.request.urlopen(url, timeout=120) as src, temp.open("wb") as dest:
            shutil.copyfileobj(src, dest)
        temp.replace(path)
    with path.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != DIGESTS[name]:
            raise ValueError(f"SHA256 mismatch for {path.name}, discard cached archive")
    return path


def install():
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise RuntimeError("The pinned engine downloads are for Linux x86_64")
    root = Path(__file__).resolve().parent
    runtime = root / ".runtime"
    cache = Path(os.environ.get("OPENCI_DOWNLOAD_CACHE", runtime / "downloads"))
    (wheel,) = root.glob("openci_pulumi-*.whl")
    venv.create(runtime, with_pip=True)
    bin_dir = runtime / "bin"
    subprocess.run(
        [
            bin_dir / "python",
            "-m",
            "pip",
            "--disable-pip-version-check",
            "install",
            "-q",
            "--only-binary=:all:",
            "--no-compile",
            "-r",
            root / "requirements.txt",
            wheel,
        ],
        check=True,
    )
    with tarfile.open(archive(SDK_ARCHIVE, cache)) as sdk:
        for name in ("pulumi", "pulumi-language-python", "pulumi-language-python-exec"):
            path = bin_dir / name
            with sdk.extractfile("pulumi/" + name) as src, path.open("wb") as dest:
                shutil.copyfileobj(src, dest)
            path.chmod(0o755)
    subprocess.run(
        [
            bin_dir / "pulumi",
            "plugin",
            "install",
            "resource",
            "aws",
            AWS,
            "--file",
            archive(AWS_ARCHIVE, cache),
        ],
        env=dict(os.environ, PULUMI_HOME=str(runtime / "home"), PULUMI_SKIP_UPDATE_CHECK="true"),
        check=True,
    )


if __name__ == "__main__":
    install()
