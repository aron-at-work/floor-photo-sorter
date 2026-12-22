"""Floor Photo Sorter - local web UI server. Run: python server.py  (opens your browser)."""
import os, sys, json, threading, secrets, tempfile, shutil, subprocess, webbrowser, io, traceback, time, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
FROZEN = getattr(sys, 'frozen', False)
HERE = os.path.dirname(os.path.abspath(__file__))
RES = getattr(sys, '_MEIPASS', HERE)   # where bundled files (index.html) live
sys.path.insert(0, HERE)
import engine
from PIL import Image, ImageOps

BASE = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN else os.path.abspath(os.path.join(HERE, '..'))
PRESETS = os.path.join(BASE, 'presets'); os.makedirs(PRESETS, exist_ok=True)
WORK_ROOT = os.path.join(tempfile.gettempdir(), 'FloorPhotoSorter_work')   # local temp, not OneDrive-synced
WORK = {'dir': None}
TOKEN = secrets.token_urlsafe(16)
if sys.stdout is None or sys.stderr is None:   # started with pythonw (no console): log to a file
    _lf = open(os.path.join(BASE, 'log.txt'), 'a', buffering=1, encoding='utf-8')
    sys.stdout = sys.stdout or _lf; sys.stderr = sys.stderr or _lf
PING = {'last': 0.0, 'bye': 0.0}
JOB = {'phase': 'idle', 'i': 0, 'n': 0, 'log': [], 'results': [], 'error': None, 'made': None, 'counts': None}
LOCK = threading.Lock()

def log(m):
    with LOCK: JOB['log'].append(str(m)); JOB['log'] = JOB['log'][-200:]

def win_dialog(kind):
    if os.name != 'nt': raise RuntimeError('File dialogs are Windows-only; type the path instead.')
    if kind == 'files':
        ps = ("Add-Type -AssemblyName System.Windows.Forms;$d=New-Object System.Windows.Forms.OpenFileDialog;"
              "$d.Multiselect=$true;$d.Filter='Archives and photos|*.zip;*.rar;*.7z;*.jpg;*.jpeg;*.png;*.webp|All files|*.*';"
              "if($d.ShowDialog() -eq 'OK'){$d.FileNames -join \"`n\"}")
    else:
        ps = ("Add-Type -AssemblyName System.Windows.Forms;$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
              "if($d.ShowDialog() -eq 'OK'){$d.SelectedPath}")
    r = subprocess.run(['powershell', '-NoProfile', '-STA', '-Command', ps], capture_output=True, text=True,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]

def do_scan(sources, s):
    try:
        with LOCK: JOB.update(phase='extracting', i=0, n=0, log=[], results=[], error=None, made=None)
        old = WORK['dir']
        if old: shutil.rmtree(old, ignore_errors=True)
        os.makedirs(WORK_ROOT, exist_ok=True)
        WORK['dir'] = tempfile.mkdtemp(dir=WORK_ROOT)   # fresh unique folder every scan, no clash with leftovers
        imgs = engine.collect_images(sources, WORK['dir'], log)
        with LOCK: JOB.update(phase='reading', n=len(imgs))
        res = []
        for i, p in enumerate(imgs):
            try: r = engine.detect(p, s)
            except Exception as e: r = {'label': None, 'conf': 0, 'raw': 'error: %s' % e}
            flag = 'ok' if (r['label'] and r['conf'] >= s['min_conf']) else ('low' if r['label'] else 'none')
            res.append({'idx': i, 'path': p, 'name': os.path.basename(p), 'label': r['label'], 'conf': r['conf'], 'raw': r['raw'], 'flag': flag})
            with LOCK: JOB['i'] = i + 1; JOB['results'] = res
        with LOCK: JOB['phase'] = 'done'
        log('Read %d photos.' % len(imgs))
    except Exception as e:
        traceback.print_exc()
        with LOCK: JOB.update(phase='error', error=str(e))

def do_export(items, outdir, s):
    try:
        with LOCK: JOB.update(phase='exporting', i=0, n=len(items), error=None)
        def prog(i, n):
            with LOCK: JOB['i'] = i
        counts, made = engine.export(items, outdir, s, log, prog)
        with LOCK: JOB.update(phase='exported', counts=counts, made=made)
    except Exception as e:
        traceback.print_exc()
        with LOCK: JOB.update(phase='error', error=str(e))

def crop_png(path, s):
    im = ImageOps.exif_transpose(Image.open(path)).convert('RGB')
    b = s['fallback_crop'] if s.get('use_fallback') else s['crop']
    w, h = im.size
    c = im.crop((int(w*b[0]/100), int(h*b[1]/100), int(w*b[2]/100), int(h*b[3]/100)))
    c.thumbnail((520, 220)); buf = io.BytesIO(); c.save(buf, 'JPEG', quality=80); return buf.getvalue()

def photo_jpg(path):
    im = ImageOps.exif_transpose(Image.open(path)).convert('RGB'); im.thumbnail((1100, 1100))
    buf = io.BytesIO(); im.save(buf, 'JPEG', quality=82); return buf.getvalue()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype='application/json'):
        if isinstance(body, (dict, list)): body = json.dumps(body).encode()
        elif isinstance(body, str): body = body.encode()
        self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store'); self.end_headers(); self.wfile.write(body)
    def _ok(self):
        q = urllib.parse.urlparse(self.path); qs = urllib.parse.parse_qs(q.query)
        return q.path, qs, (qs.get('t', [''])[0] == TOKEN or self.headers.get('X-Token') == TOKEN)
    def do_GET(self):
        path, qs, ok = self._ok()
        if path == '/':
            if not ok: return self._send(403, 'Open the app with Start.bat', 'text/plain')
            return self._send(200, open(os.path.join(RES, 'index.html'), encoding='utf-8').read().replace('__TOKEN__', TOKEN), 'text/html; charset=utf-8')
        if not ok: return self._send(403, {'error': 'forbidden'})
        try:
            if path == '/api/job':
                with LOCK: return self._send(200, dict(JOB))
            if path == '/api/defaults': return self._send(200, engine.DEFAULTS)
            if path == '/api/presets':
                return self._send(200, sorted(f[:-5] for f in os.listdir(PRESETS) if f.endswith('.json')))
            if path == '/api/preset':
                n = os.path.basename(qs['name'][0]); return self._send(200, json.load(open(os.path.join(PRESETS, n + '.json'))))
            if path in ('/api/crop', '/api/photo'):
                i = int(qs['i'][0])
                with LOCK: p = JOB['results'][i]['path']
                if path == '/api/photo': return self._send(200, photo_jpg(p), 'image/jpeg')
                s = engine.merge_settings(json.loads(qs.get('s', ['{}'])[0]))
                return self._send(200, crop_png(p, s), 'image/jpeg')
            self._send(404, {'error': 'not found'})
        except Exception as e: self._send(500, {'error': str(e)})
    def do_POST(self):
        path, qs, ok = self._ok()
        if not ok: return self._send(403, {'error': 'forbidden'})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0)) or 0) or b'{}')
            if path == '/api/pick': return self._send(200, win_dialog(body['kind']))
            if path == '/api/scan':
                if JOB['phase'] in ('extracting', 'reading', 'exporting'): return self._send(409, {'error': 'busy'})
                s = engine.merge_settings(body['settings'])
                threading.Thread(target=do_scan, args=(body['sources'], s), daemon=True).start(); return self._send(200, {'ok': 1})
            if path == '/api/test':   # re-read a single photo with the current settings
                s = engine.merge_settings(body['settings'])
                with LOCK: p = JOB['results'][int(body['i'])]['path']
                return self._send(200, engine.detect(p, s))
            if path == '/api/export':
                s = engine.merge_settings(body['settings'])
                with LOCK: res = JOB['results']
                items = [{'path': res[x['idx']]['path'], 'level': x['level'] or None} for x in body['items']]
                threading.Thread(target=do_export, args=(items, body['outdir'], s), daemon=True).start(); return self._send(200, {'ok': 1})
            if path == '/api/preset':
                n = os.path.basename(body['name']).strip()
                if not n: raise ValueError('name?')
                json.dump(body['settings'], open(os.path.join(PRESETS, n + '.json'), 'w'), indent=1); return self._send(200, {'ok': 1})
            if path == '/api/open':
                d = body['path']
                if os.name == 'nt' and os.path.isdir(d): os.startfile(d)
                return self._send(200, {'ok': 1})
            if path == '/api/ping': PING['last'] = time.time(); PING['bye'] = 0.0; return self._send(200, {'ok': 1})
            if path == '/api/bye': PING['bye'] = time.time(); return self._send(200, {'ok': 1})
            if path == '/api/quit': self._send(200, {'ok': 1}); threading.Thread(target=lambda: (time.sleep(.3), os._exit(0))).start(); return
            self._send(404, {'error': 'not found'})
        except Exception as e:
            traceback.print_exc(); self._send(500, {'error': str(e)})

def find_browser():
    for env in ('ProgramFiles(x86)', 'ProgramFiles', 'LocalAppData'):
        b = os.environ.get(env)
        if not b: continue
        for rel in (r'Microsoft\Edge\Application\msedge.exe', r'Google\Chrome\Application\chrome.exe', r'BraveSoftware\Brave-Browser\Application\brave.exe'):
            f = os.path.join(b, rel)
            if os.path.isfile(f): return f
    return None

def open_window(url):
    b = find_browser() if os.name == 'nt' else None
    if b:
        prof = os.path.join(BASE, 'browser_profile')
        subprocess.Popen([b, '--app=' + url, '--user-data-dir=' + prof, '--window-size=1280,900', '--no-first-run',
                          '--no-default-browser-check', '--disable-extensions'])
    else:
        webbrowser.open(url)

def watchdog():
    while True:
        time.sleep(2)
        if JOB['phase'] in ('extracting', 'reading', 'exporting'): continue
        now = time.time()
        if PING['bye'] and now - PING['bye'] > 8: os._exit(0)
        if PING['last'] and now - PING['last'] > 180: os._exit(0)

def selftest():
    out = []
    try:
        from PIL import ImageDraw, ImageFont
        im = Image.new('RGB', (1200, 800), (90, 90, 90)); d = ImageDraw.Draw(im)
        f = ImageFont.load_default(size=60)
        d.text((700, 40), '15 Dec 2026 4:14:06 pm', fill='white', font=f); d.text((700, 120), 'L04 Dubai sector', fill='white', font=f)
        p = os.path.join(BASE, 'selftest.png'); im.save(p)
        r = engine.detect(p, engine.merge_settings({})); out.append('detect=%r' % (r,))
        out.append('7z=%s' % engine.find_7z())
        ok = r['label'] == 'L04' and engine.find_7z()
        out.append('OK' if ok else 'FAIL')
    except Exception:
        out.append('FAIL ' + traceback.format_exc())
    open(os.path.join(BASE, 'selftest.txt'), 'w').write('\n'.join(out))

def main():
    shutil.rmtree(WORK_ROOT, ignore_errors=True)   # leftovers from a previous run
    if '--selftest' in sys.argv: return selftest()
    srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
    url = 'http://127.0.0.1:%d/?t=%s' % (srv.server_address[1], TOKEN)
    print('Floor Photo Sorter running. If the browser does not open, paste this:\n' + url + '\nClose this window to quit.')
    threading.Thread(target=watchdog, daemon=True).start()
    if '--no-browser' not in sys.argv: open_window(url)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    shutil.rmtree(WORK_ROOT, ignore_errors=True)

if __name__ == '__main__': main()
