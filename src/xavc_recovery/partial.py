"""Write independent, timing-preserving excerpts from exact recovered sample ranges."""
import struct
import shutil
from .bmff import boxes, body, children, read_at, rows, u


def pk(fmt,*a):return struct.pack('>'+fmt,*a)
def box(typ,data):return pk('I4s',len(data)+8,typ)+data
def full(typ,data,flags=b'\0'*4):return box(typ,flags+data)
def get(f,b):return read_at(f,b.start,b.end-b.start)


def ticks(f,t):
    dts=[];d=0
    for n,step in t['timing']:
        dts.extend(range(d,d+n*step,step));d+=n*step
    offsets=[0]*len(dts)
    if b'ctts' in t['table']:
        c=body(f,t['table'][b'ctts'])
        offsets=[off for n,off in rows(c,'Ii' if c[0] else 'II') for _ in range(n)]
        if len(offsets)!=len(dts):
            raise ValueError('composition offset table does not match decode timing')
    return [a+b for a,b in zip(dts,offsets)], offsets


def excerpt_end(pts,i,j,step):
    # Choose the longest prefix whose frames have contiguous presentation times.
    low=high=pts[i];best=i+1
    for k in range(i,j):
        low=min(low,pts[k]);high=max(high,pts[k]);n=k-i+1
        if high-low==(n-1)*step:
            best=k+1
    return best


def patch_duration(f,b,kind,length):
    data=bytearray(body(f,b));version=data[0];assert version in (0,1)
    off=(20 if version else 12)+4+(4 if kind==b'tkhd' else 0)
    n=8 if version else 4;data[off:off+n]=length.to_bytes(n,'big')
    return box(kind,data)


def make_track(f,t,duration,edit_start,step,sizes,offset,ctts=None,sync=None):
    track=t['box'];tc=children(f,track);mb=tc[b'mdia'];md=children(f,mb);mi=children(f,md[b'minf']);sm=t['table']
    n=len(sizes); fixed=sizes[0] if isinstance(sizes,range) else 0
    assert t['handler']==b'vide' or fixed==4
    stbl=get(f,sm[b'stsd'])+full(b'stts',pk('III',1,n,step))
    stbl+=full(b'stsc',pk('IIII',1,1,n,1))+full(b'stsz',pk('II',fixed,n)+(b'' if fixed else b''.join(pk('I',s) for s in sizes)))
    stbl+=full(b'co64',pk('IQ',1,offset))
    if ctts is not None:
        flags=(b'\x01' if min(ctts)<0 else b'\x00')+b'\0'*3
        stbl+=full(b'ctts',pk('I',n)+b''.join(pk('Ii' if flags[0] else 'II',1,x) for x in ctts),flags)
    if sync is not None:stbl+=full(b'stss',pk('I',len(sync))+b''.join(pk('I',x) for x in sync))
    edit=box(b'edts',full(b'elst',pk('IIiI',1,duration,edit_start,0x10000)))
    mdia=patch_duration(f,md[b'mdhd'],b'mdhd',n*step)+get(f,md[b'hdlr'])
    mdia+=box(b'minf',b''.join(get(f,b) for k,b in mi.items() if k!=b'stbl')+box(b'stbl',stbl))
    return box(b'trak',patch_duration(f,tc[b'tkhd'],b'tkhd',duration)+edit+box(b'mdia',mdia))


def audio_plan(phys,base,at,v,start,end):
    step=v['timing'][0][1]
    # Round shared time boundaries to the nearest whole stereo PCM sample.
    pcm0=(start*step*at['scale']+v['scale']//2)//v['scale'];pcm1=(end*step*at['scale']+v['scale']//2)//v['scale']
    plan=[];cursor=pcm0
    for p,length,first,num in at['chunks']:
        assert length==num*4
        a=max(first,pcm0); b=min(first+num,pcm1)
        if b<=a:continue
        pos=p+4*(a-first)
        for lo,hi,path,_ in phys.parts(base+pos,4*(b-a)):
            begin=a+(lo-(base+pos)+3)//4; finish=a+(hi-(base+pos))//4
            if begin>=finish:continue
            if begin>cursor:plan.append((None,4*(begin-cursor)))
            plan.append((p+4*(begin-first),4*(finish-begin)));cursor=finish
    if cursor<pcm1:plan.append((None,4*(pcm1-cursor)))
    assert sum(z for _,z in plan)==4*(pcm1-pcm0)
    return plan,pcm1-pcm0


def make_excerpt(phys,base,index,movie,header,v,start,end,pts,offsets,out,fill_audio_gaps=False):
    step=v['timing'][0][1]; assert all(d==step for _,d in v['timing'])
    vs=v['samples'][start:end]; n=len(vs); vd=n*step
    at=next(t for t in movie if t['handler']==b'soun')
    audio,pcm_count=audio_plan(phys,base,at,v,start,end)
    if not any(p is not None for p,z in audio) or (not fill_audio_gaps and any(p is None for p,z in audio)):audio=[]
    ftyp=header[:32]; assert ftyp[4:12]==b'ftypXAVC'
    size=sum(z for _,z in vs)+sum(z for _,z in audio); pos=len(ftyp)+16
    edit=min(pts[start:end])-start*step
    with index.open('rb') as f:
        m=next(b for b in boxes(f,0,index.stat().st_size) if b.kind==b'moov'); mv=children(f,m)[b'mvhd']; data=body(f,mv); mvscale=u(data[20:24] if data[0] else data[12:16]); duration=(vd*mvscale+v['scale']//2)//v['scale']
        data=patch_duration(f,mv,b'mvhd',duration)
        data+=make_track(f,v,duration,edit,step,[z for _,z in vs],pos,offsets[start:end],[x-start+1 for x in v['sync'] if start<=x<end])
        if audio:
            data+=make_track(f,at,duration,0,1,range(4,4+pcm_count),pos+sum(z for _,z in vs))
    if shutil.disk_usage(out.parent).free<size+len(data)+(5<<30):raise OSError('safety margin below 5 GiB')
    with out.open('xb') as f:
        f.write(ftyp);f.write(pk('I4sQ',1,b'mdat',size+16))
        for p,z in vs+audio:
            if p is None:
                for a in range(0,z,1<<20):f.write(bytes(min(z-a,1<<20)))
            else:phys.copy(base+p,z,f)
        f.write(box(b'moov',data))
    return bool(audio)
