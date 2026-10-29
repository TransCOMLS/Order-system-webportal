# PyInstaller spec for CALMS.
#
# The application is one Python file with every page, stylesheet and script
# inlined as a string, so there is nothing here to collect but the interpreter
# and two libraries: no templates folder, no static tree, no data files. That
# is the whole reason this spec is four lines of substance.
#
#   pyinstaller --clean --noconfirm packaging/calms.spec   ->  dist/calms.exe

import os

source = os.path.join(SPECPATH, os.pardir, "order_portal.py")

a = Analysis(
    [source],
    pathex=[os.path.join(SPECPATH, os.pardir)],
    binaries=[],
    datas=[],
    # waitress is reached through a function-level import, which static
    # analysis does not follow, so it has to be named.
    hiddenimports=["waitress", "waitress.server", "waitress.task", "waitress.channel"],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="calms",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # Compressed executables are the single thing antivirus engines flag most
    # often, and this one is already unsigned. Leave it uncompressed.
    upx=False,
    console=True,
    # Whatever people double-click every day should not be a blank page.
    # packaging/make_icon.py draws it; it is committed so a build needs no
    # image tooling.
    icon=os.path.join(SPECPATH, "calms.ico"),
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
