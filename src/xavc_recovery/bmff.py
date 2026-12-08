"""Read-only Sony BMFF evidence parser and sample validators."""
import io
import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path


def u(data):
    return int.from_bytes(data, 'big')


@dataclass
class Box:
    kind: bytes
    start: int
    body: int
    end: int


def boxes(f, start, end, strict=True):
    while start < end:
        f.seek(start)
        h = f.read(min(32, end-start))
        if len(h) < 8:
            if strict:
                raise ValueError(f'incomplete header at {start}')
            return
        length, kind = struct.unpack('>I4s', h[:8]); header = 8
        if length == 1:
            length = u(h[8:16]); header += 8
        if length == 0:
            length = end-start
        if kind == b'uuid':
            header += 16
        if not (header <= length <= end-start):
            if strict:
                raise ValueError(f'{kind!r} size {length} invalid at {start}–{end}')
            return
        yield Box(kind, start, start+header, start+length)
        start += length


def children(f, b):
    return {x.kind:x for x in boxes(f, b.body, b.end)}


def read_at(f, pos, n):
    f.seek(pos)
    return f.read(n)


def body(f, b):
    return read_at(f, b.body, b.end-b.body)


def rows(data, fmt, skip=8):
    return list(struct.iter_unpack('>'+fmt, data[skip:]))


def parse_movie(path):
    with open(path,'rb') as f:
        top = list(boxes(f, 0, os.fstat(f.fileno()).st_size, False))
        m = next(x for x in top if x.kind == b'moov')
        movie = []
        for t in boxes(f, m.body, m.end):
            if t.kind != b'trak':
                continue
            tc = children(f,t); md = children(f,tc[b'mdia']); sm = children(f,children(f,md[b'minf'])[b'stbl'])
            handler = body(f, md[b'hdlr'])[8:12]
            mh=body(f,md[b'mdhd']); timepos=20 if mh[0] else 12
            scale=u(mh[timepos:timepos+4]); duration=u(mh[timepos+4:timepos+(12 if mh[0] else 8)])
            sd=sm[b'stsd']; entries=list(boxes(f, sd.body+8,sd.end)); entry=entries[0]; assert len(entries)==1
            cfg=None; dims=None
            if handler==b'vide':
                dims=struct.unpack('>HH',read_at(f,entry.body+24,4))
                ec={x.kind:x for x in boxes(f,entry.body+78,entry.end)}
                if b'hvcC' in ec:
                    cfg=body(f,ec[b'hvcC'])
                elif b'avcC' in ec:
                    cfg=body(f,ec[b'avcC'])
            ot=sm[b'co64'] if b'co64' in sm else sm[b'stco']
            offs=[x[0] for x in rows(body(f,ot),'Q' if ot.kind==b'co64' else 'I')]
            mapping=rows(body(f,sm[b'stsc']),'III')
            fixed,count=struct.unpack('>II',read_at(f,sm[b'stsz'].body+4,8)); assert count < 100_000_000
            sizes=None if fixed else [x[0] for x in rows(body(f,sm[b'stsz']),'I',12)]
            assert fixed or count==len(sizes)
            timing=rows(body(f,sm[b'stts']),'II'); assert sum(n for n,d in timing)==count
            sync=[x[0]-1 for x in rows(body(f,sm[b'stss']),'I')] if b'stss' in sm else list(range(count)) if handler==b'vide' else []
            chunks=[]; samples=[]; i=0; j=0
            for k,p in enumerate(offs,1):
                if j+1<len(mapping) and mapping[j+1][0]==k:
                    j+=1
                _,n,desc=mapping[j]; assert desc==1
                length=n*fixed if fixed else sum(sizes[i:i+n]); chunks.append((p,length,i,n))
                if handler==b'vide':
                    for s in [fixed]*n if fixed else sizes[i:i+n]:
                        samples.append((p,s)); p+=s
                i+=n
            assert i==count
            movie.append(dict(handler=handler,codec=entry.kind,cfg=cfg,dims=dims,chunks=chunks,samples=samples,sync=sync,duration=duration/scale,timing=timing,scale=scale,offset_box=ot, count=count,box=t,table=sm))
        return m,movie


def nal_info(f,p,size,n,hevc=True):
    end=p+size; types=[]
    if p<0 or size<=n+1:
        return None
    while p<end:
        h=read_at(f,p,min(n+3,end-p))
        length=u(h[:n]); h=h[n:]
        if len(h)<(3 if hevc else 2) or length<(3 if hevc else 2) or p+n+length>end or h[0]&128:
            return None
        if hevc:
            typ=h[0]>>1
            if h[0]&1 or h[1]>>3 or not h[1]&7 or typ>40 or 10<=typ<=15 or 22<=typ<=31:
                return None
        else:
            typ=h[0]&31
            if typ not in (1,5,6,7,8,9,12):
                return None
        types.append(typ); p+=n+length
        if len(types)>128:
            return None
    return types if any(t<32 if hevc else t in (1,5) for t in types) and f.seek(0,2)>=end else None


def sources(root):
    medias=[]; moovs=[]
    for p in sorted(Path(root).glob('recup_dir.*/*')):
        match=re.fullmatch(r'f(\d+)(?:_(moov|ftyp))?\.(mov|mp4)',p.name)
        if not match:
            continue
        n=int(match[1]); typ=match[2]
        if typ=='moov':
            moovs.append((n,p))
        elif typ is None:
            medias.append((n,p))
    return sorted(medias), sorted(moovs)


def media_info(path):
    with open(path,'rb') as f:
        top=list(boxes(f,0,os.fstat(f.fileno()).st_size,False))
        return next(x for x in top if x.kind==b'mdat')


def video(movie):
    v=next(t for t in movie if t['handler']==b'vide')
    hevc=v['codec'] in (b'hvc1',b'hev1'); cfg=v['cfg']; n=(cfg[21 if hevc else 4]&3)+1
    return v,n,hevc
