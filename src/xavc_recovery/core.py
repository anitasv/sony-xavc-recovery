"""Discover the Sony allocation model and reconstruct sample-verified recordings."""
from collections import Counter, defaultdict
import csv
import hashlib
import json
import mmap
import os
from pathlib import Path
import shutil
import struct

from .bmff import boxes, nal_info, parse_movie, video
from .evidence import PHOTO, View, require
from .partial import ticks, excerpt_end, make_excerpt, audio_plan
from .verify import validate

PREFIX = 128 << 10
SLOT = 64 << 20
AUD = bytes.fromhex('000000034601')
RTMD = bytes.fromhex('060e2b34025301010c02010101010000')
RESERVE = 512 << 20


def movies(source):
    accepted, rejected = {}, []
    for name,p in source.paths.items():
        match = PHOTO.fullmatch(name)
        if (match[2] or '').lower() != 'moov':
            continue
        try:
            require(p.stat().st_size <= 32 << 20, 'index exceeds supported size')
            index = source.locate(name,0,p.stat().st_size)
            require(index is not None, 'index lacks a complete physical run')
            _, tracks = parse_movie(p)
            v, width, hevc = video(tracks)
            order = [t['codec'] for t in tracks]
            rt = next(t for t in tracks if t['codec']==b'rtmd')
            require(hevc and width == 4 and order == [b'hvc1',b'twos',b'rtmd'] and v['count'] == rt['count'],
                    'unsupported track profile (expected hvc1/twos/rtmd)')
            require(all(n > 0 and z == 19456*n for _,z,_,n in rt['chunks']), 'unexpected RTMD packet size')
            chunks = sorted((x,x+z) for t in tracks for x,z,_,_ in t['chunks'])
            require(chunks[0][0] == PREFIX and all(b == c for (_,b),(c,_) in zip(chunks,chunks[1:]))
                    and all(a < b for a,b in chunks),'unsupported or inconsistent sample table layout')
            end = chunks[-1][1]
            base = index - (PREFIX + ((end-PREFIX+SLOT-1)//SLOT)*SLOT)
            require(base >= 0 and base % PREFIX == 0 and base+end <= source.image_size,'predicted media range is outside compatible image geometry')
            i = int(match[1]); require(i not in accepted, 'duplicate clip ID')
            accepted[i] = (p,tracks,v,rt,base,end,index)
        except (ValueError,OSError,KeyError,IndexError,StopIteration,AssertionError,struct.error) as e:
            rejected.append(dict(index=name,error=str(e) or type(e).__name__))
    return accepted, rejected


def marker_positions(track):
    for p,z,i,n in track['chunks']:
        for j in range(n):
            yield i+j,p+j*(z//n)+28


def sector_matches(source, clips, paths):
    fp = defaultdict(list)
    for i, (_,_,v,_,_,_,_) in clips.items():
        s = v['samples']
        for k, ((p,a),(q,b),(r,_)) in enumerate(zip(s,s[1:],s[2:])):
            if p+a==q and q+b==r:
                fp[a,b].append((i,k,p))
    matches = defaultdict(set)
    for name in paths:
        path = source.paths[name]
        if path.stat().st_size < 32:
            continue
        with path.open('rb') as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as mm:
            points = []
            at = 0
            while (at := mm.find(AUD,at)) >= 0:
                points.append(at)
                at += 1
            for a,b,c in zip(points,points[1:],points[2:]):
                candidates = fp.get((b-a,c-b),())
                if not candidates:
                    continue
                absolute = source.locate(name,a,c-a)
                if absolute is None or not nal_info(f,a,b-a,4) or not nal_info(f,b,c-b,4):
                    continue
                for i,k,p in candidates:
                    matches[i,absolute-p].add(k)
    return matches


def make_plan(source, skip_stills=False):
    clips, rejected = movies(source)
    require(clips, 'no supported Sony XAVC indexes were found')
    names = [name for name in source.records if (PHOTO.fullmatch(name)[2] or '').lower() != 'moov'
             and (not skip_stills or (PHOTO.fullmatch(name)[2] or '').lower() != 'ftyp')]
    hits = sector_matches(source,clips,names)
    anchors = []; proposals = []; controls = []; certified = set()
    with source.physical() as phys:
        for (i,actual), samples in sorted(hits.items()):
            if len(samples)<2:
                continue
            _,_,v,rt,base,end,_=clips[i]
            vfy = [(k,p) for k,p in marker_positions(rt) if phys.read_at(actual+p,len(RTMD))==RTMD]
            model = actual==base and len(vfy)>=2
            anchors.append(dict(id=i,expected_base=base,observed_base=actual,video_anchors=len(samples),rtmd_anchors=len(vfy),model_match=model))
            if model:
                certified.add(i)
                if len(controls)<2:
                    start=base+vfy[0][1]-28
                    data=phys.read_at(start,512)
                    if len(data)==512:
                        controls.append(dict(start=start,length=len(data),sha256=hashlib.sha256(data).hexdigest(),role='rtmd'))
        for i,(path,ts,v,rt,base,end,index) in sorted(clips.items()):
            start=base+PREFIX; last=base+end
            holes=[[a,b] for a,b,p,_ in phys.parts(start,last-start,True) if p is None]
            proposals.append(dict(id=i,index=path.name,base=base,start=start,end=last,missing=holes,frames=v['count'],
                                  seconds=v['duration'],dimensions=list(v['dims']),anchor_verified=i in certified))
        if certified:
            for i in (min(clips),max(clips)):
                path,_,_,_,_,_,start=clips[i]
                if any(c['start']==start for c in controls):
                    continue
                with path.open('rb') as f:
                    data=f.read(512)
                controls.append(dict(start=start,length=len(data),sha256=hashlib.sha256(data).hexdigest(),role='moov'))
    return dict(schema=1,source_digest=source.base_report_digest,image_size=source.image_size,
                sector_size=source.sector_size,partition_offset=source.partition_offset,controls=controls,
                anchors=anchors,clips=proposals,rejected=rejected)


def write_json(path,value):
    with path.open('x',encoding='utf-8') as f:
        json.dump(value,f,indent=2,sort_keys=True)
        f.write('\n')


def load_plan(path,source):
    plan=json.loads(Path(path).read_text(encoding='utf-8'))
    require(plan['schema']==1 and plan['source_digest']==source.base_report_digest and plan['image_size']==source.image_size
            and plan['sector_size']==source.sector_size and plan['partition_offset']==source.partition_offset,
            'plan does not match the original DFXML')
    return plan


def header_for(source):
    for path in source.paths.values():
        if path.suffix.lower()!='.mp4':
            continue
        with path.open('rb') as f:
            header=f.read(PREFIX)
        if len(header)==PREFIX and header[4:12]==b'ftypXAVC' and header[-16:-8]==b'\0\0\0\1mdat':
            return header
    ftyp = struct.pack('>I4s4sI4s4s4s4s',32,b'ftyp',b'XAVC',0,b'XAVC',b'mp42',b'nras',b'iso6')
    pad = PREFIX-len(ftyp)-16
    return ftyp + struct.pack('>I4s',pad,b'free') + bytes(pad-8) + struct.pack('>I4sQ',1,b'mdat',0)


def independently_valid(phys,tracks,v,rt,base,end):
    view = View(phys,base,end)
    markers={k for k,p in marker_positions(rt) if phys.read_at(base+p,len(RTMD))==RTMD}
    runs=[]; sync=set(v['sync']); idrs=set()
    for k,(p,n) in enumerate(v['samples']):
        if k not in markers or not phys.covered(base+p,n):
            continue
        types=nal_info(view,p,n,4)
        if not types or types[0]!=35:
            continue
        if k in sync and any(x in types for x in (19,20)):
            idrs.add(k)
        if runs and runs[-1][1]==k:
            runs[-1][1]=k+1
        else:
            runs.append([k,k+1])
    return runs,idrs,len(markers)


def save_complete(target,index,phys,base,end,header):
    require(shutil.disk_usage(target.parent).free >= end + index.stat().st_size + RESERVE, 'not enough free output space')
    with index.open('rb') as ix:
        require([b.kind for b in boxes(ix,0,index.stat().st_size)] in ([b'moov'],[b'moov',b'meta']), 'unsupported index trailer')
        ix.seek(0)
        with target.open('xb') as f:
            f.write(header[:-8]); f.write(struct.pack('>Q',end-PREFIX+16))
            phys.copy(base+PREFIX,end-PREFIX,f)
            shutil.copyfileobj(ix,f)


def publish_candidate(path,out):
    root=out.resolve(strict=True); candidates=root/'review_candidates'; clips=root/'clips'
    target=clips/path.name
    require(path.resolve(strict=True)==candidates/path.name and clips.resolve(strict=True)==clips,
            'unexpected candidate or output path')
    require(not os.path.lexists(target) and path.is_file() and not path.is_symlink(), 'candidate target already exists or is invalid')
    # Both directories were created for this run under one output root.
    os.rename(path,target)
    return target


def recover(source,plan,out,extra=(),limit=None,no_excerpts=False,thumbnails=True):
    clips,rejected=movies(source); header=header_for(source)
    plan_index={r['id']:r for r in plan['clips']}
    # A verified model may direct optional acquisition. For local exports, exact RTMD,
    # NAL checks and full decoding are still mandatory for every accepted clip.
    (out/'clips').mkdir(); (out/'review').mkdir(); (out/'review_candidates').mkdir()
    summary=Counter()
    with source.physical(extra) as phys,(out/'results.jsonl').open('x',encoding='utf-8') as log,(out/'recordings.csv').open('x',newline='',encoding='utf-8') as table:
        fields=['id','index','status','source_frames','decoded_frames','source_seconds','output_seconds','first_sample','last_sample','audio','silence_seconds','output','error']
        writer=csv.DictWriter(table,fieldnames=fields,extrasaction='ignore'); writer.writeheader()
        for i,(index,ts,v,rt,base,end,_) in list(sorted(clips.items()))[:limit]:
            row=dict(id=i,index=index.name,source_frames=v['count'],source_seconds=v['duration']); written=[]
            try:
                require(i in plan_index and plan_index[i]['index']==index.name and plan_index[i]['base']==base,'index disagrees with plan')
                runs,idrs,timed=independently_valid(phys,ts,v,rt,base,end)
                row.update(valid_runs=runs,valid_rtmd=timed)
                if runs==[[0,v['count']]] and phys.covered(base+PREFIX,end-PREFIX):
                    path=out/'review_candidates'/f'f{i}.mp4'; save_complete(path,index,phys,base,end,header)
                    result=validate(path,v['count'],v['dims'],out/'review',thumbnails)
                    if result['verified']: path=publish_candidate(path,out)
                    written.append(dict(row,**result, first_sample=1,last_sample=v['count'],status='complete' if result['verified'] else 'review_needed',output=path.relative_to(out).as_posix()))
                elif not no_excerpts:
                    with index.open('rb') as f: pts,offsets=ticks(f,v)
                    audio=next(t for t in ts if t['handler']==b'soun')
                    for a,b in runs:
                        first=min((k for k in idrs if a<=k<b),default=None)
                        if first is None:
                            continue
                        last=excerpt_end(pts,first,b,v['timing'][0][1])
                        if last-first<12:
                            continue
                        path=out/'review_candidates'/f'f{i}_samples_{first+1}-{last}.mp4'
                        pcm,_=audio_plan(phys,base,audio,v,first,last)
                        audio_kept=make_excerpt(phys,base,index,ts,header,v,first,last,pts,offsets,path,fill_audio_gaps=True)
                        missing=sum(z for p,z in pcm if p is None)/4/audio['scale'] if audio_kept else 0
                        result=validate(path,last-first,v['dims'],out/'review',thumbnails)
                        if result['verified']: path=publish_candidate(path,out)
                        written.append(dict(row,**result,first_sample=first+1,last_sample=last,silence_seconds=missing,status='partial' if result['verified'] else 'review_needed',output=path.relative_to(out).as_posix()))
            except (OSError,ValueError,AssertionError,KeyError,IndexError,StopIteration,struct.error) as exc:
                written.append(dict(row,status='error',error=str(exc) or type(exc).__name__))
            if not written:
                written=[dict(row,status='not_recovered')]
            statuses={r['status'] for r in written}
            summary[next(k for k in ('complete','partial','review_needed','error','not_recovered') if k in statuses)]+=1
            for r in written:
                writer.writerow(r); table.flush(); log.write(json.dumps(r)+'\n'); log.flush()
        for item in rejected:
            writer.writerow(dict(item,status='unsupported'))
            log.write(json.dumps(dict(item,status='unsupported'))+'\n')
            summary['unsupported']+=1
    write_json(out/'summary.json',dict(summary))
    return summary
