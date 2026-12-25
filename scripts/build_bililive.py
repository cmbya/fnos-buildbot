"""Fixed upstream source build, relocatable runtime, strict CI gates."""
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import time
import urllib.request
import urllib.error
import zipfile
from build_source import run

ROOT = Path(__file__).resolve().parent


def sha(p):
    h = hashlib.sha256()
    with p.open('rb') as f:
        for b in iter(lambda: f.read(1048576), b''):
            h.update(b)
    return h.hexdigest()


def replace(p, old, new):
    text = p.read_text()
    if text.count(old) != 1:
        raise RuntimeError(f'Patch anchor changed: {p}: {old}')
    p.write_text(text.replace(old, new))


def patch_time(source):
    manager = source / 'packages/liveManager/src/manager.ts'
    helper = (ROOT / 'bililive-time.cjs').read_text().replace('exports.allowed = function allowed(range, date = new Date())', 'export function fnosAllowed(range: any, date = new Date())').replace('const parse = x =>', 'const parse = (x: any) =>')
    (manager.parent / 'fnos-time.ts').write_text(helper)
    text = manager.read_text()
    manager.write_text('import { fnosAllowed } from "./fnos-time.js";\n' + text)
    # Upstream 4.4.0 corrected the inverted manual-start condition. Support
    # both known layouts, while keeping our strict Beijing time helper.
    anchors = (
        'if (!ignoreDataLimit && isBetweenTimeRange(recorder.handleTime)) return;',
        'if (!ignoreDataLimit && !isBetweenTimeRange(recorder.handleTime)) return;',
    )
    counts = [text.count(anchor) for anchor in anchors]
    if sum(counts) != 1:
        raise RuntimeError(f'Patch anchor changed: {manager}: manual recording time condition {counts}')
    replace(manager, anchors[counts.index(1)], 'if (!ignoreDataLimit && !fnosAllowed(recorder.handleTime)) return;')
    replace(manager, 'const { ignoreDataLimit = true } = iOpts;', 'const { ignoreDataLimit = false } = iOpts;')
    replace(manager, '.filter((r) => r.providerId === "Bilibili"))', '.filter((r) => r.providerId === "Bilibili")\n        .filter((r) => fnosAllowed(r.handleTime)))')
    replace(manager, '.filter((r) => isBetweenTimeRange(r.handleTime))', '.filter((r) => fnosAllowed(r.handleTime))')
    replace(manager, '  isBetweenTimeRange,\n', '')
    replace(manager, 'setTimeout(() => {\n            recorder.checkLiveStatusAndRecord({', 'setTimeout(() => {\n            if (!fnosAllowed(recorder.handleTime)) return;\n            recorder.checkLiveStatusAndRecord({')
    # Exercise actual compiled manager methods with a network-free fake recorder.
    test = source / 'fnos-time-test.cjs'
    test.write_text('''const assert = require('node:assert/strict');
const {allowed} = require('./fnos-time.cjs');
for (const [range,date,want] of [
 [['10:00','11:00'],'2026-01-01T02:30:00Z',true],
 [['10:00','11:00'],'2026-01-01T03:01:00Z',false],
 [['22:00','02:00'],'2026-01-01T17:00:00Z',true],
 [['22:00','02:00'],'2026-01-01T07:00:00Z',false],
 [['00:00','00:00'],'2026-01-01T07:00:00Z',true],
 [['25:00','26:00'],'2026-01-01T07:00:00Z',false],
 [undefined,'2026-01-01T07:00:00Z',true]]) assert.equal(allowed(range,new Date(date)),want);
(async()=>{
 const {createRecorderManager: createManager} = await import('./packages/liveManager/lib/manager.js');
 const m=createManager({providers:[]}); let calls=0;
 const now=new Date();const hour=Number(new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',hourCycle:'h23'}).format(now));
 const text=h=>String(h%24).padStart(2,'0')+':00:00';
 const r={id:'fake',handleTime:[text(hour+2),text(hour+3)],checkLiveStatusAndRecord:async()=>{calls++}};
 m.recorders.push(r); await m.startRecord('fake'); assert.equal(calls,0);
 r.handleTime=['00:00','00:00']; await m.startRecord('fake'); assert.equal(calls,1);
 console.log('TIME PASS: compiled startRecord blocks outside, permits inside; Beijing/overnight/malformed cases pass');
})().catch(e=>{console.error(e);process.exit(1)});
''')
    shutil.copy2(ROOT / 'bililive-time.cjs', source / 'fnos-time.cjs')


def mesio_asset(source):
    path = source / 'scripts/install-bin.js'
    script = path.read_text(encoding='utf-8')

    def field(pattern, data, label):
        matches = re.findall(pattern, data, re.M | re.S)
        if len(matches) != 1:
            raise RuntimeError(f'{path}: expected one Mesio {label}, found {len(matches)}')
        return matches[0]

    body = field(r'^\s*async\s+function\s+downloadMesio\s*\(\s*\)\s*\{(.*?)^\}', script, 'function')
    tag = field(r"""^\s*(?:const|let)\s+version\s*=\s*['"](mesio-v\d+\.\d+\.\d+(?:-[\w.-]+)?)['"]""", body, 'tag')
    assets = field(r'\bmesioAssets\s*=\s*\{([^{}]*)\}', body, 'asset map')
    name = field(r"""['"]linux-x64['"]\s*:\s*['"](mesio-[a-zA-Z0-9_.-]+)['"]""", assets, 'linux-x64 filename')
    print('Mesio dependency:', tag, name, flush=True)
    return tag, name


FONT_NAMES = ('NotoSansSC-Regular.ttf', 'NotoEmoji-Regular.ttf')


def release_assets(source):
    """Read Linux x64 pins from the checked-out release without executing JS or shell."""
    script = (source / 'scripts/install-bin.js').read_text(encoding='utf-8')
    docker = (source / 'docker/Dockerfile').read_text(encoding='utf-8')
    docker = '\n'.join(line for line in docker.splitlines() if not line.lstrip().startswith('#'))
    base = 'renmu123/biliLive-tools'
    pins = {'mesio': ('hua0512/rust-srec', *mesio_asset(source))}

    def one(pattern, data, label):
        values = re.findall(pattern, data, re.M | re.S)
        if len(values) != 1:
            raise RuntimeError(f'Expected one upstream {label}, found {len(values)}')
        return values[0]

    def body(tool):
        return one(r'^async\s+function\s+download' + tool + r'\s*\(\s*\)\s*\{(.*?)^\}', script, tool)

    def prefix(repo):
        return re.escape(f'https://github.com/{repo}/releases/download/')

    for tool, repo, arch in (
        ('BaseBinary', base, 'x64'),
        ('BililiveRecorder', 'renmu123/BililiveRecorder', 'x64'),
        ('DanmakuFactory', 'renmu123/DanmakuFactory', 'x86_64'),
    ):
        code = body(tool)
        tag = one(prefix(repo) + r'([\w.-]+)/\$\{filename\}', code, tool + ' tag')
        template = one(r'^\s*const\s+filename\s*=\s*`([^`]+\.zip)`', code, tool + ' archive')
        name = template.replace('${process.platform}', 'linux').replace('${platform}', 'linux')
        name = name.replace('${process.arch}', arch).replace('${arch}', arch)
        if not re.fullmatch(r'[\w.-]*linux-' + arch + r'[\w.-]*\.zip', name):
            raise RuntimeError(f'Unexpected {tool} Linux archive: {name}')
        pins[tool] = repo, tag, name

    audio = body('AudioWaveform')
    version = one(r"""^\s*const\s+version\s*=\s*['"]([\w.-]+)['"]""", audio, 'audiowaveform version')
    template = one(r'const\s+filename\s*=\s*`(audiowaveform_[^`]+)`', audio, 'Debian filename')
    name = template.replace('${version}', version).replace('${arch}', 'amd64')
    if not re.fullmatch(r'audiowaveform_[\w.-]+_amd64', name) or '${baseUrl}/${filename}.deb' not in audio:
        raise RuntimeError('Unexpected audiowaveform Debian package format')
    pins['audio'] = 'bbc/audiowaveform', version, name + '.deb'

    def docker_pin(repo, filename):
        tag, name = one(prefix(repo) + r'([\w.-]+)/(' + filename + r')(?=[\s;"\x27]|$)', docker, filename)
        return repo, tag, name

    for exe, repo in [('BaiduPCS-Go', 'qjfoidnh/BaiduPCS-Go'), ('aliyunpan', 'tickstep/aliyunpan')]:
        pins[exe] = docker_pin(repo, re.escape(exe) + r'-[\w.-]+-linux-amd64\.zip')
    for font in FONT_NAMES:
        pins[font] = docker_pin(base, re.escape(font))
    return pins


class ReleaseUnavailable(RuntimeError):
    """An upstream release or its requested asset is missing (not a bad checksum)."""


def fetch(request, consume):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return consume(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ReleaseUnavailable(f'HTTP 404: {request.full_url}') from exc
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == 3:
                raise RuntimeError(f'HTTP {exc.code}: {request.full_url}') from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, IncompleteRead):
            if attempt == 3:
                raise
        print(f'Retry {attempt + 1}/3: {request.full_url}', flush=True)
        time.sleep(2 ** attempt)


def download(url, dest, provenance):
    print('DOWNLOAD', url, flush=True)
    match = re.fullmatch(r'https://github.com/([^/]+/[^/]+)/releases/download/([^/]+)/([^/]+)', url)
    if not match:
        raise ValueError('Unexpected release URL: ' + url)
    repo, tag, name = match.groups()
    request = urllib.request.Request(
        f'https://api.github.com/repos/{repo}/releases/tags/{tag}',
        headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'User-Agent': 'fnos-buildbot'})
    assets = fetch(request, json.load)['assets']
    asset = next((a for a in assets if a['name'] == name), None)
    if not asset:
        raise ReleaseUnavailable('Missing release asset: ' + url)

    def save(response):
        with dest.open('wb') as output:
            shutil.copyfileobj(response, output)
        if dest.stat().st_size < asset['size']:
            raise ConnectionError('Incomplete download: ' + url)

    fetch(urllib.request.Request(url), save)
    digest = sha(dest)
    if asset['size'] != dest.stat().st_size or (asset.get('digest') and asset['digest'] != 'sha256:' + digest):
        raise RuntimeError('Asset integrity mismatch: ' + url)
    provenance.append({'url': url, 'sha256': digest, 'size': dest.stat().st_size})


# Exact recovery pins, NOT versions selected for new upstream builds.
# Historical CI: actions/runs/49012536711/job/150755073064.
# Only files actually staged by the 4.3.0 builder are recovered. The original
# archive checksums are compared to BUILD.json, not to the extracted binaries.
RECOVERY_FPK = {
    'url': 'https://github.com/cmbya/FnDepot/releases/download/2026.12.13/biliLive-tools_4.3.0_fnOS_x86.fpk',
    'sha256': '79f6bf13a55573dbf66fc0fa026d609eab8314cd25a758f710f92c98e5233c4d',
    'size': 314368168,
    'commit': 'bc7001c6d458be1fb961a00b3e13c626ab952d80',
    'version': '4.3.0',
}

RECOVERY_ASSETS = {
    'BaseBinary': (
        'https://github.com/renmu123/biliLive-tools/releases/download/0.2.1/linux-x64-2.5.0.zip',
        '0d37fb90170acc88ee75b6c73055d52abba93ba87ff375f194d8aa81840ac6aa', 98061378,
        ('bin/ffmpeg', 'bin/ffprobe'),
    ),
    'DanmakuFactory': (
        'https://github.com/renmu123/DanmakuFactory/releases/download/v2.1.2/DanmakuFactory-linux-x86_64-CLI.zip',
        '6360efbbc3be86861ae5ad9b8b50580bc237b061f27fa95125b4620893221901', 300627,
        ('bin/DanmakuFactory',),
    ),
    'NotoSansSC-Regular.ttf': (
        'https://github.com/renmu123/biliLive-tools/releases/download/0.2.1/NotoSansSC-Regular.ttf',
        '5cf8b2a0576d5680284ab03a7a8219499d59bbe981a79bb3dc0031f251c39736', 10560616,
        ('fonts/NotoSansSC-Regular.ttf',),
    ),
    'NotoEmoji-Regular.ttf': (
        'https://github.com/renmu123/biliLive-tools/releases/download/0.2.1/NotoEmoji-Regular.ttf',
        'cd07743a4c93d8da929afdd28c1d368f11da478a1093146a13610081c2a58440', 880860,
        ('fonts/NotoEmoji-Regular.ttf',),
    ),
}


def recover_release_assets(missing, work, provenance):
    """Recover exact assets only, from one SHA256-pinned, previously built FPK."""
    pin = RECOVERY_FPK
    package = work / 'recovery.fpk'
    originals = {}
    targets = {}
    resolved = {}
    for key, url in missing.items():
        expected_url, digest, size, members = RECOVERY_ASSETS[key]
        if url != expected_url:
            raise RuntimeError('Unapproved recovery URL: ' + url)
        originals[key] = {'url': url, 'sha256': digest, 'size': size}
        directory = work / key / 'recovered'
        directory.mkdir()
        for member in members:
            targets['native/bundle/' + member] = (key, directory / Path(member).name)
        resolved[key] = directory if len(members) > 1 else directory / Path(members[0]).name
    print('RECOVERY: upstream assets unavailable; using SHA256-pinned prior FPK',
          ', '.join(missing), flush=True)
    fpk_record = []
    download(pin['url'], package, fpk_record)
    if package.stat().st_size != pin['size'] or sha(package) != pin['sha256']:
        raise RuntimeError('Recovery FPK does not match the historical SHA256/size')
    meta = None
    payload_seen = False
    recovered = set()
    # Stream both gzip layers; never extract the old FPK or accept symlinks.
    with tarfile.open(package, 'r|gz') as outer:
        for member in outer:
            if member.name.removeprefix('./') != 'app.tgz':
                continue
            if payload_seen or not member.isfile():
                raise RuntimeError('Recovery FPK has invalid/duplicate app.tgz')
            payload_seen = True
            with outer.extractfile(member) as stream, tarfile.open(fileobj=stream, mode='r|gz') as inner:
                for entry in inner:
                    name = entry.name.removeprefix('./')
                    if name == 'native/BUILD.json':
                        if meta is not None or not entry.isfile() or not 0 < entry.size <= 1048576:
                            raise RuntimeError('Invalid recovery BUILD.json')
                        with inner.extractfile(entry) as data:
                            meta = json.load(data)
                    elif name in targets:
                        if name in recovered or not entry.isfile() or not 0 < entry.size <= 256 * 1024 * 1024:
                            raise RuntimeError('Invalid/duplicate recovery member: ' + name)
                        _, target = targets[name]
                        with inner.extractfile(entry) as data, target.open('wb') as output:
                            shutil.copyfileobj(data, output)
                        recovered.add(name)
    if (not isinstance(meta, dict) or meta.get('repo') != 'renmu123/biliLive-tools'
            or meta.get('tag') != pin['version'] or meta.get('version') != pin['version']
            or meta.get('commit') != pin['commit'] or recovered != set(targets)):
        raise RuntimeError('Recovery FPK metadata or member inventory mismatch')
    for original in originals.values():
        if [item for item in meta.get('dependencies', []) if item.get('url') == original['url']] != [original]:
            raise RuntimeError('Recovery FPK provenance mismatch: ' + original['url'])
    records = {key: [] for key in missing}
    for name, (key, target) in targets.items():
        with target.open('rb') as data:
            header = data.read(20)
        if name.startswith('native/bundle/bin/'):
            if header[:6] != b'\x7fELF\x02\x01' or header[18:20] != b'\x3e\x00':
                raise RuntimeError('Recovered tool is not little-endian x86_64 ELF: ' + name)
            target.chmod(0o755)
        else:
            original = originals[key]
            if target.stat().st_size != original['size'] or sha(target) != original['sha256']:
                raise RuntimeError('Recovered font does not match its original asset digest: ' + name)
        records[key].append({'member': 'app.tgz:' + name, 'sha256': sha(target), 'size': target.stat().st_size})
    for key, original in originals.items():
        provenance.append({
            **fpk_record[0],
            'recovery': 'verified-fpk-members',
            'requested_url': original['url'],
            'historical_original_archive': original,
            'members': records[key],
        })
        print('RECOVERY PASS:', key, json.dumps(records[key]), flush=True)
    return resolved


def preload_release_assets(pins, work, provenance):
    """Fetch and verify every required GitHub binary before expensive compilation."""
    downloads = work / 'release-assets'
    downloads.mkdir()
    resolved = {}
    missing = {}
    for key, (repo, tag, name) in pins.items():
        directory = downloads / key
        directory.mkdir()
        url = f'https://github.com/{repo}/releases/download/{tag}/{name}'
        dest = directory / name
        try:
            download(url, dest, provenance)
        except ReleaseUnavailable:
            # Never switch versions or mask integrity, authentication or network errors.
            if key not in RECOVERY_ASSETS or url != RECOVERY_ASSETS[key][0]:
                raise
            missing[key] = url
        else:
            resolved[key] = dest
    if missing:
        resolved.update(recover_release_assets(missing, downloads, provenance))
    print('DEPENDENCIES PASS: all required GitHub assets resolved and verified', flush=True)
    return resolved


def install_cpu_backend(backend):
    env = dict(os.environ, ONNXRUNTIME_NODE_INSTALL_CUDA='skip')
    run(['npm','install','--omit=dev','--no-audit','--no-fund'], backend, env=env)
    # The npm package ships multiple platforms. Stage only Linux x64 for this FPK.
    for ort in backend.glob('node_modules/**/onnxruntime-node/bin'):
        targets = list(ort.glob('napi-v*/linux/x64/onnxruntime_binding.node'))
        if not any(binding.is_file() for binding in targets):
            raise RuntimeError(f'Missing Linux x64 ONNX binding in {ort}')
        for napi in ort.glob('napi-v*'):
            for platform in napi.iterdir():
                if not platform.is_dir():
                    continue
                if platform.name != 'linux':
                    shutil.rmtree(platform)
                    continue
                for arch in platform.iterdir():
                    if arch.is_dir() and arch.name != 'x64':
                        shutil.rmtree(arch)
        for provider in ('cuda', 'tensorrt'):
            for path in ort.rglob(f'libonnxruntime_providers_{provider}.so*'):
                print('Removing optional GPU provider', path, flush=True)
                path.unlink()


def bundle_yamnet(source, bundle, provenance):
    docker = (source / 'docker/Dockerfile').read_text(encoding='utf-8')
    upstream = source / 'packages/shared/src/musicDetector/yamnet'
    urls = set(re.findall(
        r'--output\s+yamnet\.onnx\s+(https://huggingface\.co/[\w.-]+/[\w.-]+/resolve/[0-9a-f]{7,64}/yamnet\.onnx)(?=\s|$)',
        docker))
    hashes = set(re.findall(r'([0-9a-f]{64})\s+yamnet\.onnx\b', docker))
    expected = re.findall(r"""MODEL_SHA256\s*=\s*['"]([0-9a-f]{64})['"]""",
                          (upstream / 'model.ts').read_text(encoding='utf-8'))
    if len(urls) != 1 or len(expected) != 1 or hashes != set(expected):
        raise RuntimeError('Missing or conflicting YAMNet pins in Dockerfile and model.ts')
    url = urls.pop()
    models = bundle / 'models'
    models.mkdir()
    target = models / 'yamnet.onnx'
    shutil.copy2(upstream / 'MODEL-LICENSE', models / 'LICENSE')

    def save(response):
        with target.open('wb') as output:
            shutil.copyfileobj(response, output)
        if sha(target) != expected[0]:
            target.unlink()
            raise ConnectionError('YAMNet SHA256 mismatch: ' + url)

    print('DOWNLOAD', url, flush=True)
    fetch(urllib.request.Request(url), save)
    provenance.append({'url': url, 'sha256': expected[0], 'size': target.stat().st_size})
    return expected[0]


def test_backend(bundle, dependencies):
    # Isolate each probe so one broken native binding cannot hide other failures.
    script = """
const name = process.argv[1];
(async () => {
    const mod = await import(name);
    if (name === 'better-sqlite3') {
        const db = new mod.default(':memory:');
        db.exec('CREATE TABLE abi_test(x)');
        db.close();
    } else if (name === '@napi-rs/canvas') {
        (mod.default || mod).createCanvas(10, 10);
    }
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    failed = []
    for name in dependencies:
        try:
            subprocess.run([str((bundle / 'node/bin/node').resolve()), '-e', script, name],
                           cwd=bundle / 'backend', timeout=60, check=True,
                           env=dict(os.environ, LD_LIBRARY_PATH=str(bundle / 'lib')))
            print('MODULE PASS', name, flush=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            print('MODULE FAIL', name, error, flush=True)
            failed.append(name)
    if failed:
        raise RuntimeError('Failed production modules: ' + ', '.join(failed))


def test_installed_yamnet(runtime, digest):
    config = json.loads((runtime / 'config.json').read_text())
    model = Path(config['yamnetModelPath'])
    if model != runtime / 'models/yamnet.onnx' or sha(model) != digest:
        raise RuntimeError('Installed YAMNet path or digest mismatch')
    script = """
const ort = require('onnxruntime-node');
async function check() {
    const session = await ort.InferenceSession.create(process.argv[1], {
        executionProviders: ['cpu'], intraOpNumThreads: 2, interOpNumThreads: 1
    });
    try {
        // One receptive window of 16 kHz mono PCM, matching upstream analyze.ts.
        const x = new ort.Tensor('float32', new Float32Array(15600), [15600]);
        const out = await session.run({[session.inputNames[0]]: x});
        const scores = Object.values(out).filter(t => t.dims.length === 2 && t.dims[1] === 521);
        if (scores.length !== 1 || ![1, 2].includes(scores[0].dims[0]) ||
            scores[0].type !== 'float32' || !scores[0].data.every(Number.isFinite))
            throw new Error('Unexpected YAMNet scores');
        console.log('YAMNet CPU inference PASS', scores[0].dims);
    } finally {
        await session.release();
    }
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run([str(runtime / 'node/bin/node'), '-e', script, str(model)],
                   cwd=runtime / 'backend', env=dict(os.environ, LD_LIBRARY_PATH=str(runtime / 'lib')),
                   timeout=90, check=True)


def test_onnx_cpu(bundle, backend, lib):
    script = """
const ort = require('onnxruntime-node');
// ONNX IR 8, opset 13: Identity(x: float[1]) -> y: float[1].
const model = Buffer.from('08083a390a100a017812017922084964656e7469747912036370755a0f0a0178120a0a08080112040a020801620f0a0179120a0a08080112040a0208014202100d', 'hex');
async function check() {
    const session = await ort.InferenceSession.create(model, {executionProviders: ['cpu']});
    try {
        const x = new ort.Tensor('float32', Float32Array.of(42), [1]);
        const {y} = await session.run({x});
        if (y.data[0] !== 42) throw new Error('ONNX CPU result mismatch');
        console.log('ONNX CPU inference PASS');
    } finally {
        await session.release();
    }
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run([str((bundle / 'node/bin/node').resolve()), '-e', script],
                   cwd=backend, env=dict(os.environ, LD_LIBRARY_PATH=str(lib)),
                   timeout=60, check=True)


def build(app, source, stage, work):
    commit=subprocess.check_output(['git','-c','safe.directory='+str(source),'rev-parse','HEAD'],cwd=source,text=True).strip()
    assert commit == app['source_sha']
    pins = release_assets(source)
    node_version=(source/'.node-version').read_text().strip()
    actual=subprocess.check_output(['node','--version'],text=True).strip()
    assert actual == node_version, (actual,node_version)
    print('Bundled runtime',actual,'ABI',subprocess.check_output(['node','-p','process.versions.modules'],text=True),flush=True)
    bundle=stage/'app/native/bundle'; bundle.mkdir(parents=True)
    provenance=[]
    run(['python3',str(ROOT/'test_bililive_dependencies.py')],source)
    assets=preload_release_assets(pins, work, provenance)
    model_digest = bundle_yamnet(source, bundle, provenance)
    run(['python3',str(ROOT/'test_bililive_login.py'),str(source)],source)
    patch_time(source)
    from patch_bililive_login import patch as patch_login
    patch_login(source)
    from patch_bililive_bark import patch as patch_bark
    patch_bark(source)
    run(['pnpm','install','--frozen-lockfile','--ignore-scripts'],source)
    run(['pnpm','run','build:base'],source)
    run(['node','fnos-time-test.cjs'],source)
    env=dict(os.environ,VITE_FULLSTACK='true',VITE_DEFAULT_SERVER='')
    run(['pnpm','--filter','biliLive-tools','build:webui'],source,env=env)
    run(['pnpm','--filter','bililive-cli','build'],source)
    run(['node','scripts/removeDev.js'],source/'packages/CLI')
    backend=bundle/'backend'; shutil.copytree(source/'packages/CLI/lib',backend)
    package=json.loads((source/'packages/CLI/package.json').read_text())
    # Resolve runtime deps against the same frozen workspace lock, not fresh semver.
    importer=(source/'pnpm-lock.yaml').read_text().split('  packages/CLI:')[1].split('\n  packages/')[0]
    for name in package['dependencies']:
        match=re.search(r'(?m)^      [\'"]?'+re.escape(name)+r'[\'"]?:\n        specifier:.*\n        version: ([^\s(]+)',importer)
        if not match: raise RuntimeError('Cannot pin production dependency '+name)
        package['dependencies'][name]=match[1].strip("'\"")
    package.pop('optionalDependencies',None)
    (backend/'package.json').write_text(json.dumps(package,indent=2))
    install_cpu_backend(backend)
    # better-sqlite3 distributes prebuilds for every OS/CPU in one npm package.
    # Retain precisely the Linux x64 target, not unused ARM/musl artifacts.
    for p in (backend/'node_modules/better-sqlite3/prebuilds').glob('*'):
        if p.name != 'linux-x64.node':
            if p.is_dir(): shutil.rmtree(p)
            else: p.unlink()
    shutil.copytree(source/'packages/app/out/renderer',bundle/'webui')
    (bundle/'node/bin').mkdir(parents=True)
    shutil.copy2('/usr/local/bin/node',bundle/'node/bin/node')
    tools=bundle/'bin';tools.mkdir()
    def get(key):
        return assets[key]
    def unzip(archive,target):
        with zipfile.ZipFile(archive) as z:
            for n in z.namelist():
                if n.startswith('/') or '..' in Path(n).parts: raise RuntimeError('Unsafe tool archive')
            z.extractall(target)
    base_binary = get('BaseBinary')
    if base_binary.is_dir():
        shutil.copytree(base_binary,bundle/'resources')
    else:
        unzip(base_binary,bundle/'resources')
    for p in (bundle/'resources').rglob('*'):
        if p.is_file() and p.name in ('ffmpeg','ffprobe'): shutil.copy2(p,tools/p.name)
    shutil.rmtree(bundle/'resources')
    shutil.copy2(get('mesio'),tools/'mesio')
    unzip(get('BililiveRecorder'),tools)
    danmaku = get('DanmakuFactory')
    if danmaku.suffix == '.zip':
        unzip(danmaku,tools)
    else:
        shutil.copy2(danmaku,tools/'DanmakuFactory')
    deb=get('audio')
    run(['dpkg-deb','-x',str(deb),str(work/'audio')],work)
    shutil.copy2(work/'audio/usr/bin/audiowaveform',tools/'audiowaveform')
    for exe in ('BaiduPCS-Go', 'aliyunpan'):
        extract=work/exe;unzip(get(exe),extract);shutil.copy2(next(extract.rglob(exe)),tools/exe)
    fonts=bundle/'fonts';fonts.mkdir()
    for name in FONT_NAMES:
        shutil.copy2(get(name),fonts/name)
    # Collect transitive ELF dependencies privately, never overwrite global /app or /usr.
    lib=bundle/'lib';lib.mkdir()
    checked=set(); queue=[p for p in bundle.rglob('*') if p.is_file() and p.open('rb').read(4)==b'\x7fELF']
    elf_report=[]
    while queue:
        p=queue.pop()
        if p in checked: continue
        checked.add(p);p.chmod(0o755)
        hdr=subprocess.check_output(['readelf','-h',str(p)],text=True)
        assert 'Advanced Micro Devices X86-64' in hdr, str(p) + ': ' + hdr
        versions=subprocess.check_output(['readelf','--version-info',str(p)],text=True)
        required=[tuple(map(int,v.split('.'))) for v in re.findall(r'GLIBC_([0-9.]+)',versions)]
        if required and max(required) > (2,36):
            raise RuntimeError(f'{p}: GLIBC requirement exceeds Debian 12 baseline: {max(required)}')
        result=subprocess.run(['ldd',str(p)],text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        if 'not found' in result.stdout: raise RuntimeError(str(p)+': '+result.stdout)
        elf_report.append({'file':str(p.relative_to(bundle)),'ldd':result.stdout})
        for dep in re.findall(r'=> (/[^\s]+)',result.stdout):
            src=Path(dep)
            if src.name.startswith(('libc.so','libm.so','libpthread.so','libdl.so','librt.so')): continue
            dst=lib/src.name
            if not dst.exists(): shutil.copy2(src,dst);queue.append(dst)
    for exe,args in [('ffmpeg',['-version']),('ffprobe',['-version']),('mesio',['--version']),('BililiveRecorder.Cli',['--version']),('DanmakuFactory',['--help']),('audiowaveform',['--version']),('BaiduPCS-Go',['--version']),('aliyunpan',['--version'])]:
        p=tools/exe
        assert p.is_file(),exe
        p.chmod(0o755)
        result=subprocess.run([str(p),*args],env=dict(os.environ,LD_LIBRARY_PATH=str(lib),DOTNET_SYSTEM_GLOBALIZATION_INVARIANT='1'),text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=30)
        print('TOOL',exe,result.returncode,result.stdout[:1500],flush=True)
        if result.returncode != 0: raise RuntimeError('Media tool execution failed: '+exe)
        if exe == 'DanmakuFactory' and danmaku.suffix != '.zip':
            expected_version = pins['DanmakuFactory'][1].removeprefix('v')
            if not re.search(r'\bDanmakuFactory\s+' + re.escape(expected_version) + r'\b', result.stdout):
                raise RuntimeError('Recovered DanmakuFactory reports an unexpected version')
    test_onnx_cpu(bundle, backend, lib)
    (bundle/'ELF.json').write_text(json.dumps(elf_report,indent=2))
    test_backend(bundle, package['dependencies'])
    shutil.copy2(source/'LICENSE',stage/'LICENSE')
    # Keep license/copyright data of bundled Debian dependencies.
    shutil.copytree('/usr/share/doc',bundle/'debian-licenses',ignore=shutil.ignore_patterns('*.gz','examples','html'))
    meta={'repo':app['upstream_repo'],'tag':app['tag'],'commit':commit,'version':app['version'],'node':actual,'binary_sha256':sha(bundle/'node/bin/node'),'dependencies':provenance,'lockfile_sha256':sha(source/'pnpm-lock.yaml'),'production_lock_sha256':sha(backend/'package-lock.json'),'patch':'strict Beijing time: manual/batch/normal/retry; Bark notification; fail-closed anchors'}
    if app.get('recovered_source_release'):
        meta['source_release_recovery'] = app['source_release_recovery']
    (stage/'app/native/BUILD.json').write_text(json.dumps(meta,indent=2)+'\n')
    runtime=work/'upgrade/native-runtime'; (runtime/'data').mkdir(parents=True);(runtime/'data/sentinel').write_text('keep');(runtime/'bilikey').write_text('existing-key');video=work/'recordings';video.mkdir();(video/'sentinel').write_text('recording')
    for _ in range(2):
        run(['python3',str(stage/'app/native/bootstrap.py'),'--runtime',str(runtime),'--video',str(video),'--appdest',str(stage/'app')],work)
    assert (runtime/'data/sentinel').read_text()=='keep' and (runtime/'bilikey').read_text()=='existing-key' and (video/'sentinel').read_text()=='recording'
    test_installed_yamnet(runtime.resolve(), model_digest)
    env=dict(os.environ,PATH=str(runtime/'node/bin')+':'+str(tools)+':'+os.environ['PATH'],LD_LIBRARY_PATH=str(runtime/'lib'),BILILIVE_TOOLS_PASSKEY='ci-isolated-test',DOTNET_SYSTEM_GLOBALIZATION_INVARIANT='1',FRONTEND_PORT='3000',BACKEND_PORT='18010',WEB_ROOT=str(runtime/'webui'),TZ='Asia/Shanghai')
    procs=[]
    with (work/'smoke.log').open('w+') as log:
        try:
            for args in [[str(runtime/'node/bin/node'),str(runtime/'backend/index.cjs'),'server','--config',str(runtime/'config.json')],[str(runtime/'node/bin/node'),str(runtime/'web_server.js')]]:
                procs.append(subprocess.Popen(args,cwd=runtime,env=env,stdout=log,stderr=log))
            for url,needle in [('http://127.0.0.1:18010/',b'Hello biliLive-tools'),('http://127.0.0.1:3000/',b'<html')]:
                for _ in range(120):
                    try:
                        with urllib.request.urlopen(url,timeout=2) as r:
                            if r.status==200 and needle in r.read(): break
                    except OSError: pass
                    time.sleep(1)
                else: raise RuntimeError('Readiness failed '+url)
            index = urllib.request.urlopen('http://127.0.0.1:3000/').read()
            assert b'ci-isolated-test' not in index, 'Server secret leaked into public HTML'
            for key, expected in [(None,401),('wrong-key',401),('ci-isolated-test',200)]:
                request=urllib.request.Request('http://127.0.0.1:3000/common/version',headers={'Authorization':key} if key else {})
                try:
                    response=urllib.request.urlopen(request,timeout=5); status=response.status; body=response.read()
                except urllib.error.HTTPError as error:
                    status=error.code; body=error.read()
                assert status==expected,(status,expected)
                if status==200: assert app['version'].encode() in body
            print('AUTH PASS same-origin correct key 200; missing/wrong key 401; no HTML secret disclosure',flush=True)
            assert list((runtime/'data').rglob('*.db')), 'SQLite DB not initialized'
            print('SMOKE PASS backend HTTP 200, frontend HTTP 200, persistent SQLite, offline repeat installation preserves data and recordings',flush=True)
        finally:
            for p in procs: p.terminate()
            for p in procs: p.wait(timeout=30)
            log.seek(0);print(log.read(),flush=True)
    assert all(p.returncode in (0,-15) for p in procs)
    etc=work/'etc';etc.mkdir();(etc/'passkey').write_text('ci-lifecycle-only')
    lifecycle_env=dict(env,TRIM_PKGVAR=str(runtime.parent),TRIM_APPDEST=str(stage/'app'),TRIM_PKGETC=str(etc),TRIM_DATA_SHARE_PATHS=str(video),TRIM_TEMP_LOGFILE=str(work/'error.log'))
    lifecycle=stage/'cmd/main'
    try:
        run(['bash',str(lifecycle),'start'],work,env=lifecycle_env)
        run(['bash',str(lifecycle),'status'],work,env=lifecycle_env)
    finally:
        run(['bash',str(lifecycle),'stop'],work,env=lifecycle_env)
    assert subprocess.run(['bash',str(lifecycle),'status'],env=lifecycle_env).returncode == 3
    print('LIFECYCLE PASS actual cmd/main start/status/stop and retained time sidecar',flush=True)
    print('SIGTERM stop PASS; provenance',json.dumps(meta),flush=True)
