# -*- mode: python ; coding: utf-8 -*-
# Console program on purpose: Claude Code runs it with pipes from its own
# (hidden) shell and reads stdout; a windowed build may have no stdout.
#
# One folder, not one file: Claude Code starts the helper after every
# response. A one-file build unpacks itself (~10 MB) into %TEMP% on every
# start and leaves that behind whenever Claude Code cancels a run that is
# still going. The folder build runs in place and writes nothing but the
# usage file.


a = Analysis(
    ['csb_statusline.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='csb_statusline',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='csb_statusline',
)
