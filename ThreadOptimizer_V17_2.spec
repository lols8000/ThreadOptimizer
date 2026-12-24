# -*- mode: python ; coding: utf-8 -*-
a = Analysis(
    ['main.py'], pathex=[], binaries=[], datas=[], hiddenimports=[],
    hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=[],
    noarchive=False, optimize=1,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name='ThreadOptimizer_V17_2', debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, upx_exclude=[], runtime_tmpdir=None,
    console=False, disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
# No temporary unpacking and no onefile parent process during logoff.
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='ThreadOptimizer_V17_2')
