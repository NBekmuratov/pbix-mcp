# PyInstaller spec for the PBIX Studio desktop app.
#
#   pip install -e ".[desktop]" pyinstaller
#   pyinstaller packaging/pbix-studio.spec --noconfirm
#
# Produces dist/PBIX Studio/ (one folder: starts faster than one-file and
# antivirus scanners are calmer about it). Check it with:
#   "dist/PBIX Studio/PBIX Studio.exe" --selftest
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

hidden = (
    collect_submodules("pbix_mcp")  # tools are imported lazily by name
    + collect_submodules("uvicorn")
    + collect_submodules("keyring.backends")
    + ["apsw", "xpress9", "xmhuffman", "openpyxl", "psycopg", "httpx"]
)
datas = collect_data_files("pbix_mcp", includes=["studio_static/*", "assets/**/*"])
for dist in ("keyring", "mcp", "pywebview"):
    try:
        datas += copy_metadata(dist)
    except Exception:  # not installed in this build
        pass

a = Analysis(
    ["pbix_studio_app.py"],
    pathex=[],
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "matplotlib", "IPython", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PBIX Studio",
    console=False,  # a windowed app; --selftest reports through its exit code and the log file
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="PBIX Studio", upx=False)
