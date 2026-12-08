"""Optional PhotoRec launcher for a regular image, never for a live device."""
import shutil
import stat
import subprocess

from .core import RESERVE
from .evidence import Evidence, require


def carve(image, output, partition):
    tool=shutil.which('photorec')
    require(tool, 'carve requires PhotoRec on PATH (the TestDisk package)')
    require(stat.S_ISREG(image.lstat().st_mode), 'carve accepts only a regular image file, not a raw device or symlink')
    image=image.resolve(strict=True)
    require(not str(image).endswith(('.e01','.E01')), 'use a regular raw/flat image, not an EWF container')
    out=output.parent.resolve(strict=True)/output.name
    require(shutil.disk_usage(out.parent).free>=RESERVE, 'not enough free storage to start carving')
    command=['partition_none'] if partition is None else [str(partition)]
    command += ['fileopt','everything','disable','mov','enable','wholespace','search']
    out.mkdir(mode=0o700)
    subprocess.run([tool, '/d', str(out/'recup_dir'), '/cmd', str(image), ','.join(command)],cwd=out,check=True)
    try:
        Evidence(out)
    except (ValueError,OSError) as exc:
        raise ValueError(f'PhotoRec did not leave usable DFXML; inspect the carve output or use an existing PhotoRec run ({exc})') from exc
