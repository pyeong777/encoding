from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH)
data = collect_data_files("pdfminer", includes=["cmap/*"])
data.append((str(root / "windows_ocr.ps1"), "."))
a = Analysis([str(root / "app.py")], pathex=[str(root)], datas=data,
             hiddenimports=collect_submodules("fontTools.ttLib.tables"),
             excludes=["numpy","matplotlib","scipy","IPython"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [],
          name="PDF-Text-Repair", console=False, strip=False, upx=False)
