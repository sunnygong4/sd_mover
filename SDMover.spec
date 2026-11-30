# -*- mode: python ; coding: utf-8 -*-
# Build with:  pyinstaller SDMover.spec
#   Windows -> dist/SDMover.exe
#   macOS   -> dist/SDMover.app
#   Linux   -> dist/SDMover
import re
import sys

VERSION = re.search(r'__version__ = "([^"]+)"', open('sd_mover.py', encoding='utf-8').read()).group(1)
IS_WIN = sys.platform.startswith('win')
IS_MAC = sys.platform == 'darwin'

icon = 'assets/icon.ico' if IS_WIN else ('assets/icon.icns' if IS_MAC else None)

a = Analysis(
    ['sd_mover.py'],
    pathex=[],
    binaries=[],
    datas=[('assets/icon.png', 'assets')],
    hiddenimports=['pystray._win32'] if IS_WIN else [],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'pillow_heif'] + ([] if IS_WIN else ['PIL', 'pystray']),
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

if IS_MAC:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name='SDMover',
        console=False,
        argv_emulation=False,
        icon=icon,
    )
    coll = COLLECT(exe, a.binaries, a.datas, name='SDMover')
    app = BUNDLE(
        coll,
        name='SDMover.app',
        icon=icon,
        bundle_identifier='io.github.sunnygong4.sdmover',
        info_plist={
            'CFBundleName': 'SD Mover',
            'CFBundleDisplayName': 'SD Mover',
            'CFBundleShortVersionString': VERSION,
            'CFBundleVersion': VERSION,
            'NSHighResolutionCapable': True,
            'NSRemovableVolumesUsageDescription': 'SD Mover reads photos from your memory cards.',
        },
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name='SDMover',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,  # UPX-packed exes trigger antivirus false positives
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        icon=icon,
    )
