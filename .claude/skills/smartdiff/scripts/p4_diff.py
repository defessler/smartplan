#!/usr/bin/env python3
"""p4_diff: write a Perforce change as one git-style diff that diffview.py
reads, with every file opened for add, edit or delete. Python stdlib only.

  python p4_diff.py -o work/session.diff               # every opened file
  python p4_diff.py -o work/session.diff -c CL         # one changelist
  python p4_diff.py -o work/session.diff -c CL --shelved

`p4 diff -du` covers files opened for edit and nothing else, and `p4
describe -S -du` prints no lines for a shelved add or delete, so either one
alone leaves part of a change off the page. This reads both sides of each
file instead, the old one with `p4 print` and the new one from the workspace
or the shelf, and diffs them here. -c on a changelist with nothing opened
reads its shelf, as bp_prepare.py does. Paths are relative to the workspace
root, or the depot path when the client view doesn't map a file.
Read-only: it runs p4 opened, describe, where and print.
"""
import argparse, array, bisect, collections, difflib, math, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bp_prepare  # noqa: E402  (run, the PATH-only p4 lookup)

ASSET_EXT = bp_prepare.ASSET_EXT
BINARY_TYPES = ('binary', 'apple', 'resource', 'utf16')


def ztag(text):
    """Records from `p4 -ztag` output, one dict per blank-line-separated block."""
    recs, cur = [], {}
    for line in text.split('\n'):
        line = line.rstrip('\r')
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


def status_of(action):
    return 'added' if 'add' in action or 'branch' in action else \
           'deleted' if 'delete' in action else 'modified'


def where(run, root, depots):
    """{depotFile: (client-relative path, local path)} for the mapped ones."""
    if not depots:
        return {}
    out = {}
    text = run(['p4', '-ztag', '-x', '-', 'where'], root, stdin=('\n'.join(depots) + '\n').encode('utf-8'))
    for r in ztag(text):
        if 'depotFile' in r and 'unmap' not in r and r.get('clientFile', '').startswith('//'):
            out[r['depotFile']] = (unescape(r['clientFile'][2:].split('/', 1)[-1]), r.get('path'))
    return out


def unescape(spec):
    """A file name as written, from a depot or client path that keeps p4's
    escapes for @, #, % and * (src/a%40b.txt is src/a@b.txt). One pass, so
    %2540 stays %40."""
    return re.sub(r'%(40|23|25|2[Aa])', lambda m: chr(int(m.group(1), 16)), spec)


def changes(run, root, cl=None, shelved=False):
    """[{rel, status, depot, base, current, local, type}] and whether the shelf
    was read. base and current are what `p4 print` takes. A None current with
    a local path means the workspace file."""
    opened, failed = [], None
    if not shelved:
        # `opened -c` lists a changelist's files whichever workspace has them
        # open, so a shelf read from a second workspace would look opened here.
        # Plain `opened` lists this workspace's, and change picks the changelist.
        try:
            opened = [r for r in ztag(run(['p4', '-ztag', 'opened'], root))
                      if 'depotFile' in r and (not cl or r.get('change') == cl)]
        except Exception as e:  # noqa: BLE001 - a shelf can still be read with no workspace
            if not cl:
                raise
            failed = e
    shelf = []
    if cl and not opened:
        fields = {}
        for line in run(['p4', '-ztag', 'describe', '-S', '-s', cl], root).split('\n'):
            m = re.match(r'^\.\.\. (depotFile|action|rev|type)(\d+) (.*)$', line.rstrip('\r'))
            if m:
                fields.setdefault(int(m.group(2)), {})[m.group(1)] = m.group(3)
        shelf = [f for _, f in sorted(fields.items()) if 'depotFile' in f]
        if failed and not shelf:
            raise failed
        shelved = shelved or bool(shelf)
    rows = shelf if shelved else opened
    mapped = where(run, root, [r['depotFile'] for r in rows])
    out = []
    for r in rows:
        depot, st = r['depotFile'], status_of(r.get('action', 'edit'))
        rel, local = mapped.get(depot, (unescape(depot.lstrip('/')), None))
        if shelved:
            rev = r.get('rev', '')
            base = f'{depot}#{rev}' if st != 'added' and rev.isdigit() else None
            cur = None if st == 'deleted' else f'{depot}@={cl}'
            if base is None and st == 'modified':
                st = 'added'
        else:
            base = None if st == 'added' else f'{depot}#have'
            cur = None
        out.append({'rel': rel, 'status': st, 'depot': depot, 'base': base, 'current': cur,
                    'local': local, 'type': r.get('type', '')})
    return out, shelved


def quote(rel):
    """A path as git writes it: C-quoted when it holds a quote, a backslash or
    a control character, as it is otherwise."""
    if not any(c in '"\\' or ord(c) < 32 or ord(c) == 127 for c in rel):
        return rel
    esc = {'"': '\\"', '\\': '\\\\', '\t': '\\t', '\n': '\\n', '\r': '\\r'}
    return '"' + ''.join(esc.get(c) or (f'\\{ord(c):03o}' if ord(c) < 32 or ord(c) == 127 else c)
                         for c in rel) + '"'


def split_lines(text):
    """Lines with their ends, split on LF only, as git does. str.splitlines()
    also breaks at a form feed, U+2028 or NEL, which would cut a line in two."""
    parts = text.split('\n')
    return [p + '\n' for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _range(start, stop):
    first, length = start + 1, stop - start
    if length == 1:
        return f'{first}'
    return f'{first - 1 if not length else first},{length}'


EXACT_LINES = 2000  # a changed middle up to this many lines gets the exact matcher
FEW_EDITS = 5000  # past EXACT_LINES, Myers' search gives up after this many line edits
TRACE_INTS = 8_000_000  # and once its walk-back record holds this many (about 2,800 edits)
REPEAT_COST = 20  # Myers goes first once difflib's cost passes this many per line
GIVE_UPS = 3  # windowed() skips the search for a while after this many dense windows in a row
RUN = 16  # run_anchors() splits at runs of this many lines found once on each side
RUN_EXTRA = 4  # and, when its blocks cover little, keeps one only if it matches this many lines past one run
RUN_COVER = 0.01  # "little": under this share of the shorter side (a rewrite's chance runs cover ~0.02%)
SMALL_SIDE = 64  # a big stretch with one side this small goes to lopsided()


def myers(a, b, limit, work=None):
    """Opcodes for a shortest edit from a to b by Myers' O(ND) search, or None
    past limit edits or once its steps pass work (by default 50 per line).
    Its cost grows with the edits, not the lines, so a small change in a big
    file of repeated lines stays small and fast. The work cap bounds the
    time spent before giving up."""
    n, m = len(a), len(b)
    limit = min(limit, n + m)  # no shortest edit is longer, and v stays small
    off = limit + 1
    budget = 50 * (n + m) + 10000 if work is None else work
    v, trace, spent, kept = [0] * (2 * limit + 3), [], 0, 0
    for d in range(limit + 1):
        # Only diagonals -d-1..d+1 are read when walking back, so that slice
        # is all a step keeps, as 4-byte ints (TRACE_INTS of them is 32 MB).
        trace.append((off - d - 1, array.array('i', v[off - d - 1:off + d + 2])))
        kept += 2 * d + 3
        if spent > budget or kept > TRACE_INTS:
            return None
        for k in range(-d, d + 1, 2):
            x = v[off + k + 1] if k == -d or (k != d and v[off + k - 1] < v[off + k + 1]) else v[off + k - 1] + 1
            y = x - k
            start = x
            while x < n and y < m and a[x] == b[y]:
                x, y = x + 1, y + 1
            spent += 1 + x - start
            v[off + k] = x
            if x >= n and y >= m:
                return _ops_from_trace(trace, n, m, off)
    return None


def _ops_from_trace(trace, n, m, off):
    steps, x, y = [], n, m  # backwards: ('=', 1, 1), ('-', 1, 0), ('+', 0, 1)
    for d in range(len(trace) - 1, -1, -1):
        (base, s), k = trace[d], x - y
        at = lambda kk: s[off + kk - base]
        pk = k + 1 if k == -d or (k != d and at(k - 1) < at(k + 1)) else k - 1
        px = at(pk)
        py = px - pk
        while x > px and y > py:
            steps.append('=')
            x, y = x - 1, y - 1
        if d:
            steps.append('+' if x == px else '-')
        x, y = px, py
    ops, i, j = [], 0, 0
    for s in reversed(steps):
        di, dj = (1, 1) if s == '=' else (1, 0) if s == '-' else (0, 1)
        tag = 'equal' if s == '=' else 'change'
        if ops and ops[-1][0] == tag:
            t, i1, i2, j1, j2 = ops[-1]
            ops[-1] = (t, i1, i2 + di, j1, j2 + dj)
        else:
            ops.append((tag, i, i + di, j, j + dj))
        i, j = i + di, j + dj
    name = lambda o: o[0] if o[0] == 'equal' else 'replace' if o[1] < o[2] and o[3] < o[4] \
        else 'delete' if o[1] < o[2] else 'insert'
    return [(name(o),) + o[1:] for o in ops]


def anchors(a, b):
    """Patience diff's anchors: lines found once in a and once in b, the
    longest run of them in the same order on both sides, as (i, j) pairs."""
    ca, cb = collections.Counter(a), collections.Counter(b)
    at_b = {x: j for j, x in enumerate(b) if cb[x] == 1 and ca[x] == 1}
    return longest_chain([(i, at_b[x]) for i, x in enumerate(a) if x in at_b])


def longest_chain(pairs):
    """The longest run of (i, j) pairs, in order of i, whose j also rises
    (patience sorting with bisect). Each j appears once."""
    tails, ends, prev = [], [], [-1] * len(pairs)
    for p, (_, j) in enumerate(pairs):
        k = bisect.bisect_left(tails, j)
        prev[p] = ends[k - 1] if k else -1
        if k == len(tails):
            tails.append(j)
            ends.append(p)
        else:
            tails[k], ends[k] = j, p
    out, p = [], ends[-1] if ends else -1
    while p >= 0:
        out.append(pairs[p])
        p = prev[p]
    return out[::-1]


def grouped(a, b, context):
    """difflib's hunk groups for a against b. The common head and tail match
    first, so only the changed middle reaches SequenceMatcher, which slows
    quadratically on repetitive text (minutes for a large generated file).
    A middle past EXACT_LINES splits at patience anchors, so each stretch
    between two unique lines is diffed alone, and see middle() for those."""
    n, lo, hi = min(len(a), len(b)), 0, 0
    while lo < n and a[lo] == b[lo]:
        lo += 1
    while hi < n - lo and a[-1 - hi] == b[-1 - hi]:
        hi += 1
    ma, mb = a[lo:len(a) - hi], b[lo:len(b) - hi]
    if max(len(ma), len(mb)) > EXACT_LINES:
        # One stretch at a time keeps every SequenceMatcher small. Run whole,
        # difflib rescans most of the middle for each match it finds, which a
        # file of short runs between unique lines makes quadratic.
        mid = stitched(ma, mb, [(i, j, 1) for i, j in anchors(ma, mb)])
    else:
        mid = middle(ma, mb)
    ops = [('equal', 0, lo, 0, lo)] if lo else []
    ops += [(t, i1 + lo, i2 + lo, j1 + lo, j2 + lo) for t, i1, i2, j1, j2 in mid]
    if hi:
        ops.append(('equal', len(a) - hi, len(a), len(b) - hi, len(b)))
    merged = []
    for op in ops:
        if op[1] == op[2] and op[3] == op[4]:
            continue
        if merged and op[0] == 'equal' == merged[-1][0]:
            merged[-1] = ('equal', merged[-1][1], op[2], merged[-1][3], op[4])
        else:
            merged.append(op)
    sm = difflib.SequenceMatcher(None, (), ())
    sm.get_opcodes = lambda: merged  # get_grouped_opcodes reads the opcodes from here
    return sm.get_grouped_opcodes(context)


def middle(ma, mb):
    """Opcodes for one changed stretch, its common head and tail matched
    first. Up to EXACT_LINES, Myers' search, or difflib's exact matcher if
    that gives up. Past that, a stretch of repeated lines goes to Myers,
    which is exact and fast while the edit is small, and past its limits to
    windowed(). Unique lines go to difflib with its most common lines
    skipped (autojunk). Always correct, not always the shortest."""
    n, lo, hi = min(len(ma), len(mb)), 0, 0
    while lo < n and ma[lo] == mb[lo]:
        lo += 1
    while hi < n - lo and ma[-1 - hi] == mb[-1 - hi]:
        hi += 1
    if lo or hi:  # an unchanged stretch costs nothing, a changed one shrinks to its edits
        core = [(t, i1 + lo, i2 + lo, j1 + lo, j2 + lo)
                for t, i1, i2, j1, j2 in middle(ma[lo:len(ma) - hi], mb[lo:len(mb) - hi])]
        return [('equal', 0, lo, 0, lo)] + core + [('equal', len(ma) - hi, len(ma), len(mb) - hi, len(mb))]
    if not ma or not mb:
        return [('insert' if mb else 'delete', 0, len(ma), 0, len(mb))] if ma or mb else []
    big = max(len(ma), len(mb)) > EXACT_LINES
    if big and min(len(ma), len(mb)) <= SMALL_SIDE:
        return lopsided(ma, mb)
    if not big:
        # Myers' shortest edit goes first, as in git. difflib's longest match
        # can slip a period on repeated lines and widen the edit.
        return myers(ma, mb, FEW_EDITS) or difflib.SequenceMatcher(None, ma, mb, autojunk=False).get_opcodes()
    # autojunk skips lines that make up over 1% of the new side. When those
    # are most of it, its matches have nothing to anchor on and a small edit
    # can widen to the whole stretch. difflib's time grows with how often each
    # line it keeps repeats on both sides (cost), so lines that each repeat
    # just under the cut make it slow. Either way it's the wrong tool.
    ca, cb = collections.Counter(ma), collections.Counter(mb)
    cut = len(mb) // 100 + 1
    junk = sum(c for c in cb.values() if c > cut)
    cost = sum(ca[x] * c for x, c in cb.items() if c <= cut)
    if junk * 2 > len(mb) or cost > REPEAT_COST * len(mb):
        # Too many edits for one search: split at runs of lines found once on
        # each side, which resync after a long inserted block where no single
        # line is unique, and window only what has none.
        runs = None if (mid := myers(ma, mb, FEW_EDITS)) else run_anchors(ma, mb)
        return mid or (stitched(ma, mb, runs) if runs else windowed(ma, mb))
    return difflib.SequenceMatcher(None, ma, mb, autojunk=True).get_opcodes()


def stitched(ma, mb, blocks):
    """Opcodes for ma against mb with each (i, j, n) block equal, n lines from
    i and j, and each stretch between blocks diffed by middle()."""
    ops, pi, pj = [], 0, 0
    for i, j, n in blocks + [(len(ma), len(mb), 0)]:
        ops += [(t, i1 + pi, i2 + pi, j1 + pj, j2 + pj) for t, i1, i2, j1, j2 in middle(ma[pi:i], mb[pj:j])]
        if n:
            ops.append(('equal', i, i + n, j, j + n))
        pi, pj = i + n, j + n
    return ops


def run_anchors(a, b, k=None, extra=None):
    """Equal blocks (i, j, n) built from runs of k lines found once in a and
    once in b, the longest chain of them in order on both sides. In repeated
    lines no one line is unique, but a run of RUN almost always is, and with
    few distinct lines the run grows until chance matches are about one.
    Consecutive runs on one diagonal merge into a block. When the blocks
    cover under RUN_COVER of the shorter side, which a rewrite's chance
    matches do, each must also reach `extra` (RUN_EXTRA) lines past a single
    run: a real unchanged stretch does that, a chance match almost never. A
    chance match would split a rewrite and cost every piece a failed search."""
    extra = RUN_EXTRA if extra is None else extra
    if not k:
        kinds = max(len(set(a).union(b)), 2)
        k = max(RUN, min(64, math.ceil(math.log(max(len(a), 1) * max(len(b), 1)) / math.log(kinds))))
    if len(a) < k or len(b) < k:
        return []
    ha = [hash(tuple(a[i:i + k])) for i in range(len(a) - k + 1)]
    hb = [hash(tuple(b[j:j + k])) for j in range(len(b) - k + 1)]
    ca, cb = collections.Counter(ha), collections.Counter(hb)
    at_b = {h: j for j, h in enumerate(hb) if cb[h] == 1 and ca[h] == 1}
    pairs = [(i, at_b[h]) for i, h in enumerate(ha) if h in at_b and a[i:i + k] == b[at_b[h]:at_b[h] + k]]
    chain = longest_chain(pairs)
    merged, t = [], 0
    while t < len(chain):
        u = t
        while u + 1 < len(chain) and chain[u + 1] == (chain[u][0] + 1, chain[u][1] + 1):
            u += 1
        merged.append((chain[t][0], chain[t][1], u - t + k))  # the merged runs match this many lines
        t = u + 1
    if sum(n for _, _, n in merged) < RUN_COVER * min(len(a), len(b)):
        merged = [m for m in merged if m[2] >= k + extra]
    out, ei, ej = [], 0, 0
    for i, j, n in merged:
        d = max(ei - i, ej - j, 0)  # in order on both sides, so trim any overlap with the last block
        if n - d > 0:
            out.append((i + d, j + d, n - d))
            ei, ej = i + n, j + n
    return out


def lopsided(ma, mb):
    """difflib for a stretch with one side of at most SMALL_SIDE lines and the
    other large, the remains of a long block insert or delete. Its index goes
    on the small side, so each match scans the large side once."""
    if len(mb) <= len(ma):
        return difflib.SequenceMatcher(None, ma, mb, autojunk=False).get_opcodes()
    flip = {'insert': 'delete', 'delete': 'insert'}
    return [(flip.get(t, t), j1, j2, i1, i2)
            for t, i1, i2, j1, j2 in difflib.SequenceMatcher(None, mb, ma, autojunk=False).get_opcodes()]


def windowed(a, b):
    """Opcodes for a against b, EXACT_LINES of each at a time, for repeated
    lines with more edits than Myers' search takes whole. Each window's
    shortest edit is kept up to its halfway mark on both sides, since its far
    end is forced to meet the window's edge, and the next window starts
    there. Time grows with the lines, and the edit stays near the shortest
    unless a single block insert or delete is longer than half a window.
    A window too dense for the search goes to difflib alone. After GIVE_UPS
    of those in a row, the search is skipped for a while, twice as long
    after each retry that fails too, so a rewrite doesn't pay for it on
    every window. A retry that works starts the count over."""
    ops, i, j, size, misses, skip, wait = [], 0, 0, max(EXACT_LINES, 2), 0, 0, GIVE_UPS
    half = size // 2
    while i < len(a) or j < len(b):
        wa, wb = a[i:i + size], b[j:j + size]
        last = i + size >= len(a) and j + size >= len(b)
        if not wa or not wb:
            part = [('insert' if wb else 'delete', 0, len(wa), 0, len(wb))]
        elif skip:
            skip -= 1
            part = difflib.SequenceMatcher(None, wa, wb, autojunk=True).get_opcodes()
        else:
            part = myers(wa, wb, FEW_EDITS)
            if part:
                misses, wait = 0, GIVE_UPS
            else:
                misses += 1
                if misses >= GIVE_UPS:
                    skip, wait = wait, min(wait * 2, 64)
                part = difflib.SequenceMatcher(None, wa, wb, autojunk=True).get_opcodes()
        ni, nj = i + len(wa), j + len(wb)  # the whole window, if nothing stops it short
        if not last:
            for t, i1, i2, j1, j2 in part:
                if t == 'equal':
                    keep = min(min(i2, half) - i1, min(j2, half) - j1)
                    if keep < i2 - i1:  # crosses the halfway mark on either side
                        keep = max(keep, 0)
                        if keep:
                            ops.append(('equal', i + i1, i + i1 + keep, j + j1, j + j1 + keep))
                        ni, nj = i + i1 + keep, j + j1 + keep
                        break
                elif (i2 > half or j2 > half) and (i1 or j1):
                    ni, nj = i + i1, j + j1  # this edit goes whole to the next window
                    break
                ops.append((t, i + i1, i + i2, j + j1, j + j2))
            else:
                ni, nj = i + len(wa), j + len(wb)
        else:
            ops += [(t, i + i1, i + i2, j + j1, j + j2) for t, i1, i2, j1, j2 in part]
        i, j = ni, nj
    return ops


def file_diff(rel, status, old, new, context=5, binary=False):
    """One file's git-style diff. old and new are bytes, None for a side that
    doesn't exist. Text is compared line by line, bytes kept as they are."""
    a_name, b_name = quote('a/' + rel), quote('b/' + rel)
    head = f'diff --git {a_name} {b_name}\n'
    if status == 'added':
        head += 'new file mode 100644\n'
    elif status == 'deleted':
        head += 'deleted file mode 100644\n'
    old_n = '/dev/null' if status == 'added' else a_name
    new_n = '/dev/null' if status == 'deleted' else b_name
    sides = [x for x in (old, new) if x]
    if binary or any(b'\0' in x[:8000] for x in sides):
        return head + (f'Binary files {old_n} and {new_n} differ\n' if old != new else '')
    old, new = old or b'', new or b''
    # A workspace on CRLF line ends holds what the depot stores with LF, and
    # `p4 diff` doesn't call that a change either.
    if (b'\r\n' in old) != (b'\r\n' in new) and (old and new):
        old, new = old.replace(b'\r\n', b'\n'), new.replace(b'\r\n', b'\n')
    a = split_lines(old.decode('utf-8', 'surrogateescape'))
    b = split_lines(new.decode('utf-8', 'surrogateescape'))
    body = []
    for group in grouped(a, b, context):
        (i1, i2), (j1, j2) = (group[0][1], group[-1][2]), (group[0][3], group[-1][4])
        body.append(f'@@ -{_range(i1, i2)} +{_range(j1, j2)} @@\n')
        for tag, x1, x2, y1, y2 in group:
            rows = [(' ', ln) for ln in a[x1:x2]] if tag == 'equal' else \
                [('-', ln) for ln in a[x1:x2]] + [('+', ln) for ln in b[y1:y2]]
            for mark, ln in rows:
                body.append(mark + ln if ln.endswith('\n') else f'{mark}{ln}\n\\ No newline at end of file\n')
    if not body and status == 'modified':
        return ''
    return head + (f'--- {old_n}\n+++ {new_n}\n' + ''.join(body) if body else '')


def session_diff(run, root, chs, context=5):
    """The diff text for changes() rows, and the files it couldn't read."""
    parts, problems = [], []
    for ch in chs:
        rel, st = ch['rel'], ch['status']
        binary = rel.lower().endswith(ASSET_EXT) or any(t in ch.get('type', '') for t in BINARY_TYPES)
        try:
            old = run(['p4', 'print', '-q', ch['base']], root, binary=True) if st != 'added' and ch.get('base') else None
            if st == 'deleted':
                new = None
            elif ch.get('current'):
                new = run(['p4', 'print', '-q', ch['current']], root, binary=True)
            else:
                with open(ch.get('local') or os.path.join(root, rel), 'rb') as fh:
                    new = fh.read()
        except Exception as e:  # noqa: BLE001 - one file's failure is that file's, not the change's
            problems.append(f'{rel}: {e}')
            continue
        if st == 'modified' and old is None:
            problems.append(f'{rel}: no old revision to compare')
            continue
        parts.append(file_diff(rel, st, old, new, context, binary))
    text = ''.join(parts)
    return text.encode('utf-8', 'surrogateescape'), problems


def main(argv=None):
    ap = argparse.ArgumentParser(description='Write a Perforce change as a git-style diff for diffview.py.')
    ap.add_argument('-o', '--out', required=True, help='the diff file to write')
    ap.add_argument('-c', dest='cl', help='one changelist (a number or default) instead of every opened file')
    ap.add_argument('--shelved', action='store_true',
                    help='read the changelist from its shelf (automatic when -c names one with nothing opened)')
    ap.add_argument('-U', dest='context', type=int, default=5, help='context lines (default 5)')
    a = ap.parse_args(argv)
    if a.shelved and not a.cl:
        ap.error('--shelved needs -c <CL>')
    root = os.getcwd()
    try:
        chs, shelved = changes(bp_prepare.run, root, a.cl, a.shelved)
        data, problems = session_diff(bp_prepare.run, root, chs, a.context)
    except RuntimeError as e:
        sys.exit(str(e))
    with open(a.out, 'wb') as fh:
        fh.write(data)
    count = {s: sum(c['status'] == s for c in chs) for s in ('modified', 'added', 'deleted')}
    src = f'the shelf of {a.cl}' if shelved else f'changelist {a.cl}' if a.cl else 'every opened file'
    print(f'{a.out}: {len(chs)} files from {src} ({count["modified"]} edited, '
          f'{count["added"]} added, {count["deleted"]} deleted)')
    for p in problems:
        print(f'  not in the diff: {p}', file=sys.stderr)
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
