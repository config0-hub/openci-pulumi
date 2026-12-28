"""Produce the unsealed srcfile input from one built wheel, never the working tree."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

dist = Path("dist")
(wheel,) = dist.glob("openci_pulumi-*.whl")
with ZipFile(wheel) as package, ZipFile(dist / "source.zip", "w", ZIP_DEFLATED) as source:
    source.write(wheel, wheel.name)
    for name in ("bootstrap.py", "requirements.txt", "run.sh", "sqs/Pulumi.yaml", "sqs/__main__.py"):
        source.writestr(name, package.read("openci_pulumi/" + name))

# Config0 loads each workflow as a single file. Generate self-contained assets without
# making Jiffy install this wheel on its authoring host.
examples = Path("examples/config0")
group = "execgroups/_config0_configs/openci-pulumi"
action = "30-exec_codebuild.yaml"
common = (examples / "common.py").read_text()
with (
    ZipFile(dist / "config0-assets.zip", "w", ZIP_DEFLATED) as assets,
    ZipFile(dist / "source.zip") as source,
):
    assets.write(examples / action, f"{group}/_actions/{action}")
    for name in source.namelist():
        assets.writestr(f"{group}/_chrootfiles/var/tmp/openci-pulumi/{name}", source.read(name))
    for name in ("pulumi_sqs", "pulumi_sqs_destroy"):
        script = common + "\n\n" + (examples / f"{name}.py").read_text()
        assets.writestr(f"workflows/_config0_configs/{name}/_files/run.py", script)
