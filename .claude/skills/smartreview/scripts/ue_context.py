#!/usr/bin/env python3
"""ue_context.py: the Unreal context pack a review reads before its first finding.

A review of Unreal code needs the same things every time: the engine version,
the project and plugin descriptors, each changed module's Build.cs, the
CoreRedirects, who calls the functions that changed, and for a Blueprint an
exact base-against-current semantic diff. This gathers all of it in one run:

  python ue_context.py --out work/ctx --p4 -c 12345     # a pending changelist (its shelf when nothing is opened here)
  python ue_context.py --out work/ctx --p4 -c 12345 --shelved
  python ue_context.py --out work/ctx                    # git: the working tree against HEAD
  python ue_context.py --out work/ctx --files Source/Game/Door.cpp --functions OpenDoor

--project names the .uproject when the current folder doesn't lead to one.
--functions adds names to look up callers for, on top of the ones the diff shows.

It writes <out>/context.md (read it first) and <out>/context.json. With
smartdiff installed beside smartreview, a change that touches assets also gets
<out>/bp (both revisions of every changed asset, read from their files, no
editor), <out>/review.html, and <out>/bp-evidence.json, every Blueprint change
named by graph and node, which is what a finding cites.

Read-only by design. It runs git diff, show and ls-files, and p4 opened,
describe, where, fstat and print. It never syncs, edits, resolves,
builds, starts the editor or saves an asset. It writes only under --out.
The allowlist in run() covers this file's own commands. For a Blueprint,
smartdiff's bp_prepare.py also runs `p4 print -o` into <out>/bp, and
`git lfs smudge` on an LFS pointer, which can fetch that object into the
repo's LFS cache.

Changed functions are found by pattern (a definition or declaration whose
lines the diff touches), not by a compiler. Callers are text matches in C++
source and name-table matches in assets, so each is a lead to read, not a
confirmed call.

Exit 0: the pack is complete. 2: written, with the gaps it lists. 3: no pack
(bad arguments, no project, or a git or p4 call that failed).
Python stdlib only.
"""
import argparse
import io
import json
import os
import re
import struct
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ue_engine  # noqa: E402  (beside this file in every install)

SMARTDIFF = HERE.parent.parent / 'smartdiff' / 'scripts'
CODE_EXT = ('.h', '.hpp', '.hh', '.inl', '.cpp', '.cc', '.cxx', '.c')
ASSET_EXT = ('.uasset', '.umap')
MAX_CALLERS = 30
ASSET_READ = 4 << 20  # the name table sits near the front of a package
SOURCE_CAP = 60000
# The engine calls these, so "callers" would be every Unreal object.
ENGINE_HOOKS = {
    'BeginPlay', 'EndPlay', 'Tick', 'TickComponent', 'Destroyed', 'PostInitializeComponents',
    'GetLifetimeReplicatedProps', 'SetupPlayerInputComponent', 'BeginDestroy', 'FinishDestroy',
    'PostLoad', 'PostInitProperties', 'Serialize', 'NativeConstruct', 'NativeDestruct', 'NativeTick',
    'NativeOnInitialized', 'OnConstruction', 'PostEditChangeProperty', 'InitializeComponent',
    'UninitializeComponent', 'OnRegister', 'OnUnregister', 'PreSave', 'StartupModule',
    'ShutdownModule', 'PossessedBy', 'UnPossessed', 'OnRep_PlayerState', 'NotifyActorBeginOverlap',
    'NotifyActorEndOverlap', 'NotifyHit', 'Initialize', 'Deinitialize', 'ShouldCreateSubsystem'}
SKIP_CALL = {'if', 'for', 'while', 'switch', 'return', 'catch', 'sizeof', 'alignof', 'decltype',
             'static_assert', 'new', 'delete', 'case', 'else', 'do', 'throw', 'co_return', 'co_await',
             'defined', 'noexcept', 'alignas', 'requires', 'operator'}
MACRO_PREFIX = ('DECLARE_', 'UE_', 'IMPLEMENT_', 'DEFINE_', 'GENERATED_', 'TEXT', 'LOCTEXT', 'NSLOCTEXT')
CALL_RE = re.compile(r'(?P<qual>(?:[A-Za-z_]\w*\s*::\s*)*)(?P<name>~?[A-Za-z_]\w*)\s*\(')
# The only verbs run() lets this file run. An allowlist, so a new command has
# to be added here on purpose. bp_prepare.py's calls (git lfs smudge, p4 print
# -o into <out>/bp) don't come through it.
ALLOWED = {'p4': {'opened', 'describe', 'where', 'fstat', 'print'},
           'git': {'diff', 'show', 'ls-files'}}
# Global options that take a value, so the value isn't read as the verb.
VALUE_OPTS = {'p4': {'-c', '-C', '-d', '-H', '-L', '-p', '-P', '-Q', '-r', '-u', '-x', '-z', '-F', '-v'},
              'git': {'-c', '-C'}}


class Failed(Exception):
    pass


class _AllLines:
    """Every line of a file added or deleted whole."""

    def __contains__(self, line):
        return True


ALL_LINES = _AllLines()


def verb_of(cmd):
    i = 1
    while i < len(cmd):
        x = cmd[i]
        if x in VALUE_OPTS.get(cmd[0], ()):
            i += 2
        elif x.startswith('-'):
            i += 1
        else:
            return x
    return ''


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
    """One read-only command. Anything but a listed p4 or git verb is refused
    before it starts, so a change to this file's own calls can't make the
    pack write. bp_prepare.py's commands don't come through here."""
    if verb_of(cmd) not in ALLOWED.get(cmd[0], ()):
        raise Failed(f'refused to run a command the pack has no use for: {" ".join(cmd)}')
    exe = find_tool(cmd[0], cwd)
    if not exe:
        raise Failed(f'{cmd[0]} isn\'t on PATH outside the project, so it wasn\'t run. '
                     'A copy in the project folder is never used.')
    data = stdin.encode('utf-8') if isinstance(stdin, str) else stdin
    try:
        # No console window for git or p4, even from a process that has none.
        r = subprocess.run([exe, *cmd[1:]], cwd=cwd, capture_output=True, input=data,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except OSError as e:
        raise Failed(f'{cmd[0]} could not start: {e}')
    if r.returncode:
        raise Failed(f'{" ".join(cmd)} failed: {r.stderr.decode(errors="replace").strip()}')
    return r.stdout if binary else r.stdout.decode('utf-8', errors='replace')


def is_outside(rel):
    """True for a rel_of() result that leaves the root, or None (another drive).
    A folder inside the root whose name starts with '..' stays inside."""
    return rel is None or rel == '..' or rel.startswith('../')


def rel_of(root, path):
    try:
        return os.path.relpath(str(path), str(root)).replace('\\', '/')
    except ValueError:  # another drive
        return None


# ------------------------------------------------------------------ the change set

def git_changes(root):
    """[(rel, status)] for the working tree against HEAD, untracked included."""
    out = []
    fields = run(['git', 'diff', '--name-status', '-z', '--no-renames', '--relative', 'HEAD'], root).split('\0')
    for st, path in zip(fields[0::2], fields[1::2]):
        if path:
            out.append((path, {'A': 'added', 'D': 'deleted'}.get(st[:1], 'modified')))
    for path in run(['git', 'ls-files', '-z', '--others', '--exclude-standard'], root).split('\0'):
        if path:
            out.append((path, 'added'))
    return out


def p4_status(action):
    return 'added' if 'add' in action or 'branch' in action else \
           'deleted' if 'delete' in action else 'modified'


def split_lines(text):
    """Lines split on LF and CRLF only, like smartdiff's. str.splitlines()
    also breaks at a form feed, U+2028 or NEL, which would shift every line
    number after one, and find_functions counts newlines only."""
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    return [x[:-1] if x.endswith('\r') else x for x in lines]


def p4_ztag(text):
    """Records from `p4 -ztag` output, one dict per blank-line-separated block."""
    recs, cur = [], {}
    for line in split_lines(text):
        if not line.strip():
            if cur:
                recs.append(cur)
                cur = {}
            continue
        m = re.match(r'^\.\.\. (\S+) ?(.*)$', line)
        if m:
            cur[m.group(1)] = m.group(2)
    if cur:
        recs.append(cur)
    return recs


def p4_where(root, depot):
    try:
        lines = split_lines(run(['p4', '-ztag', '-F', '%path%', 'where', depot], root).strip())
    except Failed:
        return None
    return lines[-1].strip() if lines else None


def p4_changes(root, cl, shelved):
    """[{rel, status, depot, base, current, local}], whether the shelf was
    read, and the depot files outside the project. base and current are what
    `p4 print` takes. A None current means the workspace file."""
    opened, failed = [], None
    if not shelved:
        # `opened -c` lists a changelist's files whichever workspace has them
        # open, so a shelf read from a second workspace would look opened here.
        # Plain `opened` lists this workspace's, and %change% picks the changelist.
        try:
            text = run(['p4', '-ztag', '-F', '%depotFile%\t%action%\t%change%', 'opened', './...'], root)
            rows = [x.split('\t') for x in split_lines(text) if '\t' in x]
            opened = [(r[0], r[1]) for r in rows if len(r) >= 3 and r[2] == cl]
        except Failed as e:  # with no usable workspace here, a shelf can still be read
            failed = e
    shelf = []
    if not opened:
        fields = {}
        for line in split_lines(run(['p4', '-ztag', 'describe', '-S', '-s', cl], root)):
            m = re.match(r'^\.\.\. (depotFile|action|rev)(\d+) (.*)$', line)
            if m:
                fields.setdefault(int(m.group(2)), {})[m.group(1)] = m.group(3)
        shelf = [(f['depotFile'], f.get('action', 'edit'), f.get('rev', ''))
                 for _, f in sorted(fields.items()) if 'depotFile' in f]
        if failed and not shelf:
            raise failed
        shelved = shelved or bool(shelf)
    out, outside = [], []
    rows = [(d, a, r) for d, a, r in shelf] if shelved else [(d, a, None) for d, a in opened]
    for depot, action, rev in rows:
        local = p4_where(root, depot)
        rel = rel_of(root, local) if local else None
        if not rel or is_outside(rel):
            outside.append(depot)
            continue
        st = p4_status(action)
        if shelved:
            base = f'{depot}#{rev}' if st != 'added' and str(rev).isdigit() else None
            cur = None if st == 'deleted' else f'{depot}@={cl}'
        else:
            base = None if st == 'added' else f'{depot}#have'
            cur = None
        out.append({'rel': rel, 'status': st, 'depot': depot, 'base': base, 'current': cur, 'local': local})
    return out, shelved, outside


def p4_fstat(root, depots):
    """{depotFile: {haveRev, headRev, unresolved}} for opened files."""
    if not depots:
        return {}
    text = run(['p4', '-ztag', '-x', '-', 'fstat', '-T', 'depotFile,haveRev,headRev,action,unresolved'],
               root, stdin='\n'.join(depots) + '\n')
    return {r['depotFile']: r for r in p4_ztag(text) if 'depotFile' in r}


# ------------------------------------------------------------------ text of each side

def read_local(path):
    try:
        with open(path, 'rb') as fh:
            return fh.read().decode('utf-8', errors='replace')
    except OSError:
        return None


def side_texts(root, mode, ch):
    """(old text, new text) for one changed code file, None where a side doesn't exist."""
    rel, st = ch['rel'], ch['status']
    old = new = None
    if st != 'added':
        try:
            if mode == 'git':
                old = run(['git', 'show', f'HEAD:./{rel}'], root, binary=True).decode('utf-8', errors='replace')
            elif ch.get('base'):
                old = run(['p4', 'print', '-q', ch['base']], root, binary=True).decode('utf-8', errors='replace')
        except Failed:
            old = None
    if st != 'deleted':
        # Only a depot spec goes to p4. git's 'workspace file' label and a
        # None both mean the file on disk.
        if (ch.get('current') or '').startswith('//'):
            try:
                new = run(['p4', 'print', '-q', ch['current']], root, binary=True).decode('utf-8', errors='replace')
            except Failed:
                new = None
        else:
            new = read_local(ch.get('local') or os.path.join(root, rel))
    return old, new


def added_diff(rel, text):
    """A git-style diff for a file with no old side, which diffview reads."""
    lines = split_lines(text)
    body = ''.join(f'+{x}\n' for x in lines)
    return (f'diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n'
            f'@@ -0,0 +1,{len(lines)} @@\n{body}')


def session_diff(root, mode, cl, shelved, changes, gaps):
    """The unified diff of the text files, in the shape smartdiff renders."""
    if mode == 'git':
        text = run(['git', 'diff', 'HEAD', '-U5', '--no-color', '--no-ext-diff', '--relative',
                    '--src-prefix=a/', '--dst-prefix=b/'], root)
        tracked = set(run(['git', 'ls-files', '-z'], root).split('\0'))
        for ch in changes:
            if ch['status'] == 'added' and ch['rel'] not in tracked and not ch['rel'].lower().endswith(ASSET_EXT):
                t = read_local(os.path.join(root, ch['rel']))
                if t is not None and '\0' not in t:
                    text += added_diff(ch['rel'], t)
        return text
    # Perforce: smartdiff's p4_diff.py reads both sides of every file, since
    # `p4 diff -du` leaves out adds and deletes and `p4 describe -S -du` prints
    # no lines for a shelved add or delete. Its run is this file's, so the
    # allowlist still holds.
    if not (SMARTDIFF / 'p4_diff.py').is_file():
        gaps.append('smartdiff is not installed beside smartreview, so the Perforce text diff '
                    'wasn\'t read. Find the changed functions by hand.')
        return ''
    if str(SMARTDIFF) not in sys.path:
        sys.path.insert(0, str(SMARTDIFF))
    import p4_diff  # noqa: E402  (smartdiff, beside smartreview)
    data, problems = p4_diff.session_diff(run, root, changes)
    gaps.extend(f'Not in the text diff, so review it by hand: {p}' for p in problems)
    return data.decode('utf-8', errors='replace')


def changed_lines(diff_text, root, changes):
    """{rel: (new-side lines, old-side lines)} the diff touches."""
    by_depot = {c.get('depot'): c['rel'] for c in changes if c.get('depot')}
    out, cur, old_name, o, n, orem, nrem = {}, None, None, 0, 0, 0, 0

    def name(raw):
        p = unquote_path(raw.split('\t')[0])
        if p == '/dev/null':
            return None
        if p[:2] in ('a/', 'b/'):
            return p[2:]
        return rel_of(root, p) if os.path.isabs(p) else p

    for line in split_lines(diff_text):
        # Inside a hunk every line is content, a removed "-- x" included, by
        # the counts its @@ line gave.
        if orem > 0 or nrem > 0:
            tag, rec = line[:1], cur is not None and cur in out
            if tag == '+':
                if rec:
                    out[cur][0].add(n)
                n, nrem = n + 1, nrem - 1
            elif tag == '-':
                if rec:
                    out[cur][1].add(o)
                o, orem = o + 1, orem - 1
            elif tag in (' ', ''):
                o, n, orem, nrem = o + 1, n + 1, orem - 1, nrem - 1
            continue
        m = re.match(r'^==== (.+?)#\d+ - (.+?) ====', line) or re.match(r'^==== (.+?)(?:#\d+)? \([\w+]+\) ====', line)
        if m:
            local = m.group(2) if m.lastindex and m.lastindex >= 2 and ' - ' in line else None
            cur = by_depot.get(m.group(1)) or (rel_of(root, local) if local else None)
            if cur:
                out.setdefault(cur, (set(), set()))
            continue
        if line.startswith('diff --git '):
            cur = old_name = None  # a new file: nothing below belongs to the last one
            continue
        if line.startswith('--- '):
            old_name = name(line[4:])
            continue
        if line.startswith('+++ '):
            cur = name(line[4:]) or old_name  # a deleted file is named on its --- line
            if cur:
                out.setdefault(cur, (set(), set()))
            continue
        m = re.match(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', line)
        if m:
            o, n = int(m.group(1)), int(m.group(3))
            orem = int(m.group(2)) if m.group(2) is not None else 1
            nrem = int(m.group(4)) if m.group(4) is not None else 1
    return out


def unquote_path(p):
    """Undo git's C quoting of a name ("a/\\303\\274.cpp"), then read the bytes
    as UTF-8. A name without the quotes comes back as it is."""
    if len(p) < 2 or p[0] != '"' or p[-1] != '"':
        return p
    esc = {'\\': '\\', '"': '"', 'a': '\a', 'b': '\b', 'f': '\f', 'n': '\n', 'r': '\r', 't': '\t', 'v': '\v'}
    body, out, i = p[1:-1], bytearray(), 0
    while i < len(body):
        c = body[i]
        if c == '\\' and i + 1 < len(body):
            octal = body[i + 1:i + 4]
            if len(octal) == 3 and all(x in '01234567' for x in octal):
                out.append(int(octal, 8) & 0xFF)
                i += 4
                continue
            if body[i + 1] in esc:
                out += esc[body[i + 1]].encode('utf-8')
                i += 2
                continue
        out += c.encode('utf-8')
        i += 1
    return out.decode('utf-8', errors='replace')


# ------------------------------------------------------------------ functions, by pattern

def strip_code(text, keep_strings=False):
    """The text with comments and string literals blanked, line count kept.
    keep_strings blanks the comments only."""
    out, i, n, state = [], 0, len(text), None
    while i < n:
        c = text[i]
        nx = text[i + 1] if i + 1 < n else ''
        if state is None:
            if c == '/' and nx == '/':
                state, i = 'line', i + 2
                continue
            if c == '/' and nx == '*':
                state, i = 'block', i + 2
                continue
            if c in '"\'':
                state = c
            out.append(c)
        elif state == 'line':
            if c == '\n':
                state = None
                out.append(c)
        elif state == 'block':
            if c == '*' and nx == '/':
                state, i = None, i + 2
                continue
            if c == '\n':
                out.append(c)
        else:  # inside a string or character literal
            if c == '\\':
                if nx == '\n':
                    out.append('\n')
                elif keep_strings:
                    out.append(c + nx)
                i += 2
                continue
            if c == state or c == '\n':
                state = None
                out.append(c)
            elif keep_strings:
                out.append(c)
        i += 1
    return ''.join(out)


def callable_name(prefix):
    """The function a statement prefix declares or defines, or None. The
    first name followed by "(" at paren depth 0 that isn't a keyword or a
    macro, with no "=", "." or "->" ahead of it."""
    depth = 0
    for m in CALL_RE.finditer(prefix):
        before = prefix[:m.start()]
        depth = before.count('(') - before.count(')')
        if depth:
            continue
        name = m.group('name')
        bare = name.lstrip('~')
        if bare in SKIP_CALL or re.fullmatch(r'[A-Z0-9_]+', bare) or bare.startswith(MACRO_PREFIX):
            continue
        if re.search(r'=|\.|->', before):
            return None
        if re.match(r'\s*(?:typedef|using|return)\b', before):
            return None
        qual = re.sub(r'\s+', '', m.group('qual'))
        return qual + name, m.start('name')
    return None


def find_functions(text):
    """[{name, kind: def|decl, line, end}] for a C++ file, by pattern. A
    declaration inside a class gets the class as its qualifier."""
    code = strip_code(text)
    lines = code.split('\n')
    pp, cont = set(), False
    for i, l in enumerate(lines, 1):
        s = l.strip()
        if cont or s.startswith('#'):
            pp.add(i)
            cont = s.endswith('\\')
        else:
            cont = False
    out, stack, chars, at, paren = [], [], [], [], 0

    def reset():
        chars.clear()
        at.clear()

    for ln, l in enumerate(lines, 1):
        if ln in pp:
            continue
        for c in l + '\n':
            if c == '(':
                paren += 1
            elif c == ')':
                paren = max(0, paren - 1)
            if paren == 0 and c in '{};':
                text_ = ''.join(chars)
                in_func = any(e['kind'] == 'func' for e in stack)
                if c == '{':
                    hit = None if in_func else callable_name(text_)
                    cls = None if hit or in_func else re.search(
                        r'\b(?:class|struct)\s+(?:[A-Z0-9_]+_API\s+)?([A-Za-z_]\w*)\s*(?::[^{]*)?$', text_.strip())
                    if hit:
                        name, off = hit
                        owner = next((e['name'] for e in reversed(stack) if e['kind'] == 'class'), None)
                        if owner and '::' not in name:
                            name = f'{owner}::{name}'
                        stack.append({'kind': 'func', 'name': name, 'line': at[off] if off < len(at) else ln})
                    elif cls:
                        stack.append({'kind': 'class', 'name': cls.group(1)})
                    elif not in_func and re.search(r'\)\s*(?:const|override|final|noexcept|\s)*$', text_):
                        # A body after a parameter list this can't name (an operator): its
                        # statements are still code, not declarations.
                        stack.append({'kind': 'func', 'name': None})
                    else:
                        stack.append({'kind': 'other'})
                elif c == '}':
                    if stack:
                        e = stack.pop()
                        if e['kind'] == 'func' and e['name']:
                            out.append({'name': e['name'], 'kind': 'def', 'line': e['line'], 'end': ln})
                elif not in_func:
                    hit = callable_name(text_)
                    if hit:
                        name, off = hit
                        owner = next((e['name'] for e in reversed(stack) if e['kind'] == 'class'), None)
                        if owner and '::' not in name:
                            name = f'{owner}::{name}'
                        out.append({'name': name, 'kind': 'decl', 'line': at[off] if off < len(at) else ln,
                                    'end': ln})
                reset()
                continue
            chars.append(c)
            at.append(ln)
    return out


def touched(funcs, lines):
    """Names of the functions whose span holds a line in lines. lines may be
    ALL_LINES, for a file that was added or deleted whole."""
    if lines is ALL_LINES:
        return {f['name'] for f in funcs}
    return {f['name'] for f in funcs if any(x in lines for x in range(f['line'], f['end'] + 1))}


def changed_functions(old_text, new_text, new_lines, old_lines):
    """{qualified name: added|changed|removed or renamed} for one file."""
    of = find_functions(old_text) if old_text else []
    nf = find_functions(new_text) if new_text else []
    old_names, new_names = {f['name'] for f in of}, {f['name'] for f in nf}
    hit = touched(nf, new_lines) | touched(of, old_lines)
    out = {}
    for name in hit:
        if name not in old_names:
            out[name] = 'added'
        elif name not in new_names:
            out[name] = 'removed or renamed'
        else:
            out[name] = 'changed'
    where = {}
    for f in nf + of:
        where.setdefault(f['name'], f['line'])
    return out, where


# ------------------------------------------------------------------ project context

def read_json(p):
    try:
        return ue_engine.read_json(Path(p))
    except Exception:
        return None


def descriptors(root, uproject, changes):
    """The .uproject and every .uplugin that owns a changed file."""
    out = []
    if uproject:
        d = read_json(uproject) or {}
        out.append({'file': rel_of(root, uproject), 'kind': 'project',
                    'engine_association': d.get('EngineAssociation'),
                    'modules': [f"{m.get('Name')} ({m.get('Type')})" for m in d.get('Modules', []) if isinstance(m, dict)],
                    'plugins_enabled': sorted(p.get('Name') for p in d.get('Plugins', [])
                                              if isinstance(p, dict) and p.get('Enabled', True) and p.get('Name'))})
    seen = set()
    for ch in changes:
        d = Path(root, ch['rel']).parent
        for cur in [d, *d.parents]:
            if is_outside(rel_of(root, cur)):
                break
            pl = sorted(cur.glob('*.uplugin')) if cur.is_dir() else []
            if pl:
                if str(pl[0]) not in seen:
                    seen.add(str(pl[0]))
                    j = read_json(pl[0]) or {}
                    out.append({'file': rel_of(root, pl[0]), 'kind': 'plugin',
                                'engine_version': j.get('EngineVersion'),
                                'modules': [f"{m.get('Name')} ({m.get('Type')})" for m in j.get('Modules', [])
                                            if isinstance(m, dict)]})
                break
    return out


DEP_RE = re.compile(r'(Public|Private)(?:Include)?DependencyModuleNames\s*\.\s*(AddRange|Add)\s*\(([^;]*?)\)\s*;', re.S)


def modules(root, changes):
    """{module: {build_cs, public, private, files}} for every changed file under a Build.cs."""
    out = {}
    for ch in changes:
        d = Path(root, ch['rel']).parent
        for cur in [d, *d.parents]:
            r = rel_of(root, cur)
            if is_outside(r):
                break
            bc = sorted(cur.glob('*.Build.cs')) if cur.is_dir() else []
            if bc:
                name = bc[0].name[:-len('.Build.cs')]
                if name not in out:
                    text = read_local(bc[0]) or ''
                    deps = {'Public': [], 'Private': []}
                    for side, _, body in DEP_RE.findall(strip_code(text, keep_strings=True)):
                        deps[side] += re.findall(r'"([^"]+)"', body)
                    out[name] = {'build_cs': rel_of(root, bc[0]), 'public': sorted(set(deps['Public'])),
                                 'private': sorted(set(deps['Private'])), 'files': []}
                out[name]['files'].append(ch['rel'])
                break
    return out


def core_redirects(root, descs):
    """[(ini file, [lines])] from the project's DefaultEngine.ini and each touched plugin's Config/*.ini."""
    files = [Path(root, 'Config', 'DefaultEngine.ini')]
    for d in descs:
        if d['kind'] == 'plugin':
            files += sorted(Path(root, d['file']).parent.glob('Config/*.ini'))
    out = []
    for f in files:
        text = read_local(f)
        if text is None:
            continue
        lines, inside = [], False
        for line in split_lines(text):
            s = line.strip()
            if s.startswith('['):
                inside = s.lower() == '[coreredirects]'
                continue
            if inside and s and not s.startswith((';', '#')):
                lines.append(s)
        out.append((rel_of(root, f), lines))
    return out


def source_dirs(root):
    dirs = [Path(root, 'Source')] if Path(root, 'Source').is_dir() else []
    plug = Path(root, 'Plugins')
    if plug.is_dir():
        for r, ds, _ in os.walk(plug):
            if 'Source' in ds:
                dirs.append(Path(r, 'Source'))
                ds.remove('Source')
            ds[:] = [x for x in ds if not x.startswith(('.', '__')) and x not in ('Binaries', 'Intermediate', 'Content')]
    return dirs


def content_dirs(root):
    dirs = [Path(root, 'Content')] if Path(root, 'Content').is_dir() else []
    plug = Path(root, 'Plugins')
    if plug.is_dir():
        for r, ds, _ in os.walk(plug):
            if 'Content' in ds:
                dirs.append(Path(r, 'Content'))
                ds.remove('Content')
            ds[:] = [x for x in ds if not x.startswith(('.', '__')) and x not in ('Binaries', 'Intermediate', 'Source')]
    return dirs


DECL_HEAD = re.compile(r'^[\w:<>,\s\*&]*[\w>\*&]$')
CALL_HEAD_WORDS = {'return', 'else', 'co_return', 'co_await', 'co_yield', 'throw', 'case', 'do', 'new', 'delete'}


def declares(line, name):
    """True when the line declares or defines name rather than calling it:
    only a type stands before it ("void OpenDoor(", "virtual bool ADoor::OpenDoor(")."""
    m = re.search(r'(?:[A-Za-z_]\w*\s*::\s*)*~?\b' + re.escape(name) + r'\s*\(', line)
    if not m:
        return False
    head = line[:m.start()].strip()
    if not head or not DECL_HEAD.match(head):
        return False
    return re.split(r'[\s\*&]+', head.rstrip('*& '))[-1] not in CALL_HEAD_WORDS


def source_callers(root, names, changed_defs):
    """{name: [(rel, line, text)]} of C++ lines that call or bind each name.
    A declaration or a comment isn't a caller."""
    pats = {n: re.compile(r'(?:\b' + re.escape(n) + r'\s*\(|::\s*' + re.escape(n) + r'\b|"' + re.escape(n) + r'")')
            for n in names}
    hits = {n: [] for n in names}
    scanned = 0
    for d in source_dirs(root):
        for fp in ue_engine.walk_files(d, CODE_EXT, cap=SOURCE_CAP):
            scanned += 1
            text = read_local(fp)
            if not text:
                continue
            rel = rel_of(root, fp)
            present = [n for n in names if n in text]
            if not present:
                continue
            for i, line in enumerate(split_lines(text), 1):
                if line.lstrip().startswith(('//', '*', '/*')):
                    continue
                for n in present:
                    if pats[n].search(line) and (rel, i) not in changed_defs.get(n, ()) and not declares(line, n):
                        hits[n].append((rel, i, line.strip()[:160]))
    return hits, scanned


def asset_mentions(root, needles, skip=()):
    """{key: [rel]} of assets whose name table holds a needle. A needle is the
    name's FName entry: length, the text, a NUL. Matching the table rather
    than raw text keeps a name inside a longer name from counting."""
    want = {}
    for key, text in needles.items():
        b = text.encode('utf-8', errors='replace')
        want[key] = struct.pack('<i', len(b) + 1) + b + b'\0'
    hits = {k: [] for k in needles}
    scanned, capped = 0, False
    for d in content_dirs(root):
        files = ue_engine.walk_files(d, ASSET_EXT)
        capped = capped or len(files) >= ue_engine.ASSET_SCAN_CAP
        for fp in files:
            rel = rel_of(root, fp)
            if rel in skip:
                continue
            scanned += 1
            try:
                with open(fp, 'rb') as fh:
                    head = fh.read(ASSET_READ)
            except OSError:
                continue
            for k, b in want.items():
                if b in head:
                    hits[k].append(rel)
    return hits, scanned, capped


def package_name(rel):
    stem = os.path.splitext(rel.replace('\\', '/'))[0]
    m = re.match(r'(?:.*/)?Plugins/(?:.*/)?([^/]+)/Content/(.+)$', stem)
    if m:
        return f'/{m.group(1)}/{m.group(2)}'
    if stem.startswith('Content/'):
        return '/Game/' + stem[len('Content/'):]
    return None


def checklist_for(rel):
    low = rel.lower()
    if low.endswith(CODE_EXT):
        return 'C++: cpp-review-standards.md, every row, Engine unreal'
    if low.endswith('.umap'):
        return 'Level: not read (smartdiff skips levels). List it under Ambiguous as not reviewed'
    if low.endswith('.uasset'):
        return 'Asset: blueprint-review-standards.md'
    if low.endswith(('.build.cs', '.target.cs')):
        return 'Build rules: cpp-review-standards.md, Build & header hygiene'
    if low.endswith('.ini'):
        return 'Config: [CoreRedirects] and changed defaults, by hand'
    if low.endswith(('.uproject', '.uplugin')):
        return 'Descriptor: module and plugin lists'
    return 'No shipped checklist. Read it as text'


# ------------------------------------------------------------------ Blueprints through smartdiff

def call_main(fn, argv, log):
    """Run a smartdiff script's main(argv) here, its output to log. Returns
    the error it ended with, or None."""
    buf = io.StringIO()
    err = None
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            fn(argv)
    except SystemExit as e:
        if e.code not in (None, 0):
            err = str(e.code)
    except Exception as e:  # the pack reports a reader's crash as a gap, never as its own
        err = f'{type(e).__name__}: {e}'
    Path(log).write_text(buf.getvalue() + (f'\n{err}\n' if err else ''), encoding='utf-8')
    return err


def asset_gap(x):
    """The gap line for one asset of smartdiff's evidence, or None when it was
    compared. A move or rename leaves a redirector at the old path, so that
    line says where it points and the review follows the asset."""
    if x.get('redirects_to'):
        detail = f"{x['detail']} " if x.get('detail') else ""
        return (f"{x['file']} is a redirector, not a graph to review. {detail}"
                "Review the asset at its new path if this change holds it, and say so under Ambiguous.")
    if x.get('result') != 'compared':
        return f"{x['file']} wasn't compared ({x.get('result')}). List it under Ambiguous as not reviewed."
    return None


def blueprints(root, uproject, out, mode, cl, shelved, diff_path, title, gaps):
    """Run smartdiff's prepare and render steps. Returns the evidence, or None.
    They run in this process, so they read the same p4 and git this does."""
    if not ((SMARTDIFF / 'bp_prepare.py').is_file() and (SMARTDIFF / 'diffview.py').is_file()):
        gaps.append('smartdiff is not installed beside smartreview, so no Blueprint was read. '
                    'List every changed asset under Ambiguous as not reviewed.')
        return None
    if not uproject:
        gaps.append('No .uproject, which bp_prepare.py needs, so no Blueprint was read.')
        return None
    if str(SMARTDIFF) not in sys.path:
        sys.path.insert(0, str(SMARTDIFF))
    import bp_prepare  # noqa: E402  (smartdiff, beside smartreview)
    import diffview  # noqa: E402
    bp = Path(out, 'bp')
    argv = ['--project', str(uproject), '--out', str(bp)]
    if mode == 'p4':
        argv += ['--p4', '-c', cl] + (['--shelved'] if shelved else [])
    err = call_main(bp_prepare.main, argv, Path(out, 'bp-prepare.log'))
    if err or not Path(bp, 'manifest.json').is_file():
        gaps.append(f'bp_prepare.py failed ({err or "no manifest"}), so no Blueprint was read. See bp-prepare.log.')
        return None
    ev_path = Path(out, 'bp-evidence.json')
    err = call_main(diffview.main, [str(diff_path), '--blueprints', str(bp), '--evidence', str(ev_path),
                                    '-o', str(Path(out, 'review.html')), '--title', title],
                    Path(out, 'diffview.log'))
    if err or not ev_path.is_file():
        gaps.append(f'diffview.py failed ({err or "no evidence file"}), so the Blueprint diff is missing. '
                    'See diffview.log.')
        return None
    try:
        return json.loads(ev_path.read_text(encoding='utf-8'))
    except ValueError:
        gaps.append('bp-evidence.json did not parse.')
        return None


def gone_names(asset):
    """Names a Blueprint change removed or renamed, which something else may still call."""
    out = set()
    for c in asset.get('changes') or []:
        d = c.get('detail') or ''
        if c.get('section') == 'Variables':
            m = re.search(r'renamed from ([^;]+)', d)
            if m:
                out.add(m.group(1).strip())
            elif c.get('kind') == 'del':
                out.add(d.split(' : ')[0].strip())
        elif c.get('what') == 'graph' and c.get('kind') == 'del' and c.get('graph'):
            out.add(c['graph'].split(' › ')[-1])
    return {n for n in out if n and re.fullmatch(r'[\w ]+', n)}


# ------------------------------------------------------------------ the pack

def build(a):
    gaps = []
    start = Path(a.project).resolve() if a.project else Path.cwd()
    kind, pfile, pdir = ue_engine.find_project([start] + [Path(f).resolve() for f in a.files or []])
    if not kind:
        raise Failed(f'no .uproject, .uplugin or Build.cs above {start}. Pass --project.')
    if a.project and Path(a.project).suffix == '.uproject':
        kind, pfile, pdir = 'project', Path(a.project).resolve(), Path(a.project).resolve().parent
    if kind == 'plugin':  # a plugin inside a project reads as that project, so its callers count
        host = ue_engine.host_of(pdir)
        up = sorted(host.glob('*.uproject')) if host else []
        if up:
            kind, pfile, pdir = 'project', up[0], host
    if kind != 'project':
        pfile = None
    root = str(pdir)
    out = Path(a.out).resolve()
    if not is_outside(rel_of(root, out)):
        raise Failed(f'--out {out} is inside the project. Put the pack outside it, so the review writes nothing there.')
    stray = [f for f in a.files or [] if is_outside(rel_of(root, Path(f).resolve()))]
    if stray:
        raise Failed(f'--files names a file outside the project {root}: {", ".join(stray[:5])}')
    out.mkdir(parents=True, exist_ok=True)

    shelved, outside = bool(a.shelved), []
    if a.files:
        mode = 'files'
        changes = [{'rel': rel_of(root, Path(f).resolve()), 'status': 'given', 'base': None, 'current': None}
                   for f in a.files]
        gaps.append('Files given by hand have no base revision, so changed functions and the Blueprint diff '
                    'are unknown. Use --p4 -c <CL> or git for those.')
    elif a.p4:
        mode = 'p4'
        changes, shelved, outside = p4_changes(root, a.changelist, shelved)
    else:
        mode = 'git'
        changes = [{'rel': r, 'status': s, 'base': None if s == 'added' else 'HEAD',
                    'current': None if s == 'deleted' else 'workspace file'} for r, s in git_changes(root)]
    if outside:
        gaps.append(f'{len(outside)} file(s) in the change sit outside {root} and weren\'t gathered: '
                    + ', '.join(outside[:10]))
    label = (f'changelist {a.changelist} ({"shelved" if shelved else "pending, opened here"})' if mode == 'p4'
             else 'the git working tree against HEAD' if mode == 'git' else 'files given by hand')

    # Exactness of each base: a file that needs resolve isn't diffed against its real base.
    if mode == 'p4' and not shelved:
        try:
            st = p4_fstat(root, [c['depot'] for c in changes if c['status'] != 'added'])
        except Failed as e:
            st = {}
            gaps.append(f'p4 fstat failed, so each base revision is #have unchecked: {e}')
        for c in changes:
            s = st.get(c.get('depot'))
            if not s:
                continue
            if s.get('haveRev'):
                c['base'] = f"{c['depot']}#{s['haveRev']}"
            if 'unresolved' in s:
                c['needs_resolve'] = True
                gaps.append(f"{c['rel']} needs resolve, so its diff isn't against an exact base. Resolve, then re-run.")
            elif s.get('headRev') and s.get('haveRev') and s['headRev'] != s['haveRev']:
                c['newer_head'] = s['headRev']

    for c in changes:
        c['checklist'] = checklist_for(c['rel'])
        if c['rel'].lower().endswith('.umap'):
            gaps.append(f"{c['rel']} is a level, which smartdiff doesn't read. List it under Ambiguous as not reviewed.")

    eng = ue_engine.probe([root], [], not a.no_system)
    eng['standards_line'] = ue_engine.standards_line(eng)
    if not eng.get('version'):
        gaps.append('The engine version is unknown, so deprecation claims go under Ambiguous.')

    descs = descriptors(root, pfile, changes)
    mods = modules(root, changes)
    redirects = core_redirects(root, descs)

    diff_text = ''
    if mode != 'files':
        try:
            diff_text = session_diff(root, mode, a.changelist, shelved, changes, gaps)
        except Failed as e:
            gaps.append(f'The text diff failed: {e}')
    diff_path = out / 'session.diff'
    diff_path.write_text(diff_text, encoding='utf-8', newline='\n')
    lines = changed_lines(diff_text, root, changes)

    funcs, where, changed_defs = {}, {}, {}
    for c in changes:
        if not c['rel'].lower().endswith(CODE_EXT) or mode == 'files':
            continue
        new_l, old_l = lines.get(c['rel'], (set(), set()))
        if c['status'] == 'added':
            new_l = ALL_LINES
        old_t, new_t = side_texts(root, mode, c)
        if c['status'] == 'deleted' and old_t:
            old_l = ALL_LINES
        got, w = changed_functions(old_t, new_t, new_l, old_l)
        for name, st in got.items():
            funcs.setdefault(name, {'status': st, 'files': []})
            funcs[name]['files'].append(f"{c['rel']}:{w.get(name, 0)}")
            changed_defs.setdefault(name.split('::')[-1], set()).add((c['rel'], w.get(name, 0)))
    for n in a.functions or []:
        funcs.setdefault(n, {'status': 'named by hand', 'files': []})

    lookup = sorted({n.split('::')[-1].lstrip('~') for n in funcs})
    engine_called = sorted(n for n in lookup if n in ENGINE_HOOKS
                           or any(k.endswith(f'::{n}') and k.split('::')[-2] == n for k in funcs))
    lookup = [n for n in lookup if n not in engine_called and len(n) > 2]

    evidence = None
    assets = [c for c in changes if c['rel'].lower().endswith(ASSET_EXT)]
    if assets and mode != 'files':
        evidence = blueprints(root, str(pfile) if pfile else None, out, mode, a.changelist, shelved, diff_path,
                              f'Review of {label}', gaps)
    bp_gone, pkg_of = {}, {}
    for x in (evidence or {}).get('assets', []):
        bp_gone[x['file']] = sorted(gone_names(x))
        gap = asset_gap(x)
        if gap:
            gaps.append(gap)
    for c in assets:
        pkg = package_name(c['rel'])
        if pkg:
            pkg_of[c['rel']] = pkg

    t0 = time.time()
    src_hits, src_scanned = source_callers(root, lookup + sorted({n for v in bp_gone.values() for n in v}),
                                           changed_defs)
    needles = {f'name:{n}': n for n in lookup}
    needles.update({f'name:{n}': n for v in bp_gone.values() for n in v})
    needles.update({f'pkg:{r}': p for r, p in pkg_of.items()})
    asset_hits, assets_scanned, capped = asset_mentions(root, needles, skip=set(pkg_of))
    if capped:
        gaps.append(f'The asset scan stopped at {ue_engine.ASSET_SCAN_CAP} entries, so asset callers may be missing.')

    pack = {
        'schema': 1, 'change': label, 'mode': mode, 'root': root, 'project': str(pfile) if pfile else None,
        'build': 'not run (this pack is read-only)', 'engine': {k: eng.get(k) for k in (
            'kind', 'version', 'from', 'standards_line', 'engine_headers', 'conflicts')},
        'files': changes, 'descriptors': descs, 'modules': mods,
        'core_redirects': [{'file': f, 'lines': ls} for f, ls in redirects],
        'functions': {n: dict(v, callers=src_hits.get(n.split('::')[-1].lstrip('~'), [])[:MAX_CALLERS],
                              callers_total=len(src_hits.get(n.split('::')[-1].lstrip('~'), [])),
                              assets_naming_it=asset_hits.get(f"name:{n.split('::')[-1].lstrip('~')}", []))
                      for n, v in sorted(funcs.items())},
        'engine_called': engine_called,
        'blueprints': {'evidence': 'bp-evidence.json' if evidence else None,
                       'page': 'review.html' if evidence else None,
                       'assets': [{'file': x['file'], 'result': x.get('result'), 'base': x.get('base'),
                                   'current': x.get('current'), 'changes': len(x.get('changes') or []),
                                   'removed_or_renamed': bp_gone.get(x['file'], []),
                                   'callers_of_those': {n: {'source': src_hits.get(n, [])[:MAX_CALLERS],
                                                            'assets': asset_hits.get(f'name:{n}', [])}
                                                        for n in bp_gone.get(x['file'], [])},
                                   'assets_referencing_it': asset_hits.get(f"pkg:{x['file']}", [])}
                                  for x in (evidence or {}).get('assets', [])]},
        'scanned': {'source_files': src_scanned, 'assets': assets_scanned, 'seconds': round(time.time() - t0, 1)},
        'gaps': gaps,
    }
    (out / 'context.json').write_text(json.dumps(pack, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    (out / 'context.md').write_text(render(pack), encoding='utf-8', newline='\n')
    return pack


def render(p):
    L = [f"# Unreal context pack: {p['change']}", '',
         'Read-only. **Build: not run.** Nothing here was compiled, cooked, opened in the editor or saved.', '']
    e = p['engine']
    L += ['## Engine', '', f"- {e.get('standards_line') or 'Engine: unknown'}",
          f"- Engine headers: {e.get('engine_headers') or 'none found for that version'}",
          f"- Conflicts: {'; '.join(e.get('conflicts') or []) or 'none'}", '']
    L += ['## Files and the checklist each one takes', '', '| File | Status | Base | Current | Checklist |',
          '| --- | --- | --- | --- | --- |']
    for c in p['files']:
        flag = ' (needs resolve)' if c.get('needs_resolve') else f" (head is #{c['newer_head']})" if c.get('newer_head') else ''
        L.append(f"| {c['rel']} | {c['status']} | {c.get('base') or 'none'}{flag} | "
                 f"{c.get('current') or ('none' if c['status'] == 'deleted' else 'workspace file')} "
                 f"| {c['checklist']} |")
    L.append('')
    if p['descriptors']:
        L += ['## Project and plugins', '']
        for d in p['descriptors']:
            extra = (f"EngineAssociation {d.get('engine_association') or 'empty'}" if d['kind'] == 'project'
                     else f"EngineVersion {d.get('engine_version') or 'unset'}")
            L.append(f"- {d['file']}: {extra}. Modules: {', '.join(d.get('modules') or []) or 'none'}.")
            if d.get('plugins_enabled'):
                L.append(f"  Plugins enabled: {', '.join(d['plugins_enabled'])}.")
        L.append('')
    L += ['## Modules (Build.cs)', '']
    for name, m in sorted(p['modules'].items()):
        L.append(f"- {name} ({m['build_cs']}). Public: {', '.join(m['public']) or 'none'}. "
                 f"Private: {', '.join(m['private']) or 'none'}. Changed here: {', '.join(m['files'])}.")
    if not p['modules']:
        L.append('- No changed file sits under a Build.cs.')
    L += ['', '## CoreRedirects', '']
    for r in p['core_redirects']:
        L.append(f"{r['file']}: {len(r['lines'])} line(s)")
        if r['lines']:
            L += ['```ini', *r['lines'][:200], '```']
    if not p['core_redirects']:
        L.append('No Config/DefaultEngine.ini.')
    L += ['', '## Changed C++ functions and their callers', '',
          'Found by pattern, not a compiler. A caller is a text match to read, not a confirmed call.', '']
    for n, f in p['functions'].items():
        L.append(f"- `{n}`, {f['status']}, at {', '.join(f['files']) or 'no file'}.")
        for rel, ln, text in f['callers']:
            L.append(f'  - {rel}:{ln} `{text}`')
        if f['callers_total'] > len(f['callers']):
            L.append(f"  - and {f['callers_total'] - len(f['callers'])} more in context.json's count")
        if f['assets_naming_it']:
            L.append(f"  - Assets whose name table holds it: {', '.join(f['assets_naming_it'][:20])}")
        if not f['callers'] and not f['assets_naming_it']:
            L.append('  - No caller found in Source/, Plugins/*/Source or any asset.')
    if p['engine_called']:
        L.append(f"- The engine calls {', '.join(p['engine_called'])}, so their callers aren't listed.")
    if not p['functions']:
        L.append('- None found.')
    L += ['', '## Blueprint assets', '']
    bp = p['blueprints']
    if bp['evidence']:
        L += [f"Cite findings from {bp['evidence']} as `<asset> · <graph> · <node>`. The page is {bp['page']}.", '']
    for x in bp['assets']:
        L.append(f"- {x['file']}: {x['result']}, {x['changes']} change(s). Base {x.get('base') or 'none'}, "
                 f"current {x.get('current') or 'none'}.")
        for n, hits in x['callers_of_those'].items():
            who = hits['assets'] + [f'{r}:{ln}' for r, ln, _ in hits['source']]
            L.append(f"  - `{n}` was removed or renamed. Still named by: {', '.join(who[:20]) or 'nothing found'}")
        if x['assets_referencing_it']:
            L.append(f"  - Assets that reference it: {', '.join(x['assets_referencing_it'][:20])}")
    if not bp['assets']:
        L.append('- None read.')
    s = p['scanned']
    L += ['', f"Scanned {s['source_files']} source files and {s['assets']} assets in {s['seconds']} s.", '',
          '## Gaps', '']
    L += [f'- {g}' for g in p['gaps']] or ['- None.']
    return '\n'.join(L) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--out', required=True, help='folder for the pack, outside the project')
    ap.add_argument('--project', help='the .uproject, or a folder inside the project')
    ap.add_argument('--p4', action='store_true', help='read a Perforce changelist (needs -c)')
    ap.add_argument('-c', '--changelist', help='the changelist number')
    ap.add_argument('--shelved', action='store_true', help='read the shelf even when files are opened here')
    ap.add_argument('--files', nargs='+', help='review these files, with no base revision')
    ap.add_argument('--functions', nargs='+', help='also find callers for these names')
    ap.add_argument('--no-system', action='store_true', help="skip the machine's engine list, as ue_engine.py does")

    def usage(msg):
        print(f'ue_context.py: {msg}', file=sys.stderr)
        sys.exit(3)
    ap.error = usage
    a = ap.parse_args(argv)
    if (a.p4 or a.shelved) and not a.changelist:
        usage('--p4 needs -c <CL>.')
    if a.files and a.p4:
        usage('--files and --p4 pick different change sets. Use one.')
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    try:
        pack = build(a)
    except (Failed, OSError) as e:
        print(f'ue_context.py: {e}', file=sys.stderr)
        return 3
    out = Path(a.out)
    print(f"{out / 'context.md'}: {len(pack['files'])} files, {len(pack['functions'])} changed functions, "
          f"{len(pack['blueprints']['assets'])} assets read, {len(pack['gaps'])} gaps")
    return 2 if pack['gaps'] else 0


if __name__ == '__main__':
    sys.exit(main())
