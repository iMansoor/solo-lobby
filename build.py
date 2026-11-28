"""Build SoloLobby.exe - one file, windowed, asks for administrator.

    py build.py

Needs: pip install PySide6 pyinstaller
Output: dist/SoloLobby.exe  (this is the only file you hand out)

Regenerates the logo first, so the .exe icon always matches the in-app one.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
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
    "--clean",
    "--noconfirm",
    "solo_lobby.py",
]

if __name__ == "__main__":
    # make/refresh the icon, then build
    subprocess.call([sys.executable, os.path.join(HERE, "make_icon.py")])
    print(" ".join(CMD))
    raise SystemExit(subprocess.call(CMD))
