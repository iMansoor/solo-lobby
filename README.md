# Solo Lobby

**Get a public lobby in Red Dead Online all to yourself.** Do your trader runs,
collecting and missions in a public session without other players around.

Solo Lobby is a small Windows app. It only acts on your own game, on your own PC.

> ⚠️ **Please read first:** putting yourself in a solo public session goes
> against Rockstar's Terms of Service and could get your account suspended or
> banned. Use it at your own risk. The app never does anything until you press a
> button or your hotkey.

---

## Download

1. Go to the **[latest release](https://github.com/iMansoor/solo-lobby/releases/latest)**.
2. Under **Assets**, click **SoloLobby.exe** to download it.
3. That's it. There's nothing to install; the app is that one file.

### The first time you open it

- **"Windows protected your PC"**: Windows shows this for new apps it doesn't
  know yet. Click **More info**, then **Run anyway**.
- **"Do you want to allow this app to make changes?"**: click **Yes**. Solo
  Lobby needs administrator rights to briefly block the game's connection to
  other players.

---

## Quick start

1. **Start Red Dead Online** and join a public session (Free Roam).
2. **Open Solo Lobby.** Under **STATUS** it should say **RDR2 is running**.
3. **Press SOLO NOW** (or **F6** while you're in the game).
4. Wait 12 seconds. When you see
   **✓ You should be in a solo lobby now.**, the other players should be gone.

That's all you need. The sections below explain the rest of the app.

---

## The app, step by step

### STATUS

Shows whether the game is running and where it's installed.

- **RDR2 is running**: you're ready.
- **RDR2 not detected**: start the game first. If the game is open and it
  still says this, click **BROWSE** and pick your `RDR2.exe` once. The app
  remembers it.

### METHOD

How the other players are removed. You can switch at any time.

- **NETWORK BLOCK** (recommended): blocks the game's connection to other
  players for 12 seconds. They drop out, while you stay connected to
  Rockstar. Your game keeps running normally.
- **FREEZE**: pauses the game for 12 seconds instead. Only use it if Network
  block doesn't work for you. **Don't touch the game while it's paused**: no
  clicking, no keys. Pressing things during the pause is what usually makes the
  game crash. The app reminds you during the countdown.

### SETTINGS

- **KEEP ME SOLO**: other players slowly join back over time. Pick
  **Every 2 min** (or another interval) and the app repeats the cut
  automatically to keep the lobby empty. Pick **Off** to stop.
- **SOLO NOW HOTKEY**: a key that does the same as the SOLO NOW button, and it
  works while you're in the game, so you don't need to switch windows. The
  default is **F6**. To change it:
  1. Click the hotkey box.
  2. Press the keys you want, for example **Ctrl+Shift+S**.
  3. Done. Press **Esc** to cancel, or **Backspace** to remove the hotkey.

  F-keys and keys like Insert or Home can be used on their own. Any other key
  needs Ctrl, Alt or Shift with it, so it doesn't stop that key working in the
  game. If another app already uses the keys you pick, Solo Lobby tells you and
  keeps your old hotkey.

### Running in the background

- Closing the window with **X** doesn't quit the app. It keeps running in the
  **system tray** (the small icons next to the clock), so your hotkey and Keep
  me solo keep working while you play.
- To bring the window back, click the tray icon or just open Solo Lobby again.
- To quit completely, **right-click the tray icon** and choose **Quit**.
- Minimizing keeps the window on the taskbar as usual.

### Updates

The app checks for updates on its own. When there's a new version:

- A **red dot** appears next to the **UPDATE AVAILABLE** button, and Windows
  shows a notification once.
- Click it to see **What's new**, then press **UPDATE NOW**.
- The app downloads the new version, replaces the old one in the same place,
  removes any old copies of Solo Lobby from that folder, and restarts. Your
  settings, taskbar pins and shortcuts keep working.

*Coming from version 1.0.0 or 1.1.0? Download the latest version once from the
release page. Every update after that installs from inside the app.*

### Report or suggest

Found a problem, or have an idea? Click **REPORT OR SUGGEST** at the bottom of
the app.

- Choose **PROBLEM** or **SUGGESTION** at the top. Each one keeps its own text.
- Write what happened or what you'd like.
- You can add up to 3 screenshots: take one with **Win+Shift+S**, then press
  **Paste screenshot**, or use **+ Attach image**.
- Press **SEND**. It goes straight to the developer; no account needed.

Problem reports automatically include the app's log, the app version and the
Windows version, which helps find the cause. Your name, user folder and PC name
are removed first. Suggestions only include the app version.

---

## Troubleshooting

**It says "RDR2 not detected" but the game is open.**
Click **BROWSE** and pick `RDR2.exe` from your game folder (for example
`...\Red Dead Redemption 2\RDR2.exe`).

**Other players are still there after a cut.**
Some players reconnect quickly. Press SOLO NOW again, or turn on
**Keep me solo**.

**The game crashed when I used Freeze.**
Use **Network block** instead. If you do use Freeze, don't click or press
anything in the game during the 12 seconds.

**My hotkey doesn't work.**
Another app may be using it. Click the hotkey box and pick a different
combination. Solo Lobby tells you if the keys are taken.

**Online won't connect after the app was force-closed or my PC crashed.**
Open Solo Lobby once. It automatically removes anything left over from an
interrupted cut and restores your connection.

**Something else is wrong.**
Use **REPORT OR SUGGEST** in the app, or
[open an issue](https://github.com/iMansoor/solo-lobby/issues) here on GitHub.

---

## Privacy

- Solo Lobby only affects your own game on your own PC.
- It keeps a small log at `%APPDATA%\SoloLobby\solo_lobby.log` to help with
  problem reports. Your name, user folder and PC name are removed from it.
- Nothing is sent anywhere unless you press SEND in Report or suggest. The
  update check only reads the latest version number from this page.

---

## For developers

Requires Windows, Python 3.12, PySide6 and PyInstaller.

```
pip install PySide6 pyinstaller
py build.py        # builds dist/SoloLobby.exe
py selftest.py     # runs the offline tests
```

The `relay/` folder holds the small Cloudflare worker that forwards reports and
suggestions to Discord. It runs separately and isn't part of the app.

## Credits

Display font: [Bebas Neue](https://github.com/dharmatype/Bebas-Neue) by Dharma
Type, used under the SIL Open Font License (`assets/fonts/BebasNeue-OFL.txt`).
