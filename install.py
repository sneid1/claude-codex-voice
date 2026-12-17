"""Second half of the installer, run by install.ps1 with the program's own Python once its packages are in.

Downloads the speech models, makes settings.json and adds a Start menu shortcut. It does not touch Claude
Code's or Codex's settings: it writes HOOKS.md here, with the hook settings for this folder ready to paste.
Safe to run again.
"""
import json
import os

os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"           # Windows without Developer Mode: the copies just take a little more room
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODELS = HERE / "models"
PYTHONW = HERE / ".venv" / "Scripts" / "pythonw.exe"
KOKORO = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
SHORTCUT = Path.home() / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Claude and Codex voice.lnk"

CLAUDE_HOOKS = {                 # event: (hook.py arguments, runs in the background)
    "Stop": ("claude", True),
    "UserPromptSubmit": ("claude prompt", False),
    "MessageDisplay": ("claude display", True),
}
CODEX_HOOKS = {
    "Stop": ("codex", True),
    "UserPromptSubmit": ("codex prompt", False),
    "PreToolUse": ("codex tool", True),
}


def step(text):
    print(f"\n> {text}", flush=True)


def download(url, path):
    if path.exists():
        print(f"  {path.name} already here")
        return
    print(f"  {path.name} ...", flush=True)
    part = path.with_suffix(path.suffix + ".part")
    urllib.request.urlretrieve(url, part)
    part.replace(path)


def hook_block(hooks):
    """The "hooks" settings for one app, with this folder's paths filled in."""
    events = {}
    for event, (args, background) in hooks.items():
        hook = {"type": "command", "command": f"{PYTHONW.as_posix()} {(HERE / 'hook.py').as_posix()} {args}", "timeout": 10}
        if background:
            hook["async"] = True
        events[event] = [{"hooks": [hook]}]
    return json.dumps({"hooks": events}, indent=2)


def write_hooks_guide():
    claude, codex = Path.home() / ".claude" / "settings.json", Path.home() / ".codex" / "hooks.json"
    guide = HERE / "HOOKS.md"
    guide.write_text(f"""# Connecting Claude Code and Codex

Voice hears replies and marks spoken messages through hooks. Add these yourself; the installer doesn't edit
either app's settings. If a file already has a `"hooks"` section, add each event's entry to its list.

## Claude Code: `{claude}`

```json
{hook_block(CLAUDE_HOOKS)}
```

Open chats pick up hooks when they start, so reopen any chat you want to use with voice.

## Codex: `{codex}`

```json
{hook_block(CODEX_HOOKS)}
```

Then trust the new hooks once in Codex: Settings > Hooks.
""", encoding="utf-8")
    return guide


def main():
    if " " in str(HERE):
        # the apps run hook commands through different shells, and an unquoted path is the form they all read
        raise SystemExit(f"Put this folder somewhere without spaces in its path (it is in {HERE}).")
    step("Downloading the voice (Kokoro, about 340 MB)")
    MODELS.mkdir(exist_ok=True)
    download(KOKORO + "kokoro-v1.0.onnx", MODELS / "kokoro-v1.0.onnx")
    download(KOKORO + "voices-v1.0.bin", MODELS / "voices-v1.0.bin")

    import onnxruntime
    if "CUDAExecutionProvider" in onnxruntime.get_available_providers():
        step("Downloading speech recognition (Whisper large-v3-turbo, about 1.6 GB)")
        from faster_whisper import download_model
        download_model("large-v3-turbo", cache_dir=str(MODELS))
    else:
        step("Downloading speech recognition (Whisper large-v3-turbo for DirectML, about 1.9 GB)")
        import whisper_dml
        whisper_dml.download(str(MODELS))

    step("Settings")
    settings = HERE / "settings.json"
    if settings.exists():
        print("  keeping your settings.json")
    else:
        settings.write_text((HERE / "settings.example.json").read_text(encoding="utf-8"), encoding="utf-8")
        print("  made settings.json")

    step("Hook settings for Claude Code and Codex")
    print(f"  written to {write_hooks_guide()}")

    step("Start menu shortcut")
    SHORTCUT.parent.mkdir(parents=True, exist_ok=True)
    ps = (f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{SHORTCUT}'); "
          f"$s.TargetPath = '{PYTHONW}'; $s.Arguments = '\"{HERE / 'voice.py'}\"'; "
          f"$s.WorkingDirectory = '{HERE}'; $s.IconLocation = '{HERE / 'voice.ico'},0'; $s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
    print(f"  {SHORTCUT.stem}")

    print("\nInstalled. One step left: add the hooks described in HOOKS.md (this folder) to Claude Code and Codex.")
    print("Then open \"Claude and Codex voice\" from the Start menu and click Voice on a chat.")
    subprocess.Popen(["notepad", str(HERE / "HOOKS.md")])


if __name__ == "__main__":
    sys.exit(main())
