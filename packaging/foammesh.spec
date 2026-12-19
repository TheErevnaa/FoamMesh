# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform one-folder PyInstaller definition for FoamMesh."""
import sys
from pathlib import Path

SPEC_LOCATION = Path(SPECPATH).resolve()
SPEC_DIR = SPEC_LOCATION if SPEC_LOCATION.is_dir() else SPEC_LOCATION.parent
ROOT = SPEC_DIR.parent
ICON_ICO = ROOT / 'src' / 'resources' / 'branding' / 'foammesh.ico'
ICON_ICNS = ROOT / 'src' / 'resources' / 'branding' / 'foammesh.icns'
VERSION_INFO = ROOT / 'packaging' / 'windows' / 'version_info.txt'
RUNTIME_HOOK = SPEC_DIR / 'pyi_rth_foammesh_diagnostics.py'
SRC = ROOT / 'src'

sys.path.insert(0, str(SPEC_DIR))
import version_resource  # noqa: E402  (packaging/version_resource.py)

BYTECODE_SUFFIXES = frozenset({'.pyc', '.pyo'})


def tree(source, prefix):
    """Every file under `source`, as PyInstaller (file, destination-dir) pairs.

    PyInstaller's (directory, name) form copies a directory wholesale, which is
    the wrong shape for these two trees. `src/resources` is an importable
    package, so merely starting the app -- or running any script with
    PYTHONPATH=src -- leaves a `__pycache__` beside its source, and the next
    build shipped it: two builds of identical source produced 5,496 and 5,498
    entries, differing only by the .pyc files under `resources/`. That made the
    contents of a release depend on whether anyone had run the app before
    packaging. Listing the files ourselves is what keeps byte-compiled
    droppings out, and it covers `docs/` too in case anything importable ever
    lands there.
    """
    collected = []
    for path in sorted(source.rglob('*')):
        if not path.is_file():
            continue
        if '__pycache__' in path.parts or path.suffix in BYTECODE_SUFFIXES:
            continue
        collected.append((str(path), str(Path(prefix) / path.parent.relative_to(source))))
    return collected


# Plan 41 GN25e: the size-field tool ships inside the program (the app copies it
# into the user's WSL distribution on request). tree() below collects it; the
# build stops here if it is missing, as it would otherwise ship without it.
SIZEFIELD_TOOL = ROOT / 'src' / 'resources' / 'sizefield' / 'linux-x86_64' / 'foammesh-sizefield'
if not SIZEFIELD_TOOL.is_file():
    raise SystemExit(f'{SIZEFIELD_TOOL} is missing: the packaged app could not set up automatic sizing')

# Plan 48 GM16a (DP-2901): FoamMesh's own Gmsh build ships the same way (the
# app installs it into the user's WSL distribution with "Set up FoamMesh's
# Gmsh"); without it the High-order tools' patch fields would have no Gmsh.
GMSH_BUNDLE = ROOT / 'src' / 'resources' / 'gmsh_runtime' / 'linux-x86_64' / 'gmsh-4.15.2-revoropt-6.tar.gz'
if not GMSH_BUNDLE.is_file():
    raise SystemExit(f'{GMSH_BUNDLE} is missing: the packaged app could not set up its own Gmsh')

# DP-7190: the user manual ships inside the program (Help > User manual opens
# docs/manual/index.html); tree(ROOT / 'docs') below collects it. Install the
# built public site first: scripts/manual/install_manual.py --site <site>.
# Without it a build warns (Help > User manual falls back to the getting-started
# guide); a release build (FOAMMESH_RELEASE_BUILD=1) stops.
USER_MANUAL = ROOT / 'docs' / 'manual' / 'index.html'
if not USER_MANUAL.is_file():
    _manual_message = (f'{USER_MANUAL} is missing: the packaged app would have no user manual '
                       '(run scripts/manual/install_manual.py --site <built public site>)')
    if os.environ.get('FOAMMESH_RELEASE_BUILD') == '1':
        raise SystemExit(_manual_message + ' (FOAMMESH_RELEASE_BUILD=1)')
    print('WARNING: ' + _manual_message, file=sys.stderr)

datas = [
    *tree(ROOT / 'src' / 'resources', 'resources'),
    *tree(ROOT / 'docs', 'docs'),
    (str(ROOT / 'LICENSE'), '.'),
    (str(ROOT / 'NOTICE'), '.'),
    (str(ROOT / 'THIRD_PARTY.md'), '.'),
    # The .foamcad reader checks FoamCAD's hand-off against this schema,
    # which it reads from beside its own module.
    (str(ROOT / 'src' / 'foammesh' / 'core' / 'import_export'
         / 'foamcad_handoff.schema.json'),
     'foammesh/core/import_export'),
]
hiddenimports = [
    'resource_rc', 'PySide6.QtSvg',
    # Engine packages use lazy module exports so PyInstaller cannot discover
    # the registry reached by frozen package qualification and fresh cases.
    'foammesh.core.engine.registry',
    # DP-2729: the engine switch (mesh.engine.select) reaches this one lazily.
    'foammesh.core.engine.selection',
    # VTK creates these backends through factories, so static analysis cannot
    # see them even though the application imports their public wrappers.
    'vtkmodules.vtkRenderingOpenGL2', 'vtkmodules.vtkInteractionStyle',
    # Plan 46: the local API (--api-attach) is imported only when it is
    # switched on, and uvicorn picks its loop and protocols by name.
    'foammesh.api', 'foammesh.api.v1', 'foammesh.core.facade.desktop_host',
    'foammesh.support.local_api', 'foammesh.view.main_window.local_api_indicator',
    'fastapi', 'starlette', 'anyio', 'h11',
    'uvicorn', 'uvicorn.logging', 'uvicorn.loops', 'uvicorn.loops.auto',
    'uvicorn.loops.asyncio', 'uvicorn.protocols', 'uvicorn.protocols.http',
    'uvicorn.protocols.http.auto', 'uvicorn.protocols.http.h11_impl',
    'uvicorn.protocols.websockets', 'uvicorn.protocols.websockets.auto',
    'uvicorn.protocols.websockets.websockets_impl', 'uvicorn.lifespan',
    'uvicorn.lifespan.on', 'uvicorn.lifespan.off',
    # The signed handshake: only clients holding a trusted key drive the API.
    'foammesh.support.client_trust',
    'cryptography.hazmat.primitives.asymmetric.ed25519',
    'cryptography.hazmat.bindings._rust',
]


def crash_resilience_modules():
    """Plan 35 CR10: the modules `FoamMesh.exe --crash-helper/--worker` run.

    `main.py` reaches them only through an argv dispatch, and the runtime hook
    imports `native_capture` by name, so static analysis may not see any of
    them. They land with CR0/CR2; until then a missing one is reported here
    and skipped, so the spec still builds. A release build sets
    FOAMMESH_RELEASE_BUILD=1, and then a missing one stops the build: a 1.1.x
    installer without the crash helper would collect no evidence (§7).
    """
    wanted = {
        'foammesh.support.crash_helper': SRC / 'foammesh' / 'support' / 'crash_helper.py',
        'foammesh.support.native_capture': SRC / 'foammesh' / 'support' / 'native_capture.py',
        # DP-6654: `FoamMesh.exe --intersect-worker`, reached only by argv.
        'foammesh.core.geometry.diagnostics._intersect_worker': (
            SRC / 'foammesh' / 'core' / 'geometry' / 'diagnostics'
            / '_intersect_worker.py'),
        # DP-7065: `FoamMesh.exe --wrap-worker`, reached only by argv.
        'foammesh.core.geometry._wrap_worker': (
            SRC / 'foammesh' / 'core' / 'geometry' / '_wrap_worker.py'),
        'foammesh.core.geometry.wrap_process': (
            SRC / 'foammesh' / 'core' / 'geometry' / 'wrap_process.py'),
    }
    found = [name for name, path in wanted.items() if path.is_file()]
    missing = [name for name, path in wanted.items() if not path.is_file()]
    workers = SRC / 'foammesh' / 'workers'
    if (workers / '__init__.py').is_file():
        found.append('foammesh.workers')
        found.extend(f'foammesh.workers.{module.stem}'
                     for module in sorted(workers.glob('*.py'))
                     if module.stem != '__init__')
    else:
        missing.append('foammesh.workers')
    if missing:
        message = ('foammesh.spec: crash-resilience modules not in the tree, '
                   'so not collected: ' + ', '.join(missing))
        if os.environ.get('FOAMMESH_RELEASE_BUILD') == '1':
            raise SystemExit(message + ' (FOAMMESH_RELEASE_BUILD=1)')
        print('WARNING: ' + message, file=sys.stderr)
    return found


hiddenimports += crash_resilience_modules()


def plan48_route_modules():
    """DP-5747: every Plan 48 local-API route module.

    `core/facade/plan48` finds its `*_routes` modules at run time
    (pkgutil.iter_modules), so static analysis collects only the ones another
    module imports by name. The packaged 1.1.4 served 108 of the 208 Plan 48
    operations: no window.* control, no interface-pair check. The rule here
    is the discovery's own (name ends in _routes, no leading underscore).
    """
    folder = SRC / 'foammesh' / 'core' / 'facade' / 'plan48'
    names = sorted(module.stem for module in folder.glob('*_routes.py')
                   if not module.stem.startswith('_'))
    if not names:
        raise SystemExit(f'foammesh.spec: no route modules under {folder}')
    return ['foammesh.core.facade.plan48',
            *(f'foammesh.core.facade.plan48.{name}' for name in names)]


hiddenimports += plan48_route_modules()

# The exe's version resource is the committed template plus the PySide6 and
# VTK versions of this build (packaging/version_resource.py).
BUILD_VERSION_INFO = (version_resource.write(VERSION_INFO, Path(workpath))
                      if sys.platform == 'win32' else None)

a = Analysis(
    [str(ROOT / 'src' / 'foammesh' / 'main.py')],
    pathex=[str(ROOT / 'src'), str(ROOT / 'vendor')],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    # Runs before PyInstaller's own hooks and before main.py (Plan 35 CR10).
    runtime_hooks=[str(RUNTIME_HOOK)],
    # scipy (section planes, retained regions) names dask in its optional
    # array-API support, and dask's imports reach distributed, fsspec, panel,
    # holoviews, pandas and botocore: ~5,300 files the app never loads.
    # scipy only uses dask when it is already imported.
    excludes=['PyQt5', 'PyQt6', 'IPython', 'pytest', 'sphinx', 'torch',
              'dask', 'distributed', 'fsspec', 'panel', 'bokeh', 'holoviews',
              'hvplot', 'datashader', 'intake', 'xarray', 'pandas', 'pyarrow',
              'fastparquet', 'botocore', 'boto3', 'conda', 'seaborn',
              'statsmodels', 'plotly', 'sympy', 'numba', 'networkx', 'joblib',
              'ipykernel', 'ipywidgets', 'jupyter_client', 'jupyter_server',
              'nbclient'],
    noarchive=False,
)
# PySide6 6.11+ (PyPI) links Windows' own unversioned icuuc.dll. A conda or
# Pixi build env also has an unversioned icuuc.dll (conda-forge ICU), and
# PyInstaller collects it into _internal, where the frozen app would find it
# before System32's and Qt6Core would fail to load. conda's own libraries link
# the versioned icuuc<NN>.dll, so the unversioned copy is dropped
# (foammesh/support/win_icu.py also loads System32's before Qt).
if sys.platform == 'win32':
    a.binaries = [entry for entry in a.binaries
                  if Path(entry[0]).name.lower() != 'icuuc.dll']

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='FoamMesh',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # Plan 35 CR10 (F14): no UPX anywhere. UPX-packed Qt/VTK DLLs draw
    # antivirus interference and odd loader faults, and a packed module makes
    # a minidump harder to symbolise.
    upx=False,
    console=False,
    icon=str(ICON_ICO) if sys.platform == 'win32' else None,
    version=str(BUILD_VERSION_INFO) if sys.platform == 'win32' else None,
)
bundle = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
                 upx_exclude=[], name='FoamMesh')
if sys.platform == 'darwin':
    app = BUNDLE(
        bundle,
        name='FoamMesh.app',
        icon=str(ICON_ICNS),
        bundle_identifier='com.erevnaa.foammesh',
        info_plist={
            'CFBundleDisplayName': 'FoamMesh',
            'CFBundleName': 'FoamMesh',
            'CFBundleShortVersionString': '1.1.18',
            'CFBundleVersion': '1.1.18',
            'NSHighResolutionCapable': True,
        },
    )
