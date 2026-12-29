# SnapNote

**Screenshot, note, done.** Hold **Ctrl + Shift**, drag over any part of your screen, type what you mean and press **Enter**.
SnapNote puts the picture and your note in the chat you choose: Claude, Codex, ChatGPT, WhatsApp, Discord and more.
You check it there and press Enter to send. Want SnapNote to do that too? Turn on **Press Enter for me** in its Settings.

![SnapNote in action](docs/demo.gif)

A small Windows app in one Python file. It works with the apps you already have open, without API keys or an account of its own.

## What it does
- **Snap** any area, and draw on it: pen, highlighter, arrow, box, text, crop.
- **Put it in a chat** with your note, in the app you pick. You see only the supported apps and browsers that are on your PC.
- **Copy** it instead: Ctrl + C, then paste it in a program, a chat, or as a file in a folder.
- **More when you need it:** several screenshots in one message, a 5 second timer, short screen videos, image search, and talking
  instead of typing.
- **A short tour** the first time shows how it works.

## Install (Windows 11)
**[Download SnapNote-Setup.exe](https://github.com/Simplify-Software-Productions/SnapNote/releases/latest/download/SnapNote-Setup.exe)**,
open it and follow the steps. No Python and no administrator rights needed.

**Windows may say "Windows protected your PC".** The installer is not signed with a paid certificate yet. If you downloaded it from this
page, choose **More info > Run anyway**. A virus scanner may also ask about it, because SnapNote watches the mouse and keyboard for its
shortcut. Rather not? All the code is here to read, and you can run it from source.

SnapNote then starts with Windows; you can turn that off in its Settings. To update, run the newer installer over it. To remove it, use
Windows **Settings > Apps**. Your screenshots and settings stay in `%LOCALAPPDATA%\SnapNote`; delete that folder too if you want them gone.

<details><summary>Run it from source instead</summary>

1. **Code > Download ZIP**, and unpack it in a folder where it can stay.
2. Double-click **Install SnapNote.cmd**. If Python is missing it installs Python with winget; then run it once more.
   Or by hand: `pip install -r requirements.txt`, then `python snapnote.py --install`.
3. Start **SnapNote** from the Start menu. Your screenshots and settings are kept in the same folder.

To make the installer yourself: `packaging/build.ps1`.
</details>

It was built and used on Windows 11. Other versions are not tested.

## Privacy: what it reads and what leaves your PC
- **Stays here:** your screenshots and notes (`shots/`), what it remembers (`snapnote-state.json`) and its log, all in
  `%LOCALAPPDATA%\SnapNote` (from source: the folder it runs from). There is no
  tracking and no SnapNote server.
- **Leaves your PC when you do it:** what you send goes to the app you picked. **Image search uploads your screenshot** to the
  service you choose (Google Lens, Bing, TinEye or Yandex).
- **Reads on your PC:** it watches the mouse and keyboard for its shortcut, looks at window titles, and reads the chat lists that the
  Claude and Codex apps keep on this PC. To suggest the right chat it also reads the text of your recent Claude chats there (it only
  counts words, in memory). If you pick WhatsApp it reads the chat names WhatsApp shows, not the messages, and remembers up to 40 of
  them in `snapnote-state.json`. None of that is sent anywhere. All of it is in the [privacy policy](PRIVACY.md).
- Screenshots are kept until you delete them. Check for private details before you send one.

SnapNote is an independent project. It is not made or endorsed by the companies whose apps it works with, and an update of one of those
apps can break sending to it.

## Start / stop
- It starts with Windows by itself (turn that off in Settings). To start it by hand: **SnapNote** in the Start menu.
- The first time, text on the screen says how to take a screenshot; after your first one a short tour lights up each part.
  Again later: right-click the icon by the clock, **Show me how it works**. Nothing is sent during the tour.
- Starting it again while it is on only says so; History opens from the icon next to the clock.
- While it runs, the SnapNote icon sits next to the clock (grey = paused, orange dot = a note is waiting for you).
  Left click: your waiting note, or the menu. Right click: **History**, **Open screenshots folder**, **Settings**,
  **Pause / Resume**, **Quit SnapNote**.
- **Settings**: Start with Windows, Press Enter for me, Apps in the row, Shortcut, Microphone, Dictation language, Look.
- **History**: every screenshot + note you sent, newest first. Search, Send again, Copy text,
  Copy picture, Open picture. Use it when a send went wrong.
  If you do not see it, it may be under the **^** arrow next to the clock.
- Problems are written to `snapnote.log`. From source, `start.bat` runs it with a console window instead.
- From source and moved the folder? Run `python snapnote.py --install` again and re-pin.

## Using it
| Do this | What happens |
|---|---|
| The strip above the picture | Pen, Highlighter, Arrow, Box, Text, Crop, Eraser, Undo, Redo; the dot picks color and size. Every snap starts on the pen. |
| Ctrl + C | The picture goes to your clipboard and everything closes (with text selected in the note it copies that text instead). Paste it in a program, a chat, or as a file on the desktop or in a folder |
| Ctrl + Shift + C | Copies a link to the picture: paste it in your browser's address bar and it opens in a tab (this PC only) |
| Ctrl + Shift + drag | Picks the area; the rest of the screen dims |
| Let go | The snapped area glides to the center of the screen, with the chat bubble right above it |
| Type, Enter | Picture + note are pasted in that chat; you press Enter there to send, or turn on **Press Enter for me** (Shift+Enter = new line). Long notes grow the bubble; the group stays centered; past 6 lines use Show more |
| Click the app name | Pick where it goes: [Claude] [Codex] tabs, + New chat (give it a name), the chat on screen, or a recent chat |
| (automatic) | Claude: the chat you last sent to, unless you since opened another chat and typed there or stayed 90 s. Codex: the chat you last sent to |
| (on release + while you type) | Claude: if the snapped window's title and your note clearly point to one project, its newest chat is picked and marked "suggested". Picking a chat yourself stops this for that capture |
| Tab | Switch between the apps in the row |
| Chat apps tab (in the app list) | Discord, WhatsApp, Telegram, Signal, Slack, Teams, ...: pick the window yourself; the chat open there gets it. Add more apps in config.json under "Chat apps" |
| Browsers (in the app list) | Firefox, Chrome, Edge, Brave, Opera, Vivaldi and DuckDuckGo, if you have them. Send to a browser window, e.g. your ChatGPT chat: pick the window yourself (the tab you see in it). Never chosen automatically; the bubble shows the window's current title |
| Esc (any time, even mid-drag), or click outside the box and bubble | Cancel, and you are back where you were |
| Drag inside the bright box | Draw to circle or mark things (Ctrl+Z undoes a line) |
| Clock button | Your recent sends: pick one to load its picture + note, Enter puts it in the chat again |
| Red dot button | Record a video of the area (up to 5 min): the overlay steps aside, a red frame marks it, "REC 0:03 Stop" pill (Esc also stops). Saved as shots/<time>_recording.mp4; the bubble shows a storyboard of key moments; on send the video is attached and its path is in the note |
| Pen button (colored dot) | Pick from 8 colors and 3 thicknesses; remembered for next time |
| Ctrl + Shift + drag again (bubble open) | Adds another screenshot: it joins the thumbnails in the bubble. Click a thumbnail to show it big (and draw on it), the x removes it. Enter sends all |
| Ctrl + Shift + click (no drag) | Passed on to the app as normal |

"Which app" = the Claude or Codex window you had in front most recently (Tab switches).
"Which chat" = shown on the app button; see the (automatic) rows above, or click it to choose.

## Good to know
- Ctrl + Shift + drag is taken by SnapNote while it runs (almost no app uses it).
- Every screenshot is also saved in `shots/`, with your notes in `shots/notes.jsonl`.
- Your clipboard is borrowed for a moment and put back (text or picture).
- If the chat box in Claude/Codex was not the last thing you clicked in that app,
  the paste may miss. Click the chat box once and it remembers.

## Settings (`config.json`)
- `hold_key`: `"ctrl+shift"` (default), or `"shift"`, `"alt"`, etc.
- `press_enter_in_chat`: `false` (default) = paste only, you press Enter yourself; `true` = SnapNote sends it.
- `wait_after_image_ms`: raise it if the note arrives before the picture.
- `shots_folder`: where screenshots are kept (empty = `shots/` next to your settings).
- `new_chat_wait_ms`: raise it if a new chat opens too slowly and the paste is missed.
- `attach_video_file`: `false` = do not attach the video (its path is still in the note).
- `wait_after_video_ms`: time for the chat app to take the attached video before Enter.
- Recording needs ffmpeg (free): `winget install Gyan.FFmpeg`.

`python snapnote.py --check` shows what it can see without changing anything.

## Talking your note
- Optional, and not included here: put [whisper.cpp](https://github.com/ggml-org/whisper.cpp) for Windows in `whisper/bin/Release` and its
  `ggml-small.bin` model in `whisper/`. That `whisper` folder goes in `%LOCALAPPDATA%\SnapNote` (from source: next to `snapnote.py`). It also needs ffmpeg (see above). Without them everything else works.
- It writes the language you speak, Dutch and English included. If it picks the wrong one, choose a fixed one under
  **Settings > Dictation language**; a fixed language also translates the other one into it.
- Whisper runs on this PC; your voice does not leave it. With an NVIDIA graphics card it uses the large-v3-turbo model there (`whisper/cuda12` + `whisper/turbo`); otherwise the small model on the processor (`whisper/bin/Release` + `ggml-small.bin`).
- Names from your notes and Claude chat titles are given to Whisper as spelling hints.
- After 10 minutes without talking the model leaves memory (frees the graphics card for games).

## License
[PolyForm Shield 1.0.0](LICENSE): read it, use it (at work too), change it and share it. What you may not do is use it to make a product
that competes with SnapNote. This is a summary; the license itself counts. The first version on this page was released under MIT.
