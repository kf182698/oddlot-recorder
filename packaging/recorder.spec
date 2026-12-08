# PyInstaller spec：實單紀錄器（只看不下單）（資料夾版，免安裝）
from PyInstaller.utils.hooks import collect_all, collect_data_files

datas, binaries, hiddenimports = collect_all("shioaji")
datas += collect_data_files("tzdata")
hiddenimports += ["tzdata"]

a = Analysis(
    ["entry_recorder.py"],
    pathex=["../src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib", "numpy", "pandas"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="OddlotRecorder", console=True, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="OddlotRecorder", upx=False)
