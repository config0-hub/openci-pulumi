"""Prime the two verified downloads before the offline tests disable outbound traffic."""

import os
from pathlib import Path

from openci_pulumi.bootstrap import DIGESTS, archive

for name in DIGESTS:
    archive(name, Path(os.environ["OPENCI_DOWNLOAD_CACHE"]))
