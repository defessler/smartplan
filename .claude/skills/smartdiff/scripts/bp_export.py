"""bp_export: dump Blueprint assets to T3D text so diffview.py can diff them.

Runs inside the Unreal Editor's Python, usually headless:

  UnrealEditor-Cmd.exe Game.uproject -run=pythonscript -script="bp_export.py <manifest.json>"
      -unattended -nop4 -nosplash -NullRHI

bp_prepare.py writes the manifest and prints that command. For each asset it
exports the working-tree version (by package name) and the old revision (a
copy of the old file, staged under /Game/__SmartDiffOld/ because LoadPackage
won't read a file outside a mounted content root). An asset with "new_file"
in the manifest (a shelved revision) has its new side staged the same way,
instead of loaded from the workspace. The staged copies are removed again at
the end. Output per side, under <out>/<side>/:
  <flat>.json      {"schema": 2, "reader", "status", "package", "class", ...}
  <flat>.t3d       the asset and every subobject (graphs, nodes, pins, components)
  <flat>.cdo.t3d   a Blueprint's class default object (non-default class defaults)

A registry of readers picks how an asset is read, by its type or by what it
holds, never by its class name's text. The first reader that supports the
asset writes its export:
  blueprint  any Blueprint, Anim and Widget Blueprints included
  material   a Material or Material Function, whose saved form has no graph,
             only expressions that name their inputs
  edgraph    any other asset that holds editor graphs (Sound Cue, an opened
             Behavior Tree, a plugin's graph asset)
status is ok, load_failed (the editor couldn't load that revision),
unsupported (no reader supports the asset) or export_failed, so diffview.py
can tell a failed read from an asset that didn't change.
"""
import json, os, shutil, sys, urllib.parse
import unreal

STAGE = '__SmartDiffOld'
SCHEMA = 2
L = unreal.BlueprintEditorLibrary


def read_text(fn):
    with open(fn, 'rb') as fh:
        raw = fh.read()
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return raw.decode('utf-16')
    return raw.decode('utf-8-sig', errors='replace')


def export_t3d(obj, fn):
    t = unreal.AssetExportTask()
    t.object, t.filename = obj, fn
    t.automated, t.prompt, t.replace_identical = True, False, True
    try:
        ok = unreal.Exporter.run_asset_export_task(t)
    except Exception as e:  # noqa: BLE001 - report and keep going
        unreal.log_warning(f'smartdiff: export failed for {obj}: {e}')
        return False
    if ok and os.path.exists(fn):
        text = read_text(fn)  # normalise to UTF-8 for diffview
        with open(fn, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text)
    return bool(ok)


def graphs_in(asset):
    """The editor graphs saved inside the asset's package."""
    pkg = asset.get_outermost()
    try:
        return [g for g in unreal.ObjectIterator(unreal.EdGraph) if g.get_outermost() == pkg]
    except Exception as e:  # noqa: BLE001 - an engine without ObjectIterator reads as no graphs
        unreal.log_warning(f'smartdiff: could not list graphs: {e}')
        return []


def read_blueprint(asset, out_dir, flat, meta):
    parent = L.get_blueprint_parent_class(asset)
    meta['parent'] = parent.get_name() if parent else None
    meta['graphs'] = [str(n) for n in L.list_graph_names(asset)]
    meta['t3d'] = export_t3d(asset, os.path.join(out_dir, flat + '.t3d'))
    gen = L.generated_class(asset)
    if gen:
        cdo = unreal.get_default_object(gen)
        meta['cdo'] = export_t3d(cdo, os.path.join(out_dir, flat + '.cdo.t3d'))


def read_graphs(asset, out_dir, flat, meta):
    meta['graphs'] = [g.get_name() for g in graphs_in(asset)]
    meta['t3d'] = export_t3d(asset, os.path.join(out_dir, flat + '.t3d'))


def read_material(asset, out_dir, flat, meta):
    meta['t3d'] = export_t3d(asset, os.path.join(out_dir, flat + '.t3d'))


MATERIAL_TYPES = tuple(t for t in (getattr(unreal, 'Material', None), getattr(unreal, 'MaterialFunction', None)) if t)
# (name, supports, read). Order matters: a Blueprint holds graphs too.
READERS = [
    ('blueprint', lambda a: isinstance(a, unreal.Blueprint), read_blueprint),
    ('material', lambda a: bool(MATERIAL_TYPES) and isinstance(a, MATERIAL_TYPES), read_material),
    ('edgraph', lambda a: bool(graphs_in(a)), read_graphs),
]


def write_meta(out_dir, flat, meta):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, flat + '.json'), 'w', encoding='utf-8') as fh:
        json.dump(meta, fh, indent=1)
    return meta


def dump(asset, out_dir, flat, package, asked=None):
    os.makedirs(out_dir, exist_ok=True)
    loaded = asset.get_outermost().get_name()
    if asked and loaded.lower() != asked.lower():  # package names ignore case
        # A redirector: loading it hands back its target. Reading the target
        # would pass its contents off as this path's, so record the redirector,
        # as bp_read.py does from the file.
        unreal.log(f'smartdiff: {package} is a redirector to {loaded}')
        return write_meta(out_dir, flat, {'schema': SCHEMA, 'package': package, 'class': 'ObjectRedirector',
                                          'reader': None, 'status': 'unsupported', 'target': loaded})
    meta = {'schema': SCHEMA, 'package': package, 'class': asset.get_class().get_name(),
            'reader': None, 'status': 'unsupported'}
    for name, supports, read in READERS:
        if supports(asset):
            meta['reader'] = name
            try:
                read(asset, out_dir, flat, meta)
            except Exception as e:  # noqa: BLE001 - one asset's failure is that asset's result
                meta['error'] = str(e)
                meta['t3d'] = False
            meta['status'] = 'ok' if meta.get('t3d') else 'export_failed'
            break
    unreal.log(f'smartdiff: {package} read by {meta["reader"] or "no reader"}, {meta["status"]}')
    return write_meta(out_dir, flat, meta)


def failed(out_dir, flat, package, why):
    """A side the editor couldn't load still gets a record, so it can't pass for an absent one."""
    unreal.log_warning(f'smartdiff: {why}')
    return write_meta(out_dir, flat, {'schema': SCHEMA, 'package': package, 'reader': None,
                                      'status': 'load_failed', 'error': why})


def main():
    if len(sys.argv) < 2:
        unreal.log_error('smartdiff: usage bp_export.py <manifest.json>')
        return
    # bp_prepare percent-encodes the path, so a space, a tab or a non-ASCII
    # name survives the editor's argument split. The pieces are joined, then
    # decoded, so a plain path typed by hand works unless it holds a % and
    # two hex digits (50%AB), which decode too.
    manifest = urllib.parse.unquote(' '.join(sys.argv[1:]).strip().strip('"'))
    with open(manifest, encoding='utf-8') as fh:
        man = json.load(fh)
    out = man['out']
    content = unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_content_dir())
    stage_dir = os.path.join(content, STAGE)
    staged = []

    def dump_staged(src, slot, side, pkg, flat):
        """Copy a revision into the staging folder, load it from there and dump it."""
        base = pkg.rsplit('/', 1)[1]
        dst_dir = os.path.join(stage_dir, slot)
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, base + os.path.splitext(src)[1])
        shutil.copyfile(src, dst)
        staged.append(dst)
        stage_pkg = f'/Game/{STAGE}/{slot}/{base}'
        asset = unreal.load_asset(stage_pkg)
        try:
            if not asset:
                failed(os.path.join(out, side), flat, pkg, f'could not load {side} revision of {pkg}')
            else:
                dump(asset, os.path.join(out, side), flat, pkg, stage_pkg)
        finally:
            outer = asset.get_outermost() if asset else None
            asset = None  # no Python reference left on the object while it unloads
            release(stage_pkg, outer)

    def release(stage_pkg, outer):
        """Unload the staged package so its linker drops the file before cleanup.
        A redirector loads its target, so the loaded asset's package isn't always
        the staged one, and a failed load can leave the staged one half loaded."""
        packages = [outer] if outer else []
        find = getattr(unreal, 'find_package', None)
        try:
            held = find(stage_pkg) if find else None
        except Exception:  # noqa: BLE001 - not loaded is the usual answer
            held = None
        if held and held not in packages:
            packages.append(held)
        if packages:
            try:
                unreal.EditorLoadingAndSavingUtils.unload_packages(packages)
            except Exception as e:  # noqa: BLE001 - the cleanup below still tries
                unreal.log_warning(f'smartdiff: could not unload {stage_pkg}: {e}')

    try:
        for i, a in enumerate(man['assets']):
            pkg, flat = a['package'], a['flat']
            # A dot in a package path would read as an object name, so slots are a0, n0, a1...
            if a.get('new_file'):  # a shelved revision, not in the workspace
                dump_staged(a['new_file'], f'n{i}', 'new', pkg, flat)
            elif a.get('new'):
                asset = unreal.load_asset(pkg)
                if asset:
                    dump(asset, os.path.join(out, 'new'), flat, pkg, pkg)
                else:
                    failed(os.path.join(out, 'new'), flat, pkg, f'could not load {pkg}')
            if a.get('old_file'):
                dump_staged(a['old_file'], f'a{i}', 'old', pkg, flat)
    finally:
        if staged:
            unreal.SystemLibrary.collect_garbage()
            for fn in staged:
                if os.path.exists(fn):
                    try:
                        os.remove(fn)
                    except OSError as e:
                        unreal.log_warning(f'smartdiff: remove {fn} by hand: {e}')
            shutil.rmtree(stage_dir, ignore_errors=True)


main()
