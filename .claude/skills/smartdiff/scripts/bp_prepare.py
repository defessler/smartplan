#!/usr/bin/env python3
"""bp_prepare: find changed Unreal assets, fetch their old revisions, and read
both sides for diffview.py. Python stdlib only.

  python bp_prepare.py --project Game.uproject --out work/bp            # git
  python bp_prepare.py --project Game.uproject --out work/bp --p4 [-c CL]
  python bp_prepare.py --project Game.uproject --out work/bp --p4 -c CL --shelved
  python bp_prepare.py ... --reader editor [--run]   # the headless editor export instead

By default bp_read.py reads each revision straight from its file, so no
editor runs. --reader editor writes the manifest bp_export.py reads and prints
the headless UnrealEditor-Cmd command that runs it, or runs it with --run
(Windows only). That's the fallback for an asset bp_read.py can't read.
Old revisions come from HEAD (git, Git LFS pointers are smudged) or #have (p4).
A shelved changelist has nothing opened, so both sides come from the server:
the revision each file was shelved against, and the shelved file itself
(<depotFile>@=CL). -c on a changelist with nothing opened reads its shelf
without being asked.
Levels (.umap) are listed but not exported. Their Level Blueprint isn't covered yet.
"""
import argparse, json, os, re, subprocess, sys, urllib.parse

# git, p4 and the editor are console programs. Started from a process with no
# console of its own, each would open a window, so none gets one.
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

ASSET_EXT = ('.uasset', '.umap')


_TOOLS = {}


def find_tool(name, root):
    """The full path of git or p4 from PATH. On Windows a bare name runs a copy
    in the current folder first, so a git.exe left in a project would run in
    its place. Only absolute PATH entries count, and never the current folder
    or one inside root. None when no such copy exists."""
    def norm(p):
        return os.path.normcase(os.path.realpath(p))
    here, top = norm(os.getcwd()), norm(root) if root else None
    key = (name, top, here, os.environ.get('PATH', ''))
    if key not in _TOOLS:
        # .exe only, as CreateProcess adds. A .bat or .cmd would run through
        # cmd.exe, which Python doesn't quote for, so a depot path with & in it
        # could start a command.
        exts = ['.exe'] if os.name == 'nt' else ['']
        found = None
        for d in key[3].split(os.pathsep):
            d = d.strip().strip('"')
            if not d or not os.path.isabs(d):
                continue
            nd = norm(d)
            if nd == here or (top and (nd == top or nd.startswith(top.rstrip(os.sep) + os.sep))):
                continue
            hit = [p for p in (os.path.join(d, name + e) for e in exts) if os.path.isfile(p) and os.access(p, os.X_OK)]
            if hit:
                found = hit[0]
                break
        _TOOLS[key] = found
    return _TOOLS[key]


def run(cmd, cwd, binary=False, stdin=None):
    exe = find_tool(cmd[0], cwd)
    if not exe:
        raise RuntimeError(f'{cmd[0]} isn\'t on PATH outside the project, so it wasn\'t run. '
                           'A copy in the project folder is never used.')
    r = subprocess.run([exe, *cmd[1:]], cwd=cwd, capture_output=True, input=stdin, creationflags=NO_WINDOW)
    if r.returncode:
        raise RuntimeError(f'{" ".join(cmd)} failed: {r.stderr.decode(errors="replace").strip()}')
    return r.stdout if binary else r.stdout.decode('utf-8', errors='replace')


def package_name(rel):
    """Content/A/B.uasset -> /Game/A/B, Plugins/../X/Content/A.uasset -> /X/A."""
    rel = rel.replace('\\', '/')
    stem = os.path.splitext(rel)[0]
    if stem.startswith('Content/'):  # the project's own content, a folder named Plugins in it included
        return '/Game/' + stem[len('Content/'):]
    # A plugin's content: the first folder holding Content after Plugins/ is the plugin.
    m = re.match(r'^Plugins/(?:[^/]+/)*?([^/]+)/Content/(.+)$', stem)
    if m:
        return f'/{m.group(1)}/{m.group(2)}'
    return None


def git_changes(root):
    # -z writes names raw, NUL-separated, so non-ASCII names survive. --no-renames
    # reports a rename as a delete and an add, so the old side is always HEAD's.
    out, fields = [], run(['git', 'diff', '--name-status', '-z', '--no-renames', '--relative', 'HEAD'], root).split('\0')
    for st, path in zip(fields[0::2], fields[1::2]):
        if path.lower().endswith(ASSET_EXT):
            out.append((path, {'A': 'added', 'D': 'deleted'}.get(st[:1], 'modified')))
    for path in run(['git', 'ls-files', '-z', '--others', '--exclude-standard'], root).split('\0'):
        if path.lower().endswith(ASSET_EXT):
            out.append((path, 'added'))
    return out


def git_old(root, rel, dst):
    data = run(['git', 'show', f'HEAD:./{rel}'], root, binary=True)
    if data.startswith(b'version https://git-lfs'):
        data = run(['git', 'lfs', 'smudge'], root, binary=True, stdin=data)
    with open(dst, 'wb') as fh:
        fh.write(data)


def p4_status(action):
    return 'added' if 'add' in action or 'branch' in action else \
           'deleted' if 'delete' in action else 'modified'


def p4_rel(root, depot):
    """Depot path -> path relative to the project, or None when the client
    view doesn't map it or it sits outside the project folder."""
    try:
        lines = run(['p4', '-ztag', '-F', '%path%', 'where', depot], root).strip().splitlines()
    except RuntimeError:
        return None
    if not lines:
        return None
    try:
        rel = os.path.relpath(lines[-1], root).replace('\\', '/')
    except ValueError:  # mapped to another drive, so outside the project
        return None
    return None if rel.startswith('..') or os.path.isabs(rel) else rel


def p4_opened(root, cl):
    """[(depotFile, action)] for every file this workspace has opened, in cl
    when given. `opened -c` lists a changelist's files whichever workspace has
    them open, so a shelf read from a second workspace would look opened here.
    Plain `opened` lists this workspace's, and %change% picks the changelist."""
    cmd = ['p4', '-ztag', '-F', '%depotFile%\t%action%\t%change%', 'opened', './...']
    rows = [line.rstrip('\r').split('\t') for line in run(cmd, root).splitlines() if '\t' in line]
    return [(r[0], r[1]) for r in rows if len(r) >= 3 and (not cl or r[2] == cl)]


def p4_shelved(root, cl):
    """[(depotFile, action, rev)] for a shelved changelist. rev is the revision
    the shelved file was based on, so depotFile#rev is the old side and
    depotFile@=CL is the new one."""
    fields = {}
    for line in run(['p4', '-ztag', 'describe', '-S', '-s', cl], root).splitlines():
        m = re.match(r'^\.\.\. (depotFile|action|rev)(\d+) (.*)$', line.rstrip('\r'))
        if m:
            fields.setdefault(int(m.group(2)), {})[m.group(1)] = m.group(3)
    return [(f['depotFile'], f.get('action', 'edit'), f.get('rev', ''))
            for _, f in sorted(fields.items()) if 'depotFile' in f]


def p4_changes(root, cl, shelved=False):
    """[(rel, status, old spec, new spec)], and whether the shelf was read.
    A spec is what `p4 print` takes. A None new spec means the workspace file."""
    opened, shelf, failed = [], [], None
    if not shelved:
        try:
            opened = p4_opened(root, cl)
        except RuntimeError as e:  # with no usable workspace here, a shelf can still be read
            if not cl:
                raise
            failed = e
    if cl and not opened:
        # Nothing opened under this changelist here. A shelved one looks like
        # that from any workspace, so read the shelf instead of reporting zero.
        shelf = p4_shelved(root, cl)
        shelved = shelved or bool(shelf)
        if failed and not shelf:
            raise failed
    out, unmapped = [], []
    if shelved:
        for depot, action, rev in shelf:
            if not depot.lower().endswith(ASSET_EXT):
                continue
            rel, st = p4_rel(root, depot), p4_status(action)
            if rel is None:
                unmapped.append(depot)
                continue
            old = f'{depot}#{rev}' if st != 'added' and rev.isdigit() else None
            out.append((rel, 'added' if old is None and st == 'modified' else st, old,
                        None if st == 'deleted' else f'{depot}@={cl}'))
    else:
        for depot, action in opened:
            if not depot.lower().endswith(ASSET_EXT):
                continue
            rel = p4_rel(root, depot)
            if rel is None:
                unmapped.append(depot)
                continue
            out.append((rel, p4_status(action), depot + '#have', None))
    return out, shelved, unmapped


def find_editor(uproject):
    """The launcher install's UnrealEditor-Cmd.exe for the project's engine, or
    None, including when the .uproject can't be read."""
    try:
        with open(uproject, encoding='utf-8-sig') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    ver = data.get('EngineAssociation') if isinstance(data, dict) else None
    if not isinstance(ver, str) or not re.fullmatch(r'[0-9][0-9.]*', ver):
        return None  # a source build's GUID, or not a version a folder name can hold
    for base in (os.environ.get('ProgramFiles', r'C:\Program Files'),):
        exe = os.path.join(base, 'Epic Games', f'UE_{ver}', 'Engine', 'Binaries', 'Win64', 'UnrealEditor-Cmd.exe')
        if os.path.exists(exe):
            return exe
    return None


def export_command(editor, uproject, manifest):
    """The headless editor command that runs bp_export.py over a manifest."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bp_export.py')
    # UE reads -script="<file> <args>" from the raw command line, so build the
    # string by hand. A list would quote the whole switch and lose the argument.
    # No quotes inside it: the launcher turns \" into ", then quotes the whole
    # value again, so an inner quote ends the value and the manifest is lost
    # (seen in a UE 5.8 run, 2026-12-04). The manifest path is percent-encoded
    # instead, so a space, a tab or a non-ASCII name can't be split or
    # squeezed, and bp_export.py decodes it. Forward slashes, because UE
    # unescapes \t and the like inside the value.
    fwd = lambda p: p.replace('\\', '/')
    man = urllib.parse.quote(fwd(manifest), safe='/:')
    return (f'"{editor or "UnrealEditor-Cmd.exe"}" "{uproject}" -run=pythonscript '
            f'-script="{fwd(script)} {man}" -EnablePlugins=PythonScriptPlugin '
            '-unattended -nop4 -nosplash -NullRHI -stdout')


def prepare_assets(argv=None):
    ap = argparse.ArgumentParser(description='Prepare old/new Blueprint exports for diffview.')
    ap.add_argument('--project', required=True, help='path to the .uproject')
    ap.add_argument('--out', required=True, help='scratch folder for the export')
    ap.add_argument('--p4', action='store_true', help='use Perforce opened files instead of git')
    ap.add_argument('-c', '--changelist', help='p4 changelist to limit to')
    ap.add_argument('--shelved', action='store_true',
                    help='read the changelist from its shelf (automatic when -c names one with nothing opened)')
    ap.add_argument('--reader', choices=('file', 'editor'), default='file',
                    help='file (default): read the assets from their files, no editor. '
                         'editor: export them in a headless editor with bp_export.py')
    ap.add_argument('--editor', help='UnrealEditor-Cmd.exe for --reader editor (default: launcher install for the project)')
    ap.add_argument('--run', action='store_true', help='with --reader editor, run the headless export after preparing')
    a = ap.parse_args(argv)

    uproject = os.path.abspath(a.project)
    root, out = os.path.dirname(uproject), os.path.abspath(a.out)
    src = os.path.join(out, 'src')
    os.makedirs(src, exist_ok=True)
    if a.shelved and not a.changelist:
        sys.exit('--shelved needs -c <CL>.')
    shelved, skipped = False, []
    if a.p4 or a.shelved:
        changes, shelved, skipped = p4_changes(root, a.changelist, a.shelved)
    else:
        changes = [c + (None, None) for c in git_changes(root)]

    assets = []
    for rel, status, old_spec, new_spec in changes:
        pkg = package_name(rel)
        if not pkg or rel.lower().endswith('.umap'):
            skipped.append(rel)
            continue
        flat = pkg.strip('/').replace('/', '.')
        ext = os.path.splitext(rel)[1]
        # base and current say which revision each side is, so a review can
        # show its diff is against the exact base: HEAD or a p4 spec, and the
        # workspace file or a shelved revision.
        entry = {'file': rel, 'package': pkg, 'flat': flat, 'status': status,
                 'new': status != 'deleted', 'old_file': None,
                 'base': None if status == 'added' else (old_spec or 'HEAD'),
                 'current': None if status == 'deleted' else (new_spec or 'workspace file')}
        if status != 'added':
            dst = os.path.join(src, flat + ext)
            if old_spec:
                run(['p4', 'print', '-q', '-o', dst, old_spec], root)
            else:
                git_old(root, rel, dst)
            entry['old_file'] = dst
        if new_spec:  # a shelved revision isn't in the workspace, so it gets staged like the old one
            dst = os.path.join(src, 'new', flat + ext)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            run(['p4', 'print', '-q', '-o', dst, new_spec], root)
            entry['new_file'] = dst
        assets.append(entry)

    man = os.path.join(out, 'manifest.json')
    with open(man, 'w', encoding='utf-8') as fh:
        json.dump({'out': out, 'project': uproject, 'assets': assets, 'skipped': skipped}, fh, indent=1)
    where = f' from the shelf of changelist {a.changelist}' if shelved else ''
    print(f'{man}: {len(assets)} assets to read{where}, {len(skipped)} skipped '
          '(levels, outside Content, or not in the client view)')
    if not assets:
        return
    if a.reader == 'file':
        if a.run or a.editor:
            print('Note: --run and --editor apply to --reader editor only. Reading the files instead, no editor.')
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import bp_read  # noqa: E402, the same folder
        results = bp_read.read_manifest(man)
        for pkg, side, meta in results:
            print(bp_read.summary_line(pkg, side, meta))
        if any(m['status'] in ('export_failed', 'load_failed') for _, _, m in results):
            print('Some revisions could not be read from their files. '
                  'Rerun with --reader editor --run to export them in the editor.')
        return
    editor = a.editor or find_editor(uproject)
    cmd = export_command(editor, uproject, man)
    if a.run:
        if not editor:
            sys.exit('UnrealEditor-Cmd.exe not found. Pass --editor.')
        with open(os.path.join(out, 'export.log'), 'wb') as log:
            rc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW).returncode
        print(f'export finished with exit code {rc}, log in {os.path.join(out, "export.log")}')
    else:
        print('Run: ' + cmd)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # a cp1252 console can't print every asset name
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    try:
        prepare_assets(argv)
    except RuntimeError as e:  # a failed p4 or git call names its command and stderr
        sys.exit(str(e))


if __name__ == '__main__':
    main()
