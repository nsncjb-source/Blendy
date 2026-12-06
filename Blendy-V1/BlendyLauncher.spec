# -*- mode: python ; coding: utf-8 -*-
import importlib.util
from PyInstaller.utils.hooks import collect_all

if importlib.util.find_spec('PySide6') is None:
    raise RuntimeError('PySide6 is missing. Install the project requirements before building BlendyLauncher.')

datas = [('BlendyLauncher.ico', '.'), ('blendy_badge_verified.png', '.'), ('blendy_badge_admin.png', '.'), ('blendy_blender_bridge.py', '.'), ('blendy_ai.py', '.'), ('blendy_mocap.py', '.'), ('blendy_community.py', '.'), ('supabase_community_setup.sql', '.'), ('supabase_blendy_marketplace_economy.sql', '.'), ('supabase_blendy_marketplace_tokens.sql', '.')]
binaries = []
hiddenimports = []
tmp_ret = collect_all('mediapipe')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('cv2')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('zstandard')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['blendy.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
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
    a.binaries,
    a.datas,
    [],
    name='BlendyLauncher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['BlendyLauncher.ico'],
)
