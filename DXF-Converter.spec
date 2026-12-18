# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from importlib.metadata import distribution
import sys
from PIL import Image, ImageDraw
from PyInstaller.utils.win32 import versioninfo as vi

root = Path(SPECPATH)
build_dir = root / "build"
build_dir.mkdir(exist_ok=True)

# A path with square nodes over an indigo tile. Render at all Windows icon sizes.
icon = build_dir / "path.ico"
tile = Image.new("RGBA", (256, 256))
pen = ImageDraw.Draw(tile)
pen.rounded_rectangle((1, 1, 254, 254), 55, "#4956e6")
pen.arc((46, 46, 350, 350), 180, 270, "white", 21)
for x, y in ((57, 193), (194, 57)):
    pen.rounded_rectangle((x-25, y-25, x+25, y+25), 7, "#4956e6", "white", 12)
pen.polygon([(169,118),(184,154),(220,169),(184,184),(169,220),(154,184),
             (118,169),(154,154)], "#98f3e2")
tile.save(icon, sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])

version = vi.VSVersionInfo(
    ffi=vi.FixedFileInfo(filevers=(1,0,0,0), prodvers=(1,0,0,0), flags=0, fileType=1),
    kids=[vi.StringFileInfo([vi.StringTable("080404B0", [
        vi.StringStruct("FileDescription", "切图工坊 · 位图转 DXF"),
        vi.StringStruct("FileVersion", "1.0.0"),
        vi.StringStruct("ProductName", "DXF Converter"),
        vi.StringStruct("ProductVersion", "1.0.0"),
        vi.StringStruct("OriginalFilename", "DXF-Converter.exe"),
    ])]), vi.VarFileInfo([vi.VarStruct("Translation", [2052, 1200])])]
)
data = [(str(root / "web"), "web"), (str(Path(sys.base_prefix) / "LICENSE.txt"), "licenses/python")]
for name in ("numpy", "opencv-contrib-python-headless", "Pillow"):
    pkg = distribution(name)
    for file in pkg.files or ():
        if ".dist-info" in str(file) and file.name.lower().startswith("license"):
            data.append((str(pkg.locate_file(file)), "licenses/" + name))

a = Analysis([str(root / "app.py")], datas=data,
             excludes=["pytest", "ezdxf", "tkinter", "matplotlib", "IPython"])
# Image decoding is done by Pillow. OpenCV's optional video backend isn't used.
binaries = [entry for entry in a.binaries if "opencv_videoio_ffmpeg" not in entry[0].lower()]
exe = EXE(PYZ(a.pure), a.scripts, binaries, a.datas, [],
          name="DXF-Converter", console=False, upx=False,
          icon=str(icon), version=version)
