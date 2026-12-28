"""Check exactly what the operator uploads, including the Lambda's nested worker."""

import subprocess
import sys
import tarfile
from pathlib import Path
from zipfile import ZipFile


def test_distribution(tmp_path):
    dist = Path("dist")
    (wheel,) = dist.glob("openci_pulumi-*.whl")
    (sdist,) = dist.glob("openci_pulumi-*.tar.gz")
    with tarfile.open(sdist) as archive:
        names = {name.partition("/")[2] for name in archive.getnames()}
        for name in (
            "infra/hosted.yaml",
            "infra/demo-roles.yaml",
            "infra/registration.example.json",
            ".openci_pulumi/pipelines/demo.yaml",
            "examples/settings/Pulumi.yaml",
            "examples/messages/.openci_pulumi/config.yaml",
            "scripts/hosted.py",
        ):
            assert name in names
    for bundle in (wheel, dist / "source.zip", dist / "config0-assets.zip", dist / "hosted.zip"):
        with ZipFile(bundle) as archive:
            assert archive.testzip() is None
            names.update(archive.namelist())
            if bundle == wheel:
                assert "openci_pulumi/hosted/job.sh" in names
            elif bundle.name == "hosted.zip":
                assert sum(member.file_size for member in archive.infolist()) < 250 * 1024**2
                assert archive.getinfo("sops").external_attr >> 16 & 0o111
                assert archive.read("source.zip") == (dist / "source.zip").read_bytes()
                archive.extractall(tmp_path)
            else:
                (packaged,) = [n for n in archive.namelist() if n.endswith(".whl")]
                assert archive.read(packaged) == wheel.read_bytes()
    assert not any(
        any(
            s in name
            for s in (
                ".rexhub",
                ".runtime/",
                ".local/",
                ".env/",
                "secrets.enc.json",
                "xe_result.json",
                "__pycache__",
            )
        )
        for name in names
    )
    # Only the extracted bundle and Python standard library are visible.
    subprocess.run(
        [
            sys.executable,
            "-S",
            "-B",
            "-c",
            "from openci_pulumi.hosted import workflow, ingress; "
            "assert workflow.handler and workflow.finalize_event and ingress.handler",
        ],
        cwd=tmp_path,
        env={"AWS_EC2_METADATA_DISABLED": "true"},
        check=True,
    )
