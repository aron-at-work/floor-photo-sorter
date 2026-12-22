"""Floor Photo Sorter - engine (no GUI). Pure Python, works on Windows and Linux."""
import os, re, io, json, shutil, zipfile, subprocess, sys, tempfile, hashlib
from PIL import Image, ImageOps

IMG_EXT = ('.jpg', '.jpeg', '.png', '.bmp', '.webp', '.tif', '.tiff')

DEFAULTS = {
    # where the watermark is, as % of the image (x0,y0,x1,y1)
    "crop": [20, 0, 100, 24],
    # second, bigger area tried when the first finds nothing
    "fallback_crop": [10, 0, 100, 40],
    "use_fallback": True,
    "upscale": 2.0,
    # rules: regex (case-insensitive). Named groups: p = letter prefix, n = number.
    # "label" = fixed text used when the rule has no p/n groups; "prefix" used when no p group.
    "rules": [
        # Location + level, e.g. "204 - L02" or "Passenger lift lobby - L02" -> folder "204 - L02". Group loc = location text.
        {"name": "Location - L##", "regex": r"(?P<loc>[A-Za-z0-9][A-Za-z0-9 /&.]*?)\s*-\s*(?P<p>[LPB])\s?(?P<n>[0-9OoIli|]{1,2})(?![0-9])", "prefix": "", "label": ""},
        {"name": "L##/P##/B##", "regex": r"(?<![0-9:])(?P<p>[LPB])\s?[-.]?\s?(?P<n>[0-9OoIli|]{1,2})(?![0-9:])", "prefix": "", "label": ""},
        {"name": "level.## / level ##", "regex": r"level\W{0,3}(?P<n>[0-9OoIli|]{1,2})", "prefix": "L", "label": ""},
        {"name": "Ground floor GL", "regex": r"(?<![A-Za-z])GL(?![A-Za-z])", "prefix": "", "label": "GL"},
    ],
    "min_level": 1, "max_level": 60,       # ignore numbers outside this range (misreads)
    "min_conf": 0.55,                      # below this the photo is flagged for review
    "folder_template": "{label}",          # {label}=L04  {num}=04  {prefix}=L
    "unidentified_folder": "Unidentified",
    "parent_folder": "Damac Bay 2 Tower B",
    # export
    "resize_mode": "off",                  # off | stretch | fit
    "resize_w": 1600, "resize_h": 1200,
    "swap_portrait": True,                 # portrait photos use H x W instead
    "jpeg_quality": 90,
    "make_zip": True, "zip_split_mb": 28,
}

def merge_settings(s):
    d = json.loads(json.dumps(DEFAULTS))
    d.update({k: v for k, v in (s or {}).items() if k in d})
    return d

_ocr = None
def get_ocr():
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    return _ocr

# ---------- archives ----------
def find_7z():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = []
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass: cands += [os.path.join(meipass, 'py7zz', 'bin', n) for n in ('7zz.exe', '7z.exe')]
    cands += [os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'tools', n) for n in ('7zz.exe', '7z.exe')]
    for base in (os.path.join(here, '..', 'libs', 'py7zz', 'bin'), os.path.join(here, '..', 'tools')):
        for n in ('7zz.exe', '7z.exe', '7zz', '7z'):
            cands.append(os.path.join(base, n))
    for c in cands:
        if os.path.isfile(c): return c
    for n in ('7zz', '7z', '7za'):
        p = shutil.which(n)
        if p: return p
    return None

def extract(path, dest, log=print):
    os.makedirs(dest, exist_ok=True)
    low = path.lower()
    if low.endswith('.zip'):
        with zipfile.ZipFile(path) as z:
            root = os.path.realpath(dest)
            for m in z.infolist():
                t = os.path.realpath(os.path.join(dest, m.filename))
                if not t.startswith(root + os.sep) and t != root:
                    continue  # skip path traversal
                z.extract(m, dest)
        return
    exe = find_7z()
    if exe:
        r = subprocess.run([exe, 'x', '-y', '-bd', '-o' + dest, path], capture_output=True, text=True,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if r.returncode in (0, 1): return
        log('7-Zip error: ' + (r.stdout + r.stderr)[-300:])
    if shutil.which('unrar') and low.endswith('.rar'):
        subprocess.run(['unrar', 'x', '-y', '-idq', path, dest + os.sep], check=False); return
    raise RuntimeError('Cannot extract ' + os.path.basename(path))

def collect_images(sources, workdir, log=print):
    """sources: list of files/folders (archives, images, folders). Returns sorted list of image paths."""
    imgs = []
    n = 0
    def walk(p):
        for r, _, fs in os.walk(p):
            for f in fs:
                if f.lower().endswith(IMG_EXT): imgs.append(os.path.join(r, f))
    for s in sources:
        if os.path.isdir(s): walk(s)
        elif s.lower().endswith(IMG_EXT): imgs.append(s)
        else:
            n += 1
            d = os.path.join(workdir, f'arc{n}')
            log('Extracting ' + os.path.basename(s))
            extract(s, d, log); walk(d)
    return sorted(imgs)

# ---------- detection ----------
def _crop(img, box, up):
    w, h = img.size
    c = img.crop((int(w*box[0]/100), int(h*box[1]/100), int(w*box[2]/100), int(h*box[3]/100)))
    if up and up != 1: c = c.resize((max(1, int(c.width*up)), max(1, int(c.height*up))), Image.LANCZOS)
    return c

def ocr_lines(crop):
    import numpy as np
    res, _ = get_ocr()(np.array(crop.convert('RGB'))[:, :, ::-1])
    out = []
    for box, text, conf in (res or []):
        ys = [p[1] for p in box]
        out.append((sum(ys)/4, text, float(conf)))
    out.sort()
    return out

_DIG = str.maketrans({'O': '0', 'o': '0', 'I': '1', 'l': '1', 'i': '1', '|': '1'})

def parse_label(lines, s):
    """lines: [(y,text,conf)] -> (label, conf, raw) or None"""
    cands = []
    for _, text, conf in lines:
        for r in s['rules']:
            try: rx = re.compile(r['regex'], re.I)
            except re.error: continue
            for m in rx.finditer(text):
                gd = m.groupdict()
                n = gd.get('n')
                loc = re.sub(r'\s+', ' ', gd.get('loc') or '').strip(' -')
                if n is not None:
                    num = int(n.translate(_DIG)) if n.translate(_DIG).isdigit() else None
                    if num is None or (len(n) < 2 and not n.isdigit()) or not any(ch.isdigit() for ch in n.translate(_DIG)) or not (s['min_level'] <= num <= s['max_level']): continue
                    p = (gd.get('p') or r.get('prefix') or '').upper()
                    label = f"{p}{num:02d}"
                    if loc: label = f"{loc} - {label}"
                else:
                    label = r.get('label') or m.group(0).upper()
                cands.append((label, conf, text))
    if not cands: return None
    cands.sort(key=lambda c: (-(('dubai' in c[2].lower()) or ('sector' in c[2].lower())), -c[1]))
    return cands[0]

def detect(path, s):
    img = ImageOps.exif_transpose(Image.open(path)).convert('RGB')
    tried = [s['crop']] + ([s['fallback_crop']] if s['use_fallback'] else [])
    raw_all = ''
    for box in tried:
        c = _crop(img, box, s['upscale'])
        lines = ocr_lines(c)
        raw_all = ' | '.join(t for _, t, _ in lines)
        hit = parse_label(lines, s)
        if hit: return {'label': hit[0], 'conf': round(hit[1], 3), 'raw': raw_all}
    return {'label': None, 'conf': 0.0, 'raw': raw_all}

def folder_name(label, s):
    m = re.match(r'([A-Za-z]*)(\d*)', label)
    return s['folder_template'].format(label=label, prefix=m.group(1), num=m.group(2))

def sanitize(name):
    return re.sub(r'[<>:"/\\|?*]', '_', name).strip() or 'x'

# ---------- export ----------
def process_image(src, dst, s):
    mode = s['resize_mode']
    if mode == 'off':
        shutil.copy2(src, dst); return
    im = ImageOps.exif_transpose(Image.open(src))
    w, h = s['resize_w'], s['resize_h']
    if s['swap_portrait'] and im.height > im.width and w > h: w, h = h, w
    if mode == 'stretch':
        im = im.resize((w, h), Image.LANCZOS)
    else:
        im.thumbnail((w, h), Image.LANCZOS)
    ext = os.path.splitext(dst)[1].lower()
    if ext in ('.jpg', '.jpeg'):
        im.convert('RGB').save(dst, quality=int(s['jpeg_quality']), optimize=True)
    else:
        im.save(dst)

def export(items, outdir, s, log=print, progress=lambda i, n: None):
    """items: [{'path','level'(str or None)}] -> list of created files/zips"""
    root = os.path.join(outdir, sanitize(s['parent_folder']))
    os.makedirs(root, exist_ok=True)
    counts = {}
    for i, it in enumerate(items):
        lv = it.get('level')
        fn = sanitize(folder_name(lv, s)) if lv else sanitize(s['unidentified_folder'])
        d = os.path.join(root, fn); os.makedirs(d, exist_ok=True)
        base = os.path.basename(it['path']); dst = os.path.join(d, base); k = 1
        while os.path.exists(dst):
            b, e = os.path.splitext(base); dst = os.path.join(d, f'{b}_{k}{e}'); k += 1
        process_image(it['path'], dst, s)
        counts[fn] = counts.get(fn, 0) + 1
        progress(i + 1, len(items))
    made = [root]
    if s['make_zip']:
        limit = s['zip_split_mb'] * 1024 * 1024
        files = []
        for r, _, fs in os.walk(root):
            for f in sorted(fs): files.append(os.path.join(r, f))
        files.sort()
        part, size, z = 1, 0, None
        def newzip():
            nonlocal part
            name = os.path.join(outdir, f"{sanitize(s['parent_folder'])} part{part}.zip"); part += 1
            made.append(name); return zipfile.ZipFile(name, 'w', zipfile.ZIP_STORED)
        z = newzip()
        for f in files:
            sz = os.path.getsize(f)
            if size and size + sz > limit: z.close(); z = newzip(); size = 0
            z.write(f, os.path.relpath(f, outdir)); size += sz
        z.close()
        if part == 2:  # only one part: rename without "part1"
            old = made[-1]; new = os.path.join(outdir, sanitize(s['parent_folder']) + '.zip')
            os.replace(old, new); made[-1] = new
    return counts, made
