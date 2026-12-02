"""Build SoloLobby.exe - one file, windowed, asks for administrator.

    py build.py

Needs: pip install PySide6 pyinstaller
Output: dist/SoloLobby.exe  (this is the only file you hand out)

Regenerates the logo first, so the .exe icon always matches the in-app one.
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def app_version() -> str:
    src = open(os.path.join(HERE, "solo_lobby.py"), encoding="utf-8").read()
    return re.search(r'^APP_VERSION = "([^"]+)"', src, re.M).group(1)


def write_version_file() -> str:
    """Windows file details (name + version) so the taskbar menu and file
    properties say "Solo Lobby" instead of the bare file name."""
    v = app_version()
    nums = tuple(int(n) for n in (re.findall(r"\d+", v) + ["0"] * 4)[:4])
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('FileDescription', 'Solo Lobby'),
      StringStruct('ProductName', 'Solo Lobby'),
      StringStruct('FileVersion', '{v}'),
      StringStruct('ProductVersion', '{v}'),
      StringStruct('InternalName', 'SoloLobby'),
      StringStruct('OriginalFilename', 'SoloLobby.exe')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    path = os.path.join(HERE, "version_info.txt")   # generated, git-ignored
    open(path, "w", encoding="utf-8").write(text)
    return path
ICON = os.path.join(HERE, "assets", "icon.ico")

ICON_PNG = os.path.join(HERE, "assets", "icon.png")

CMD = [
    sys.executable, "-m", "PyInstaller",
    "--onefile",
    "--windowed",
    "--uac-admin",            # bake in the "run as administrator" request
    "--name", "SoloLobby",
    "--icon", ICON,
    "--add-data", f"{ICON_PNG};assets",   # runtime window/tray icon
    # display font (SIL OFL: its license text must ship alongside it)
    "--add-data", f"{os.path.join(HERE, 'assets', 'fonts', 'BebasNeue-Regular.ttf')};assets/fonts",
    "--add-data", f"{os.path.join(HERE, 'assets', 'fonts', 'BebasNeue-OFL.txt')};assets/fonts",
    # all other fonts (Inter, Cairo: SIL OFL, licences included),
    # the stylesheet and the English/Arabic text
    *[x for f in ("Inter-Regular.ttf", "Inter-SemiBold.ttf", "Inter-Bold.ttf", "Inter-OFL.txt",
                  "Cairo-Regular.ttf", "Cairo-Bold.ttf", "Cairo-OFL.txt")
      for x in ("--add-data", f"{os.path.join(HERE, 'assets', 'fonts', f)};assets/fonts")],
    "--add-data", f"{os.path.join(HERE, 'assets', 'ui.qss')};assets",
    "--add-data", f"{os.path.join(HERE, 'assets', 'i18n')};assets/i18n",
    "--clean",
    "--noconfirm",
    "solo_lobby.py",
]

if __name__ == "__main__":
    # make/refresh the icon, then build
    subprocess.call([sys.executable, os.path.join(HERE, "make_icon.py")])
    CMD[-1:-1] = ["--version-file", write_version_file()]
    print(" ".join(CMD))
    raise SystemExit(subprocess.call(CMD))
