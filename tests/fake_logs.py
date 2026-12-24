"""Made-up Claude Code logs. Nothing here comes from a real session."""
import json
import os
import random
import time
from datetime import datetime, timezone

HOUR = 3600.0


class Logs:
    def __init__(self, home, now=None):
        self.home, self.now, self.n = str(home), now or time.time(), 0
        self.projects = os.path.join(self.home, "projects")
        os.makedirs(self.projects, exist_ok=True)

    def uid(self, kind="u"):
        self.n += 1
        return "%s_%06d" % (kind, self.n)

    def chat(self, project, model="claude-opus-5-6", hours_ago=30.0, parent=None):
        return Chat(self, project, model, self.now - hours_ago * HOUR, parent)


class Chat:
    def __init__(self, logs, project, model, start, parent):
        self.logs, self.model, self.clock = logs, model, start
        self.cwd = "/work/" + project
        self.id = logs.uid("agent" if parent else "chat")
        folder = os.path.join(logs.projects, self.cwd.replace("/", "-").replace(" ", "-"))
        if parent:
            folder = os.path.join(folder, parent.id, "subagents")
        os.makedirs(folder, exist_ok=True)
        self.path, self.helper, self.context = os.path.join(folder, self.id + ".jsonl"), bool(parent), 0
        self.records = []

    def add(self, kind, step=20.0, **fields):
        self.clock += step
        when = datetime.fromtimestamp(self.clock, timezone.utc).isoformat().replace("+00:00", "Z")
        record = {"type": kind, "uuid": self.logs.uid(), "timestamp": when, "cwd": self.cwd,
                  "sessionId": self.id, "isSidechain": self.helper}
        record.update(fields)
        self.records.append(record)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        return record

    def ask(self, text, step=60.0, **fields):
        return self.add("user", step, message={"role": "user", "content": text}, **fields)

    def say(self, new=2000, out=400, tool=None, tool_input=None, result=None, copies=1, step=20.0, cold=False, **usage):
        """One answer. `new` tokens join the history; the rest is read from the cache."""
        read = 0 if cold else self.context
        self.context += new
        numbers = {"input_tokens": 5, "cache_creation_input_tokens": self.context - read,
                   "cache_read_input_tokens": read, "output_tokens": out}
        numbers.update(usage)
        content = [{"type": "text", "text": "SECRET-ANSWER"}]
        call = None
        if tool:
            call = self.logs.uid("toolu")
            content = [{"type": "tool_use", "id": call, "name": tool, "input": tool_input or {}}]
        message = {"id": self.logs.uid("msg"), "role": "assistant", "model": self.model,
                   "content": content, "usage": numbers}
        for _ in range(copies):
            self.add("assistant", step / copies, message=message)
        if call:
            self.add("user", 1.0, message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call, "content": result or "SECRET-OUTPUT %s" % call}]})
        return message["id"]

    def work(self, turns, new=1500, out=400):
        """Ordinary work: edits, so it is never mistaken for a look-up run."""
        for i in range(turns):
            self.say(new, out, "Edit", {"file_path": "/work/SECRET-FILE.py", "n": self.logs.n})


def healthy(logs, projects=("notes-app", "recipe-site", "budget-sheet")):
    """Three projects used evenly: short chats, own prompts, no repeats."""
    for p, name in enumerate(projects):
        for c in range(4):
            chat = logs.chat(name, "claude-sonnet-5-6", hours_ago=20 + 30 * c + p)
            for q in range(4):
                chat.ask("SECRET-PROMPT question %s for %s" % ("abcd"[q] * 9, name))
                chat.work(4)


def example(logs):
    """The sample for the reel: one busy agent, many helpers, a long chat and a forgotten loop."""
    random.seed(7)
    healthy(logs, ("notes-app", "recipe-site", "budget-sheet"))
    for day in range(6):
        chat = logs.chat("research-agent", hours_ago=14 + day * 24)
        chat.ask("SECRET-PROMPT look into the next topic, number " + "abcdef"[day] * 9)
        chat.work(6)
        for _ in range(random.randint(11, 19)):
            run = logs.chat("research-agent", hours_ago=13.8 + day * 24, parent=chat)
            run.ask("SECRET-PROMPT look into one part")
            run.work(random.randint(6, 12), 3000, 700)
    for start in (40, 90):
        long_chat = logs.chat("online-shop", hours_ago=start)
        for part in "pqrst":
            long_chat.ask("SECRET-PROMPT keep going on the shop " + part * 9)
            long_chat.work(28, 2600, 300)
    loop = logs.chat("price-watcher", hours_ago=60)
    for _ in range(90):
        loop.ask("SECRET-PROMPT check the prices again and tell me if anything changed", step=1800)
        loop.say(1500, 500, "WebFetch", {"url": "https://example.com"})
        loop.say(900, 500)


if __name__ == "__main__":
    import sys
    example(Logs(sys.argv[1]))
