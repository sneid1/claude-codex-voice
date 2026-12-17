"""Hooks for Claude Code and Codex that connect them to voice.py.

  pythonw.exe hook.py claude|codex          Stop: hands a finished reply to voice.py to be read aloud.
  pythonw.exe hook.py claude|codex prompt   UserPromptSubmit: when the message was one voice.py just sent
                                            (it keeps a list in sent.json), adds a note saying it was spoken.
  pythonw.exe hook.py claude display        MessageDisplay: hands each piece of a message being shown to
                                            voice.py, so updates during a turn are read out too.
  pythonw.exe hook.py codex tool            PreToolUse: Codex has no hook for messages during a turn, so before
                                            each command this hands its latest update ("commentary") to voice.py.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PORT = 47821
SENT = Path(__file__).resolve().parent / "sent.json"         # written by voice.py each time it sends a message
UNHEARD = Path(__file__).resolve().parent / "unheard.json"   # replies voice.py dropped because a new message came
# Added to a message that was spoken, so the reply is short enough to listen to. Typed messages get nothing.
# Sizes of reply for the "Replies" choice on voice's settings card: (updates while working, the end, answers).
LENGTHS = {
    "short": ("none unless something goes wrong",
              "one short sentence on what changed or what the user has to do",
              "just the answer, in a sentence"),
    "normal": ("one short sentence, about a dozen words, only when something worth knowing turns up (a finding, "
               "a change made, a problem)",
               "one or two short sentences on what changed and anything the user has to do",
               "just the answer, and your recommendation if it matters"),
    "detailed": ("a sentence or two when something worth knowing turns up (a finding, a change made, a problem)",
                 "a short spoken summary of a few sentences: what changed, what it showed, what's left and "
                 "anything the user has to do",
                 "the answer with the main reason behind it, and your recommendation if it matters"),
}


def spoken_note():
    """The note added to a spoken message, sized by the reply length set on voice's settings card."""
    length = json.loads((Path(__file__).resolve().parent / "settings.json").read_text(encoding="utf-8"))["reply_length"]
    updates, end, answer = LENGTHS[length]
    return (
        "This message was spoken through the voice tool, and your messages in this chat are read aloud to the "
        "user: voice mode is on for this message. Talk it through like a conversation, the way you'd say it out "
        "loud to someone you're working with. Before any tool work: one sentence on what you're about to do. "
        f"While working: {updates}; no step-by-step commentary, and no file names, commands or numbers that "
        f"don't matter to the user. At the end: {end}, with no headings, lists or code. An answer to a question: "
        f"{answer}. Code blocks, tables and links are not read out, so keep paths and symbols out of sentences; "
        "sources a tool requires go last under \"Sources:\", which is skipped. Words may be misheard: read them "
        "by sound. A message that stops mid-thought was cut off by a pause: reply with just \"…\" and wait for "
        "the rest. When the user asks for more detail or why, give it in full."
    )


def claude_session(transcript_path):
    """(entrypoint, session title) from the end of a Claude Code transcript."""
    path = Path(transcript_path)
    with path.open("rb") as f:
        f.seek(0, 2)
        start = max(0, f.tell() - 3_000_000)
        f.seek(start)
        lines = f.read().decode("utf-8", "replace").splitlines()
    if start:
        lines = lines[1:]                                   # the first line was cut in half
    entry = title = None
    for line in reversed(lines):
        if title is None and '"type":"custom-title"' in line:
            title = json.loads(line)["customTitle"]
        elif title is None and '"type":"agent-name"' in line:
            title = json.loads(line)["agentName"]
        if entry is None and '"entrypoint":"' in line:
            entry = json.loads(line)["entrypoint"]
        if entry and title:
            break
    return entry, title or "Claude"                         # an untitled session is named by its app


def codex_session(session_id):
    home = Path(os.environ["CODEX_HOME"]) if "CODEX_HOME" in os.environ else Path.home() / ".codex"
    for line in reversed((home / "session_index.jsonl").read_text(encoding="utf-8").splitlines()):
        item = json.loads(line)
        if item["id"] == session_id:
            return item["thread_name"]
    return "Codex"                                          # a thread not named yet


def spoken(app, prompt):
    """Whether voice.py sent this message to this app in the last ten minutes."""
    if not SENT.exists():
        return False                                        # voice has never sent anything
    said = " ".join(prompt.split())
    now = time.time()
    return any(e["app"] == app and " ".join(e["text"].split()) == said and now - e["time"] < 600
               for e in json.loads(SENT.read_text(encoding="utf-8")))


def take_unheard(app, session):
    """The starts of this chat's replies the user didn't get to hear, removed from the list as they are taken."""
    if not UNHEARD.exists():
        return []
    notes = json.loads(UNHEARD.read_text(encoding="utf-8"))
    now = time.time()
    mine = [n["start"] for n in notes if n["app"] == app and n["session"] == session and now - n["time"] < 3600]
    rest = [n for n in notes if not (n["app"] == app and n["session"] == session)]
    UNHEARD.write_text(json.dumps(rest, ensure_ascii=False), encoding="utf-8")
    return mine


def missed_note(starts):
    quoted = "; ".join(f"\"{s}…\"" for s in starts)
    return (f" The user didn't hear these earlier messages of yours to the end (they started talking over them): "
            f"{quoted}. If one of them holds something the user still needs, such as a result, a problem or "
            f"something they must do, mention just that point briefly in your reply, in your own words, worked "
            f"in where it fits; never with a stock lead-in, and never repeat the whole message. If nothing in them "
            f"matters now, say nothing about them.")


def post(path, body):
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", json.dumps(body).encode("utf-8"),
                                     {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=3)
    except urllib.error.URLError:
        pass                                                # voice.py isn't running: voice is off


def codex_update(transcript_path):
    """The latest update ("commentary") Codex wrote in the current turn, or None."""
    path = Path(transcript_path)
    with path.open("rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 1_000_000))
        lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    for line in reversed(lines):
        if '"type":"message"' not in line:
            continue
        item = json.loads(line).get("payload", {})
        if item.get("role") == "user":
            return None                                     # nothing said yet in this turn
        if item.get("role") == "assistant" and item.get("phase") == "commentary":
            return "".join(c.get("text", "") for c in item["content"])
    return None


def main():
    app = sys.argv[1]
    event = sys.argv[2] if len(sys.argv) > 2 else "stop"
    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if event == "display":
        entry, session = claude_session(data["transcript_path"])
        if entry in ("claude-desktop", "cli"):
            post("/transcript", {"app": app, "session": session, "path": data["transcript_path"]})
            post("/part", {"app": app, "session": session, "message_id": data["message_id"], "index": data["index"],
                           "final": data["final"], "delta": data["delta"]})
        return
    if event == "tool":
        print("{}")                                         # Codex wants JSON on stdout
        if data.get("transcript_path"):
            text = codex_update(data["transcript_path"])
            if text:
                post("/say", {"app": app, "session": codex_session(data["session_id"]), "text": text})
        return
    if event == "prompt":
        out = {}
        if app == "claude":                                 # so voice can follow this chat's messages as they are saved
            post("/transcript", {"app": app, "session": claude_session(data["transcript_path"])[1], "path": data["transcript_path"]})
        if spoken(app, data["prompt"]):
            session = claude_session(data["transcript_path"])[1] if app == "claude" else codex_session(data["session_id"])
            missed = take_unheard(app, session)
            note = spoken_note() + (missed_note(missed) if missed else "")
            out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": note}}
        print(json.dumps(out))
        return
    print("{}")                                             # Codex wants JSON on stdout
    text = data["last_assistant_message"]
    if not text:
        return
    if app == "claude":
        entry, session = claude_session(data["transcript_path"])
        if entry not in ("claude-desktop", "cli"):
            return                                          # headless runs stay silent
    elif app == "codex":
        session = codex_session(data["session_id"])
    else:
        raise SystemExit(f"unknown app {app!r}")
    post("/say", {"app": app, "session": session, "text": text})


if __name__ == "__main__":
    main()
