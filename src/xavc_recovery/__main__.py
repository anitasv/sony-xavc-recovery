"""Command-line entry point for the standalone recovery toolkit."""
import argparse
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET

from . import __version__
from .acquire import acquire, capture_runs, new_output
from .carve import carve
from .core import load_plan, make_plan, recover, write_json
from .evidence import Evidence, require


def positive(value):
    n=int(value)
    if n<=0:
        raise argparse.ArgumentTypeError('expected a positive integer')
    return n


def args_for(argv):
    main=argparse.ArgumentParser(prog='xavc-recover',description='Recover Sony XAVC recordings using PhotoRec DFXML and independently verified sample boundaries.')
    main.add_argument('--version',action='version',version=__version__)
    commands=main.add_subparsers(dest='cmd',required=True)
    scanner=commands.add_parser('carve',help='optionally launch PhotoRec on a regular flat image')
    scanner.add_argument('--image',type=Path,required=True)
    scanner.add_argument('--output',type=Path,required=True,help='new PhotoRec output directory')
    scanner.add_argument('--partition',type=positive,help='PhotoRec partition number; omit for an unpartitioned image')
    definitions={'plan':'inventory, verify the physical model and list missing sectors',
                 'recover':'reconstruct and verify playable recordings',
                 'acquire':'read targeted sectors from a regular image or confirmed write-blocked device'}
    for name,help_text in definitions.items():
        p=commands.add_parser(name,help=help_text)
        p.add_argument('source',type=Path,help='directory with PhotoRec report.xml and recup_dir.*')
        p.add_argument('--output',required=True,type=Path,help='new output directory; its parent must exist')
        if name in ('recover','plan'):
            p.add_argument('--skip-stills',action='store_true',help='skip scanning HEIF-labeled carves (faster, potentially loses anchors)')
        if name=='recover':
            p.add_argument('--plan',type=Path,help='reuse an existing plan.json instead of rescanning')
            p.add_argument('--capture',type=Path,action='append',default=[],help='additional extent directory from acquire; repeatable')
            p.add_argument('--limit',type=positive,help='maximum supported indexes to attempt, sorted by ID')
            p.add_argument('--no-excerpts',action='store_true',help='export only complete candidates')
            p.add_argument('--no-thumbnails',action='store_true',help='sample luma without writing review JPEGs')
        if name=='acquire':
            p.add_argument('--plan',type=Path,required=True,help='plan.json produced from the same PhotoRec report')
            src=p.add_mutually_exclusive_group(required=True)
            src.add_argument('--image',type=Path,help='regular whole-device image (not a partition image)')
            src.add_argument('--device',help='unmounted macOS whole raw device, selected by the operator')
            p.add_argument('--confirm-write-blocked',action='store_true',help='operator attests to hardware write blocking (required for --device)')
            p.add_argument('--clip',type=positive,action='append',default=[],help='limit to one clip ID; repeatable')
            p.add_argument('--max-bytes',type=positive,default=1<<30,help='hard total acquisition cap in bytes (default 1 GiB)')
    return main.parse_args(argv)


def main(argv=None):
    a=args_for(argv)
    try:
        if a.cmd=='carve':
            carve(a.image,a.output,a.partition)
            print('PhotoRec completed; use the carve output directory as SOURCE for plan.')
            return 0
        source=Evidence(a.source)
        if a.cmd=='acquire':
            p=load_plan(a.plan,source)
            count,total,errors=acquire(source,p,a.output,a.image,a.device,a.confirm_write_blocked,set(a.clip),a.max_bytes)
            print(f'Acquired {count} ranges ({total:,} bytes); {len(errors)} range errors. See capture.json in the output directory.')
            return int(bool(errors))
        out=new_output(a.output,source)
        if a.cmd=='recover':
            require(all(shutil.which(x) for x in ('ffmpeg','ffprobe')),'recover requires FFmpeg and FFprobe on PATH')
            p=load_plan(a.plan,source) if a.plan else make_plan(source,a.skip_stills)
            captures=capture_runs(a.capture,source)
        else:
            p=make_plan(source,a.skip_stills)
        out.mkdir(mode=0o700)
        write_json(out/'plan.json',p)
        if a.cmd=='plan':
            m=sum(clip['anchor_verified'] for clip in p['clips']); missing=sum(b-a for c in p['clips'] for a,b in c['missing'])
            print(f'Indexed {len(p["clips"])} supported recordings; {m} have verified layout anchors; {missing:,} bytes of planned gaps.')
            if not m:
                print('No independent layout anchor: targeted acquisition is disabled for this plan.')
        else:
            results=recover(source,p,out,captures,a.limit,a.no_excerpts,not a.no_thumbnails)
            print(', '.join(f'{k}: {v}' for k,v in sorted(results.items())))
        return 0
    except (OSError,ValueError,KeyError,IndexError,TypeError,ET.ParseError,struct.error,subprocess.CalledProcessError) as exc:
        print(f'xavc-recover: {exc}',file=sys.stderr)
        return 2


if __name__=='__main__':
    sys.exit(main())
