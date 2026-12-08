"""Read-only DFXML parsing and sparse absolute byte access."""
from bisect import bisect_right
from collections import OrderedDict
import hashlib
from pathlib import Path
import re
import xml.etree.ElementTree as ET

PHOTO = re.compile(r'f(\d+)(?:_(moov|ftyp|mdat))?\.(?:mov|mp4)', re.I)


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(4 << 20), b''):
            h.update(data)
    return h.hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


class Evidence:
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        folders = sorted(p for p in self.root.glob('recup_dir.*') if p.is_dir() and not p.is_symlink())
        reports = [p for p in [self.root/'report.xml', *(d/'report.xml' for d in folders)] if p.is_file() and not p.is_symlink()]
        require(len(reports) == 1, 'expected one PhotoRec report.xml under SOURCE or its recup_dir.* directories')
        self.report = reports[0]
        self.base_report_digest = digest(self.report)
        xml = ET.parse(self.report).getroot()
        for e in xml.iter():
            e.tag = e.tag.rsplit('}', 1)[-1]
        self.sector_size = int(xml.findtext('source/sectorsize', '0'))
        self.image_size = int(xml.findtext('source/image_size', '0'))
        require(self.sector_size in (512, 4096) and self.image_size > 0 and self.image_size % self.sector_size == 0,
                'DFXML is missing valid image geometry')
        self.partition_offset = int(xml.find('source/volume/byte_runs/byte_run').attrib['img_offset']) if xml.find('source/volume/byte_runs/byte_run') is not None else None
        self.paths = {}
        for d in folders:
            for p in d.iterdir():
                if PHOTO.fullmatch(p.name) and p.is_file() and not p.is_symlink():
                    require(p.name not in self.paths, f'duplicate recovered filename: {p.name}')
                    self.paths[p.name] = p
        self.records = {}
        for obj in xml.iter('fileobject'):
            name = obj.findtext('filename', '').replace('\\', '/').rsplit('/', 1)[-1]
            if name not in self.paths:
                continue
            require(name not in self.records, f'duplicate DFXML record: {name}')
            runs = []
            size = self.paths[name].stat().st_size
            for piece in obj.findall('byte_runs/byte_run'):
                local, physical, count = (int(piece.attrib[k]) for k in ('offset','img_offset','len'))
                require(min(local, physical, count) >= 0 and physical + count <= self.image_size,
                        f'out-of-range DFXML run: {name}')
                count = min(count, size-local)
                if count > 0:
                    runs.append((local, physical, count))
            if runs:
                self.records[name] = runs

    def locate(self, name, offset, count=1):
        hits = [base + offset - start for start, base, n in self.records.get(name, ())
                if start <= offset and offset + count <= start + n]
        return hits[0] if len(hits) == 1 else None

    def physical(self, extra=()):
        return Physical([(base, base+n, self.paths[name], start) for name, runs in self.records.items()
                         for start, base, n in runs] + list(extra))


class Physical:
    def __init__(self, runs):
        self.segments = []
        for lo, hi, p, local in sorted(runs):
            if self.segments and self.segments[-1][1] > lo:
                skipped = self.segments[-1][1] - lo
                lo += skipped
                local += skipped
            if lo < hi:
                self.segments.append((lo, hi, p, local))
        self.ends = [x[1] for x in self.segments]
        self.files = OrderedDict()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        for f in self.files.values():
            f.close()
        self.files.clear()

    def parts(self, start, size, holes=False):
        end = start + size
        i = bisect_right(self.ends, start)
        while start < end:
            if i == len(self.segments) or self.segments[i][0] >= end:
                if holes:
                    yield start, end, None, None
                return
            lo, hi, p, offset = self.segments[i]
            if start < lo:
                if holes:
                    yield start, lo, None, None
                start = lo
            stop = min(hi, end)
            yield start, stop, p, offset + start-lo
            start = stop
            i += 1

    def covered(self, start, size):
        return all(p is not None for _, _, p, _ in self.parts(start, size, True))

    def read_at(self, start, size):
        result = []
        for a,b,p,offset in self.parts(start,size,True):
            if p is None:
                break
            if p not in self.files:
                if len(self.files) >= 32:
                    self.files.popitem(last=False)[1].close()
                self.files[p] = p.open('rb')
            self.files.move_to_end(p)
            f = self.files[p]; f.seek(offset); data = f.read(b-a)
            result.append(data)
            if len(data) != b-a:
                break
        return b''.join(result)

    def copy(self, start, size, out):
        while size:
            n = min(size, 4 << 20)
            data = self.read_at(start,n)
            if len(data) != n:
                raise IOError(f'physical payload gap at byte {start+len(data)}')
            out.write(data)
            start += n; size -= n


class View:
    def __init__(self, source, base, end):
        self.source, self.base, self.end = source, base, end
        self.pos = 0

    def seek(self, pos, whence=0):
        self.pos = pos if whence == 0 else self.pos + pos if whence == 1 else self.end + pos
        return self.pos

    def read(self, size):
        data = self.source.read_at(self.base+self.pos, size)
        self.pos += len(data)
        return data
