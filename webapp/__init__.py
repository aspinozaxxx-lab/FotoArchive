"""Private LAN access. Optional dependencies stay outside the desktop bundle."""
import os
from pathlib import Path
import sys

CONFIG = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FotoArchive" / "web"
packages = Path(os.environ.get("FOTOARCHIVE_DATA", r"D:\FotoArchiveData")) / "web-packages"
if packages.is_dir():
    sys.path.insert(0,str(packages))
