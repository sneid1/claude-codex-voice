# Claude and Codex voice

Hands-free voice for the Claude and Codex desktop apps on Windows. You talk, it types what you said into your chat and sends it, and it reads the replies out loud.

Click the Voice button on a chat to pick it. When you've stopped talking for a couple of seconds, your words go into that chat. Replies are spoken, with captions in a small bar above the message box. To move to another chat, say "switch to" and part of its name. In Claude you can also ask for a new session to open beside the current one, then switch to it the same way. You can use it from your phone too (see below).

Speech recognition and the voice run on your PC. The Voice buttons and the caption bar are separate windows drawn on top of the apps; the apps themselves aren't modified.

<p><img src="docs/voice-button.png" alt="The Voice button beside a chat's model picker" height="34"></p>

<p><img src="docs/pill-reading.png" alt="The caption bar above the message box while a reply is read" width="560"></p>

**Compared with the apps' built-in voice features:** both apps have dictation, but you have to start and stop it yourself for every message. Claude's voice mode is a separate conversation, so it can't see or work in the Claude Code session you're in. This program keeps listening between messages and types into the session itself.

## What you need

- Windows 10 or 11 and a graphics card: NVIDIA runs everything on the card; AMD and Intel cards run speech recognition through DirectML and the voice on the processor
- The Claude desktop app (Claude Code sessions), the Codex desktop app, or both
- About 6 GB of disk space

English only. In **Settings > Privacy & security > Microphone**, desktop apps need microphone access; voice tells you at start if it's off.

## Install

In PowerShell:

```powershell
irm https://raw.githubusercontent.com/sneid1/claude-codex-voice/main/install.ps1 | iex
```

This installs to `claude-codex-voice` in your user folder (getting Python 3.12 if needed) and adds **Claude and Codex voice** to the Start menu. The folder path can't contain a space; if your user name has one, clone the repository to something like `C:\claude-codex-voice` and run `powershell -ExecutionPolicy Bypass -File install.ps1` there. Run the install again to update.

Then add the hooks, which let voice hear replies. The installer opens `HOOKS.md` with the settings filled in for your folder. Add them to `%USERPROFILE%\.claude\settings.json` and `%USERPROFILE%\.codex\hooks.json` (merging into any existing `"hooks"` section), trust them in Codex under Settings > Hooks, and reopen any chats that were already open.

## Using it

Open **Claude and Codex voice** and click the **Voice** button next to a chat's model picker. Click it again to stop. A pause of two seconds sends what you said. Sending a new message stops the current reply, and the right arrow key skips it.

Voice only types into the chat you picked, bringing its window forward for a moment. If you work full screen elsewhere, keep the chats on a second screen.

Say these on their own:

| Say | What happens |
| --- | --- |
| switch to *chat name* | Moves to another open chat. Part of the name is enough |
| end voice / start voice | Turns voice off for the chat, or back on for the last one |
| stop talking | Stops reading and drops anything waiting |
| read the rest | Reads more of a long reply |
| stop listening / start listening | Pauses and resumes the microphone |
| close voice | Closes the program |

Spoken messages get short spoken replies; typed messages get the usual full ones. If you cut replies off, the assistant is told what you missed.

## From your phone

You can also talk and listen from an iPhone or Android phone while everything still runs on the PC. A page in the phone's browser shows the chat, with its pictures, and has a box for typing. The paperclip sends photos and files; they arrive in the chat as attachments. While it's open, the phone's microphone and speaker take over from the PC's.

The phone reaches the PC through [Tailscale](https://tailscale.com), which is free for personal use:

1. Install Tailscale on the PC and on the phone, and sign in to the same account on both.
2. On the PC, run `tailscale serve --bg 47822` once. This gives the PC a private HTTPS address that only your devices can reach.
3. Right-click voice's tray icon and choose **Phone address**, then scan the QR code with the phone.
4. Tap **Start voice** on the page and allow the microphone. On iPhone, Share > Add to Home Screen keeps it one tap away.

The address carries a secret key made on your PC, so the page only works for you. Phone browsers stop the microphone when the page isn't on screen, so keep it open while you talk.

## Settings

Click the caption bar to change the voice, speed, the pause before sending, and how long spoken replies are. There are 28 English voices. Three of them:

Heart (US)

https://github.com/user-attachments/assets/adfcb3ea-45c1-4020-a58e-4bb80521102f

Emma (UK)

https://github.com/user-attachments/assets/51c110b6-cb3d-4a2f-9cfd-c0ce846d73e3

Michael (US)

https://github.com/user-attachments/assets/c984b36f-5abc-40d9-b3df-7ad0e95a2b21

<p><img src="docs/settings.png" alt="The settings card: voice, speed, send after, reply length and a sample button" width="320"></p>

`settings.json` also has `words`, names speech recognition should expect. Close voice before editing it.

If something goes wrong, `voice.log` in the program folder says what happened.

## Credits and license

Speech recognition is OpenAI's Whisper through [faster-whisper](https://github.com/SYSTRAN/faster-whisper), the voice is [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) through [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx), and [Silero VAD](https://github.com/snakers4/silero-vad) detects speech. [THIRD_PARTY.md](THIRD_PARTY.md) lists every model and library with its license.

This program's own code is MIT licensed. The installer downloads the models and libraries from their publishers, under their own licenses.
