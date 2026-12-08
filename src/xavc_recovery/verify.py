"""Require actual frame decoding and distinguish dark clips for manual review."""
import json
import re
import subprocess


def run(args):
    try:
        return subprocess.run(args,capture_output=True,text=True,timeout=3600)
    except subprocess.TimeoutExpired as e:
        raise ValueError(f'{args[0]} timed out') from e


def validate(path,expected,dimensions,review,thumbnails=True):
    probe=run(['ffprobe','-v','error','-show_streams','-of','json',str(path)])
    if probe.returncode or probe.stderr:
        return dict(verified=False,error=probe.stderr.strip() or 'FFprobe rejected the output')
    streams=json.loads(probe.stdout)['streams'];v=next(x for x in streams if x['codec_type']=='video')
    duration=float(v['duration']); audio=any(x['codec_type']=='audio' for x in streams)
    tested=run(['ffmpeg','-nostdin','-v','error','-xerror','-err_detect','explode','-progress','pipe:1','-nostats','-i',str(path),
                '-map','0:v:0','-map','0:a:0?','-f','null','-'])
    frames=re.findall(r'^frame=(\d+)$',tested.stdout,re.M);n=int(frames[-1]) if frames else 0
    result=dict(decoded_frames=n,output_seconds=duration,audio=audio,verified=False)
    if (v['width'],v['height'])!=tuple(dimensions) or n!=expected or tested.returncode or tested.stderr or duration<=0:
        return dict(result,error=tested.stderr.strip() or 'unexpected dimensions, duration, or decoded frame count')
    luma=[]
    for i,fraction in enumerate((.15,.5,.85)):
        dest=['-update','1',str(review/f'{path.stem}.{i}.jpg')] if thumbnails else ['-f','null','-']
        shot=run(['ffmpeg','-n','-nostdin','-v','error','-xerror','-ss',str(duration*fraction),'-i',str(path),'-map','0:v:0',
                  '-vf','scale=320:-2,format=yuv420p,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-',
                  '-frames:v','1',*dest])
        match=re.search(r'lavfi\.signalstats\.YAVG=([0-9.]+)',shot.stdout)
        if match and not shot.returncode:
            luma.append(float(match[1]))
    result.update(sample_luma=luma,decoder_clean=True)
    if len(luma)!=3:
        return dict(result,error='could not sample all three review frames')
    if max(luma)<20:
        return dict(result,error='three sampled frames are nearly black; visually review before counting')
    return dict(result,verified=True)
