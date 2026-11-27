# Solo Lobby

A small, dark, Red-Dead-styled Windows app for a quiet **public** session in Red
Dead Online.

It acts only on **your own** game, on **your own** PC. It does not touch any
other player, device, or connection.

---

## ⚠ Read this first

**This can get you banned.** Putting yourself in a solo public session is against
Rockstar's Terms of Service. Your account may be suspended or banned. You are
choosing to take that risk. The app does nothing until you press a button.

---

## How it works

Both methods drop the peer-to-peer links to the other players while keeping your
slot on Rockstar's servers, so they fall out and you are left alone, still
online.

| Method | What it does | Notes |
|--------|--------------|-------|
| **Network block** (default) | Firewall-blocks the game's **UDP only** for a few seconds | Recommended — the peers are UDP, so they drop while the Rockstar server link (not UDP) survives. Needs admin. |
| **Freeze** | Suspends `RDR2.exe` for a few seconds, then resumes it | No admin needed, but can occasionally crash RDR2. Hides the "(Not Responding)" ghost window while it runs. |

> **Why network block, not a full block?** Blocking *all* of RDR2's traffic cuts
> the keep-alive to Rockstar too, which disconnects **you** from the server.
> Blocking only **UDP** drops the other players while you stay in the session.
> That is the fix at the heart of this build.

### Cut length — 12 s is recommended

**12 seconds is the default and the recommended setting — it is the most stable
cut.** It is long enough for the other players to time out and drop, and short
enough that your own Rockstar session survives. The slider goes from 6 to 40 s
for testing, but changing it is rarely worth it: shorter cuts may not drop
everyone, and longer ones risk your own session timing out too. If you move it,
the app shows a **Use 12s** link to put it back.

Matchmaking slowly refills the lobby after any cut. That is what **Keep me solo**
is for.

The app always un-blocks / un-freezes at the end — and again if you close it
mid-cycle — so the game is never left stuck or cut off.

### Keep me solo

Players drift back a few minutes after a cut. Tick **Keep me solo** and it
re-cuts on a timer (every 1–10 min) to hold the lobby empty, hands off. Your
hotkey still works while it runs.

### Tray

Minimize and Solo Lobby tucks into the system tray (right-click it for **Show**,
**Solo Now**, **Keep me solo**, **Quit**). The global hotkey keeps working while
it sits there, so you can leave it in the tray and trigger it from inside the game.

## Using it

1. Start **RDR2** and load into **Online** (a public session).
2. Run **Solo Lobby as administrator** — the network-block method needs it, and
   the build below asks for it automatically.
3. Leave the cut length at **12 s** (the recommended default).
4. Once you are in the public session, press **SOLO NOW** (or your hotkey).

### Detecting the game

It finds **RDR2.exe** automatically (that is both RDR2 and RDO). If your install
is unusual and it shows "RDR2 not detected", click **Select RDR2.exe…** and point
it at the file once — it remembers.

### Hotkey

Pick a key (F1–F12, Insert, Home, End, Page Up/Down) and optionally Ctrl / Alt /
Shift. It works even while RDR2 has focus, so you never have to alt-tab. Default
is **F6**.

The app is **English only**. Settings live in `%APPDATA%\SoloLobby\settings.json`.

---

## Building the .exe to hand out

Needs Python 3.12 and PySide6 (`pip install PySide6 pyinstaller`).

```
py build.py
```

`py build.py` first regenerates the icons from `assets/appicon.png`
(`make_icon.py` → `assets/icon.ico` for the .exe, `assets/icon.png` for the
window and tray), then runs PyInstaller with the right flags. `--uac-admin` bakes in the "run as administrator"
request, so users just click **Yes** on the UAC prompt — no right-click needed.
The result is one file, `dist\SoloLobby.exe`, which is all you give out.

## Updates

This is already wired to the GitHub repo
**[iMansoor/solo-lobby](https://github.com/iMansoor/solo-lobby)**:

- `UPDATE_MANIFEST_URL` in `solo_lobby.py` points at
  `https://raw.githubusercontent.com/iMansoor/solo-lobby/main/version.json`.
- The current build (`v1.0.0`) is a release asset; **Check for updates**
  compares `version.json`'s version with the app's and, when it is higher, turns
  the button into **Download** and opens the release page.

**To ship an update:**

1. Bump `APP_VERSION` in `solo_lobby.py` (e.g. `"1.1.0"`).
2. `py build.py` → new `dist\SoloLobby.exe`.
3. Upload it as a new release and bump `version.json`:
   ```
   gh release create v1.1.0 dist/SoloLobby.exe --title "Solo Lobby 1.1.0" --notes "..."
   # edit version.json → "version": "1.1.0", commit, push
   ```

Everyone on an older build then sees **Update available** and a **Download**
button.

## Report a problem

**Report a problem** (footer) opens a small dialog inside the app. The user types
what went wrong, optionally adds **up to 3 screenshots** (**+ Attach image…**, or
take one with Win+Shift+S and press **Paste screenshot**), and presses **SEND**.
No browser opens and no account is needed.

The report arrives as a message in the developer's Discord channel, tagged with the
app version, Windows version, method, admin state, and whether RDR2 was detected.
Images are re-saved before sending (large ones are scaled down, hidden metadata is
removed) and renamed `image-1.png` etc. Names, file paths, and other personal info
are not included.

How it travels:

```
app  →  Cloudflare relay (relay/worker.js)  →  Discord webhook
```

The Discord webhook is a **secret stored only on Cloudflare** (`DISCORD_WEBHOOK`).
The app ships only the relay's public URL, so the webhook can't be extracted from a
download. The relay accepts only POSTs carrying the app's header, caps message
and image size, accepts only PNG/JPEG images (3 max), allows 5 reports per IP per
hour, and blocks @mentions, so it can't be used to spam pings.

To change the webhook: Cloudflare dashboard → Workers & Pages →
`solo-lobby-report` → Settings → Variables and Secrets → `DISCORD_WEBHOOK`.
To redeploy the relay after editing it: `cd relay && npx wrangler deploy`.

## Testing

```
py selftest.py
```

Covers the pure logic with no Qt and no Windows calls: version compare, the
UDP-only firewall arguments, the 12 s recommended cut, the problem-report text and
image upload, and the hotkey math. 44 checks.

## What it will not do

It only ever suspends or firewalls **your own** `RDR2.exe`. There is no code here
that reaches another player, another machine, or the network past your own PC,
and there will not be — that is a different thing from a solo lobby, and not one
this tool is for.
