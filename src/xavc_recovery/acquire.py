"""Bounded, read-only sector acquisition with independent source controls."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys

from .core import PREFIX, RESERVE, RTMD, marker_positions, movies, write_json
from .bmff import nal_info
from .evidence import View
from .evidence import digest, require

BLOCK=4<<20


def new_output(path,source):
    path=Path(path); parent=path.parent.resolve(strict=True); out=parent/path.name
    require(not os.path.lexists(out),'output already exists; use a new directory')
    rel=out.relative_to(source.root) if out.is_relative_to(source.root) else None
    require(rel is None or rel.parts and not rel.parts[0].startswith('recup_dir.'), 'output must not be inside a PhotoRec evidence directory')
    return out


def disk_info(node):
    return plistlib.loads(subprocess.check_output(['/usr/sbin/diskutil','info','-plist',node],stderr=subprocess.PIPE))


@contextmanager
def raw_reader(device,source):
    require(sys.platform=='darwin','raw-device mode is currently supported on macOS only; use a regular image')
    m=re.fullmatch(r'/dev/r(disk[0-9]+)',device)
    require(m is not None,'use a whole macOS raw-device path such as /dev/rdiskN with N replaced by the device number')
    disk=m[1]; info=disk_info('/dev/'+disk)
    require(info.get('WholeDisk') and info.get('VirtualOrPhysical')=='Physical' and info.get('Internal') is False
            and info.get('TotalSize')==source.image_size and info.get('DeviceBlockSize')==source.sector_size,
            'the external device geometry does not match DFXML')
    layout=plistlib.loads(subprocess.check_output(['/usr/sbin/diskutil','list','-plist','/dev/'+disk],stderr=subprocess.PIPE))
    parts=layout['AllDisksAndPartitions'][0].get('Partitions',[])
    require(parts,'could not safely verify all partition mount states')
    matching_partition=source.partition_offset is None
    for item in parts:
        name=item['DeviceIdentifier']; require(re.fullmatch(disk+r's[0-9]+',name),'unexpected partition identifier')
        v=disk_info('/dev/'+name)
        require(not v.get('MountPoint') and not item.get('MountPoint'),'unmount every source volume outside this tool first')
        matching_partition |= v.get('PartitionMapPartitionOffset')==source.partition_offset
    require(matching_partition,'no partition matches the DFXML byte offset')
    before=os.lstat(device); require(stat.S_ISCHR(before.st_mode),'expected a character device')
    fd=os.open(device,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        after=os.fstat(fd)
        require(stat.S_ISCHR(after.st_mode) and (after.st_rdev,after.st_ino)==(before.st_rdev,before.st_ino),'device changed while opening')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def image_reader(path,source):
    path=Path(path); initial=path.lstat()
    require(stat.S_ISREG(initial.st_mode),'image must be a regular file, not a device or symlink')
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
    try:
        before=os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and os.path.samestat(initial,before) and before.st_size==source.image_size,'image identity or size does not match DFXML')
        yield fd
        after=os.fstat(fd)
        require((after.st_mtime_ns,after.st_ctime_ns,after.st_size)==(before.st_mtime_ns,before.st_ctime_ns,before.st_size),'image changed during acquisition')
    finally:
        os.close(fd)


def exact(fd,offset,n,image_size):
    require(0<=offset and 0<n<=BLOCK and offset+n<=image_size,'attempted out-of-range source read')
    data=os.pread(fd,n,offset)
    if len(data)!=n:
        raise OSError(f'short read at byte {offset}: expected {n}, got {len(data)}')
    return data


def plan_ranges(source,plan,selected):
    accepted,_=movies(source); rows=plan['clips']; ids={r['id'] for r in rows}
    require(not selected or selected<=ids,'unknown clip ID in --clip selection')
    spans=[]; sector=source.sector_size
    with source.physical() as phys:
        for r in rows:
            if selected and r['id'] not in selected:
                continue
            path,_,_,_,base,end,_=accepted[r['id']]
            require(path.name==r['index'] and r['base']==base and r['end']==base+end,'plan clip disagrees with local index')
            require(r['start']==base+PREFIX and r['start']<r['end'],'invalid payload bounds')
            holes=[[a,b] for a,b,p,_ in phys.parts(r['start'],r['end']-r['start'],True) if p is None]
            require(holes==r['missing'],'plan holes disagree with current evidence')
            spans += [(a//sector*sector,(b+sector-1)//sector*sector) for a,b in holes]
    result=[]
    for a,b in sorted(set(spans)):
        if result and a<=result[-1][1]:
            result[-1][1]=max(result[-1][1],b)
        else:
            result.append([a,b])
    return result


def verify_layout(source,plan):
    accepted,_=movies(source)
    claim=[a for a in plan['anchors'] if a.get('model_match')]
    require(claim,'allocation model has no independently verified anchor; refusing acquisition')
    with source.physical() as phys:
        for row in claim:
            if row.get('id') not in accepted:
                continue
            _,_,v,rt,base,end,_=accepted[row['id']]
            if row.get('expected_base')!=base or row.get('observed_base')!=base:
                continue
            view=View(phys,base,end); count=0
            for k,p in marker_positions(rt):
                a,n=v['samples'][k]
                if phys.covered(base+a,n) and phys.read_at(base+p,len(RTMD))==RTMD:
                    types=nal_info(view,a,n,4)
                    if types and types[0]==35:
                        count+=1
                        if count>=2:
                            return
    raise ValueError('no plan anchor could be independently reproduced from local video and RTMD samples')


def verify_source(fd,source,plan):
    controls=plan['controls']; marks=set(); roles=set(); sector=source.sector_size
    index_starts={value[-1] for value in movies(source)[0].values()}
    with source.physical() as phys:
        for c in controls:
            p=c['start']; n=c['length']; want=c['sha256']; role=c['role']
            require(0<n<=4096 and c['role'] in ('moov','rtmd'),'invalid identity control length or role')
            local=phys.read_at(p,n)
            require(len(local)==n and hashlib.sha256(local).hexdigest()==want,'identity control no longer matches local evidence')
            require((role=='moov' and p in index_starts and local[4:8]==b'moov') or (role=='rtmd' and local[28:28+len(RTMD)]==RTMD),
                    'identity control content does not match its claimed role')
            offset=p//sector*sector; stop=(p+n+sector-1)//sector*sector
            data=exact(fd,offset,stop-offset,source.image_size)[p-offset:p-offset+n]
            require(hashlib.sha256(data).hexdigest()==want,'input does not match a known DFXML control')
            marks.add(p); roles.add(role)
    require(len(marks)>=2 and roles=={'moov','rtmd'},'not enough independent identity controls')


def relinquish_root():
    if os.geteuid()==0 and 'SUDO_UID' in os.environ:
        uid,gid=int(os.environ['SUDO_UID']),int(os.environ['SUDO_GID'])
        require(uid>0 and gid>0,'run sudo from your normal account')
        os.setgroups([]); os.setgid(gid); os.setuid(uid)
        require(os.geteuid()==uid,'unable to drop elevated output privileges')


def acquire(source,plan,output,image,device,confirmed,selected,max_bytes):
    if device:
        require(confirmed,'raw access requires --confirm-write-blocked after verifying the hardware blocker')
    verify_layout(source,plan)
    ranges=plan_ranges(source,plan,selected); total=sum(b-a for a,b in ranges)
    require(total>0,'no missing ranges for that selection')
    require(total<=max_bytes,f'{total} bytes exceed the acquisition cap ({max_bytes}); select clips or raise --max-bytes explicitly')
    output=new_output(output,source)
    require(shutil.disk_usage(output.parent).free>=total+RESERVE,'not enough free space for ranges plus reserve')
    written=[]; errors=[]
    read_from=raw_reader(device,source) if device else image_reader(image,source)
    with read_from as fd:
        verify_source(fd,source,plan)
        if device:
            relinquish_root()
        output.mkdir(mode=0o700)
        for a,b in ranges:
            name=f'range_{a}_{b}.bin'; p=a; sha=hashlib.sha256()
            try:
                with (output/name).open('xb') as f:
                    while p<b:
                        data=exact(fd,p,min(BLOCK,b-p),source.image_size)
                        require(f.write(data)==len(data),'short output write')
                        sha.update(data); p+=len(data)
                    f.flush(); os.fsync(f.fileno())
                written.append(dict(start=a,end=b,bytes=b-a,file=name,sha256=sha.hexdigest()))
            except (ValueError,OSError) as e:
                errors.append(dict(start=a,end=b,bytes_written=p-a,error=str(e)))
    write_json(output/'capture.json',dict(schema=1,source_digest=source.base_report_digest,image_size=source.image_size,
                                          sector_size=source.sector_size,ranges=written,errors=errors))
    return len(written),sum(r['bytes'] for r in written),errors


def capture_runs(dirs,source):
    runs=[]
    for d in dirs:
        d=Path(d).resolve(strict=True); meta=json.loads((d/'capture.json').read_text(encoding='utf-8'))
        require(meta['schema']==1 and meta['source_digest']==source.base_report_digest and meta['image_size']==source.image_size
                and meta['sector_size']==source.sector_size,'capture belongs to different source evidence')
        for item in meta['ranges']:
            a,b,n=(item[k] for k in ('start','end','bytes')); p=d/f'range_{a}_{b}.bin'
            require(0<=a<b<=source.image_size and a%source.sector_size==b%source.sector_size==0 and n==b-a
                    and item['file']==p.name and not p.is_symlink() and p.is_file() and p.stat().st_size==n,
                    'invalid captured range or file')
            require(digest(p)==item['sha256'],'captured sector file hash mismatch')
            runs.append((a,b,p,0))
    return runs
