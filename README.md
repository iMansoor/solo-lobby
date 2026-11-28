# Solo Lobby

A small Windows app that gives you a quiet public session in Red Dead Online.
It only acts on your own game, on your own PC.

> **Warning:** putting yourself in a solo public session goes against Rockstar's
> Terms of Service and could get your account suspended or banned. Use it at your
> own risk. The app does nothing until you press a button.

## How it works

The app briefly cuts your game off from the other players in your session. They
time out and drop, while your connection to Rockstar stays up, so you end up
alone in a public lobby.

There are two methods:

- **Network block** (default, recommended): blocks the game's player-to-player
  traffic for a moment. Needs administrator rights, which the app asks for.
- **Freeze**: pauses the game for a moment instead. Use it only if network block
  doesn't work for you; it can occasionally crash the game.

Each cut lasts 12 seconds. That's the most stable length, so it isn't adjustable.

Players slowly join back over time. Turn on **Keep me solo** to repeat the cut
every few minutes automatically.

## Using it

1. Download `SoloLobby.exe` from the
   [latest release](https://github.com/iMansoor/solo-lobby/releases/latest).
2. Start Red Dead Online and join a public session.
3. Run Solo Lobby and allow it to run as administrator.
4. Press **SOLO NOW**, or your hotkey (F6 by default).

The app finds the game on its own. If it says the game isn't detected, use
**Select RDR2.exe** to point it at the game once.

Minimizing the app sends it to the system tray, and the hotkey keeps working from
there.

If the app is force-closed or your PC crashes in the middle of a cut, Red Dead
Online may not connect properly afterwards. Open Solo Lobby once and it restores
your connection automatically.

## Updates and problem reports

- **Check for updates** tells you when a new version is available.
- **Report a problem** sends a short report from inside the app, with optional
  screenshots. It includes the app and Windows version, but no personal details.

## Building from source

Requires Windows, Python 3.12, PySide6 and PyInstaller.

```
pip install PySide6 pyinstaller
py build.py        # builds dist/SoloLobby.exe
py selftest.py     # runs the offline tests
```

The `relay/` folder holds the small server that forwards problem reports. It runs
separately on Cloudflare and isn't part of the app.

## Credits

Display font: [Bebas Neue](https://github.com/dharmatype/Bebas-Neue) by Dharma
Type, used under the SIL Open Font License (`assets/fonts/BebasNeue-OFL.txt`).
