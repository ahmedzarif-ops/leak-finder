#!/usr/bin/env python3
"""Leak finder: see where your Claude Code usage went, and what to do about it.

    python3 -I leak_finder.py            last 7 days
    python3 -I leak_finder.py --days 30  a longer window
    python3 -I leak_finder.py --share    project names hidden, safe to post
    python3 -I leak_finder.py --json     the same numbers for other programs

It only reads the session logs Claude Code keeps on this computer. It saves nothing,
never goes online, and never prints your messages, commands or file names.

MIT License, Your Growth System.
"""
import _signal      # built in, so it loads at once
if __name__ == "__main__" and _signal.getsignal(_signal.SIGINT) == _signal.default_int_handler:
    _signal.signal(_signal.SIGINT, _signal.SIG_DFL)     # Ctrl-C while the rest loads: just stop, no error text
import argparse
import bisect
import collections
import concurrent.futures
import hashlib
import json
import multiprocessing
import os
import re
import signal
import stat
import sys
import textwrap
import time
import unicodedata
from datetime import datetime, timezone

# Dollars per million tokens: input, 5-minute cache write, 1-hour cache write, cache read, output.
# Source: https://platform.claude.com/docs/en/about-claude/pricing
PRICES_CHECKED = "2026-12-24"
PRICES = {
    ("fable", 5, 2): (8, 10, 16, 0.20, 40),
    ("fable", 5, 1): (10, 12.5, 20, 0.25, 50),
    ("fable", 5, 0): (10, 12.5, 20, 1, 50),
    ("mythos", 5, 2): (8, 10, 16, 0.20, 40),
    ("mythos", 5, 1): (10, 12.5, 20, 0.25, 50),
    ("mythos", 5, 0): (10, 12.5, 20, 1, 50),
    ("opus", 5, 6): (4, 5, 8, 0.20, 20),
    ("opus", 5, 5): (4, 5, 8, 0.20, 20),
    ("opus", 5, 0): (5, 6.25, 10, 0.50, 25),
    ("opus", 4, 8): (5, 6.25, 10, 0.50, 25),
    ("opus", 4, 7): (5, 6.25, 10, 0.50, 25),
    ("opus", 4, 6): (5, 6.25, 10, 0.50, 25),
    ("opus", 4, 5): (5, 6.25, 10, 0.50, 25),
    ("opus", 4, 1): (15, 18.75, 30, 1.50, 75),
    ("opus", 4, 0): (15, 18.75, 30, 1.50, 75),
    ("sonnet", 5, 6): (2, 2.5, 4, 0.10, 10),
    ("sonnet", 5, 5): (2, 2.5, 4, 0.10, 10),
    ("sonnet", 5, 0): (2, 2.5, 4, 0.20, 10),
    ("sonnet", 4, 6): (3, 3.75, 6, 0.30, 15),
    ("sonnet", 4, 5): (3, 3.75, 6, 0.30, 15),
    ("sonnet", 4, 0): (3, 3.75, 6, 0.30, 15),
    ("haiku", 5, 5): (0.10, 0.125, 0.20, 0.01, 0.50),
    ("haiku", 4, 5): (1, 1.25, 2, 0.10, 5),
}
HAIKU_LONG = 100_000    # Haiku 5.5 costs five times more when the prompt is longer than this
FAST_MODE = 2           # fast mode doubles every price
US_ONLY = 1.1           # US-only processing adds 10% (Claude 4.6 and later)

# What counts as a leak. All of these are judgement calls, kept here so you can change them.
MIN_MESSAGES = 20       # below this there is too little to judge
MIN_SHARE = 0.05        # smaller leaks are not worth your time
PROJECT_SHARE = 0.50    # one project took this much ...
PROJECT_SKEW = 1.5      # ... and this many times its share of the prompts
HELPER_SHARE = 0.40
LONG_CHAT = 100_000     # tokens of old history; only the part above this is counted
MANY_HELPERS = 10       # helpers started by one prompt
SMALL_ANSWER = 10_000   # a look-up run writes at most this many tokens in total
BIG_OUTPUT = 8_000      # letters; about 2,000 tokens
SAME_READS = 3
SAME_PROMPT = 10
SAME_STEP = 10
ALONE_HOURS = 3

# Limits that keep the tool from hanging.
TIME_LIMIT = 45                 # seconds of reading
MAX_FILE = 2 * 1024 ** 3
MAX_LINE = 16 * 1024 ** 2       # one line can take 40 times its size in memory
LONG_LINE = 1024 ** 2    # look at the clock before reading a line this long
MAX_DIGITS = 1_000
MAX_TOKENS = 1e7        # no single message can use this many
MAX_NAME = 60

LOOKUP_TOOLS = {"Read", "Grep", "Glob", "LS", "ToolSearch"}
LOOKUP_COMMAND = re.compile(r"(ls|cat|head|tail|wc|grep|rg|find|pwd|tree|stat|git (status|log|diff|show))\b")
SIDE_COMMAND = re.compile(r"(cd|echo|sort|uniq|cut|sed -n)\b")
NOT_A_PROMPT = ("<task-notification", "<system-reminder", "<local-command", "[Request interrupted",
                "This session is being continued", "Caveat:", "<bash-")


# ---------- reading one log file ----------

def model_key(name):
    """'claude-opus-4-5-20251101' -> ('opus', 4, 5). None when it is not a Claude model."""
    name = name.lower() if isinstance(name, str) else ""
    m = re.search(r"(fable|mythos|opus|sonnet|haiku)-(\d{1,2})(?:[-.](\d{1,2}))?(?!\d)", name)
    if m:
        return m.group(1), int(m.group(2)), int(m.group(3) or 0)
    m = re.search(r"claude-(\d)(?:[-.](\d))?-(fable|mythos|opus|sonnet|haiku)", name)
    return (m.group(3), int(m.group(1)), int(m.group(2) or 0)) if m else None


def model_label(key):
    if key is None:
        return "Not a Claude model"
    return "%s %d%s" % (key[0].title(), key[1], ".%d" % key[2] if key[2] else "")


def prices_for(key):
    """Listed price, or the nearest listed version of the same family."""
    if key in PRICES:
        return PRICES[key]
    family = sorted(k for k in PRICES if k[0] == key[0])
    return PRICES[family[-1] if key > family[-1] else min(k for k in family if k > key)]


def is_count(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < MAX_TOKENS


def number(value):
    return int(value) if is_count(value) else 0


def token_counts(usage):
    """The token numbers of one answer. None when there are none, or when one is damaged."""
    total = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                                    "output_tokens")]
    parts = as_dict(usage.get("cache_creation"))
    split = [parts.get(k) for k in ("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens")]
    given = [v for v in total + split if v is not None]
    if not given or not all(map(is_count, given)):
        return None
    fresh, written, read, out = map(number, total)
    hour, short = map(number, split)
    if total[1] is None:        # only the split was logged
        written = hour + short
    return {"fresh": fresh, "written": written, "hour": min(written, hour), "read": read, "out": out}


def whole_number(digits):
    """Very long numbers take Python 3.9 many seconds to read. No real log has one."""
    if len(digits) > MAX_DIGITS:
        raise ValueError
    return int(digits)


def as_dict(value):
    return value if isinstance(value, dict) else {}


DATE = re.compile(r"(\d{4}-\d\d-\d\d)[Tt ](\d\d:\d\d:\d\d)(?:[.,](\d+))?\s*(?:[Zz]|([+-]\d\d):?(\d\d)?)?", re.ASCII)


def timestamp(text):
    """Seconds since 1970, or None for a damaged date. Older Pythons read fewer forms, so all get the same one."""
    m = DATE.fullmatch(text) if isinstance(text, str) else None
    if not m:
        return None
    day, clock, fraction, hours, minutes = m.groups()
    try:
        return datetime.fromisoformat("%sT%s.%s%s:%s" % (day, clock, (fraction or "")[:6].ljust(6, "0"),
                                                         hours or "+00", minutes or "00")).timestamp()
    except (ValueError, OverflowError):
        return None


def digest(text):
    return hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).digest()


def result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_lookup(name, tool_input):
    if name in ("Bash", "PowerShell"):
        command = as_dict(tool_input).get("command")
        if not isinstance(command, str) or re.search(r"`|\$\(|-exec|-delete|-ok", command):
            return False
        command = re.sub(r"'[^']*'|\"[^\"]*\"", "text", command)
        command = re.sub(r"2>\s*/dev/null|2>&1", "", command)
        if ">" in command:
            return False
        parts = [p.strip() for p in re.split(r"[;&|\n]+", command) if p.strip()]
        return (any(LOOKUP_COMMAND.match(p) for p in parts)
                and all(LOOKUP_COMMAND.match(p) or SIDE_COMMAND.match(p) for p in parts))
    return name in LOOKUP_TOOLS


REMINDERS = re.compile(r"(?:\s*<system-reminder>.*?</system-reminder>)+", re.DOTALL)


def typed_text(content):
    """The words of a prompt, without the notes Claude Code puts in front of them."""
    if isinstance(content, list):
        content = [b for b in content if not result_text([b]).lstrip().startswith(NOT_A_PROMPT)
                   or REMINDERS.match(result_text([b]))]
    text = result_text(content)
    reminders = REMINDERS.match(text)
    return text[reminders.end() if reminders else 0:].strip()


def prompt_of(record):
    """(fingerprint or None, sent by a person or script) for a prompt record; None for anything else."""
    kind = as_dict(record.get("origin")).get("kind")
    if record.get("type") == "attachment":
        queued = as_dict(record.get("attachment"))
        kind = as_dict(queued.get("origin")).get("kind")
        if queued.get("type") != "queued_command" or queued.get("commandMode") != "prompt":
            return None
        content = queued.get("prompt")
    else:
        if record.get("isMeta") or record.get("isSidechain") or record.get("isCompactSummary"):
            return None
        content = as_dict(record.get("message")).get("content")
    text = typed_text(content)
    if text.startswith(NOT_A_PROMPT):
        return None
    if not text and not (isinstance(content, list)      # a prompt can be only a picture or a file
                         and any(as_dict(b).get("type") in ("image", "document") for b in content)):
        return None
    scheduled = text.startswith("<scheduled-task") or record.get("turnOrigin") == "scheduled"
    mark = None
    if len(text) >= 40 and not text.startswith("<command-"):
        # Numbers and IDs become #. A run of only letters, like "defaced", stays.
        plain = re.sub(r'\bid="[^"]*"|[0-9a-f]{8,}|\d+', lambda m: m[0] if m[0].isalpha() else "#", text)
        mark = digest(" ".join(plain.split()))
    return mark, not scheduled and kind in (None, "human")


def lines_of(handle):
    """Lines of a file. A line longer than MAX_LINE comes back as None, without filling memory."""
    while True:
        line = handle.readline(MAX_LINE)
        if not line:
            return
        if len(line) == MAX_LINE and not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = handle.readline(MAX_LINE)
            yield None
        else:
            yield line


def open_regular(path):
    """Open without following links and without waiting on pipes."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    return os.fdopen(fd, "rb")


def coded(path):
    """A path as Claude Code writes it in its own folder names. It counts an emoji as two letters."""
    return re.sub(r"[^A-Za-z0-9]", lambda m: "--" if m[0] > "\uffff" else "-", path)


def cut_off(line):
    """True when a line is not a whole record, like the last line of a file that was cut short."""
    line = line.strip()
    return bool(line) and not (line.startswith(b"{") and line.endswith(b"}"))


def read_log(path, helper, cut, deadline):
    """Counts from one log. Message text is looked at only to measure or fingerprint it."""
    messages = {}               # id -> dict, in the order they were sent
    prompts, tools = [], {}
    results, sent = {False: [], True: []}, {False: 0, True: 0}      # main chat and subagent lines apart
    cwds, broken, prompt_no, last_person = [], 0, 0, None
    steps = collections.defaultdict(dict)
    lookups = others = 0
    latest = time.time() + 86400    # a date after tomorrow is a broken date
    with open_regular(path) as handle:
        for count, line in enumerate(lines_of(handle)):
            if (count % 200 == 0 or len(line or b"") > LONG_LINE) and time.time() > deadline:
                return {"late": True}
            if count == 0 and line and line.startswith(b"\xef\xbb\xbf"):
                line = line[3:]         # a mark some editors put at the start of a file
            if line is None or cut_off(line):
                broken += 1
                continue
            if not any(word in line for word in (b'"usage"', b'"user"', b'"queued_command"', b'"assistant"')):
                continue
            try:
                record = json.loads(line, parse_int=whole_number)
            except (ValueError, RecursionError):
                broken += 1
                continue
            if not isinstance(record, dict):
                broken += 1
                continue
            when = timestamp(record.get("timestamp"))
            if when is None or when > latest:
                broken += record.get("type") in ("assistant", "user", "attachment")
                continue
            cwd = record.get("cwd")
            if isinstance(cwd, str) and cwd and cwd not in cwds and len(cwds) < 20:
                cwds.append(cwd)
            message = as_dict(record.get("message"))
            content = message.get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []

            if record.get("type") == "assistant":
                if message.get("model") == "<synthetic>":
                    continue
                key = message.get("id") or record.get("requestId") or record.get("uuid")
                model, usage = message.get("model"), as_dict(message.get("usage"))
                counts = token_counts(usage)
                if not isinstance(key, str) or not isinstance(model, str) or not model.strip() or not counts:
                    broken += 1
                    continue
                if key not in messages:
                    side = helper or bool(record.get("isSidechain"))
                    sent[side] += 1
                    messages[key] = {
                        "id": key, "when": when, "model": model_key(model),
                        "fresh": 0, "written": 0, "hour": 0, "read": 0, "out": 0, "fast": False, "us": False,
                        "helper": side, "stuck": False,
                        "alone": not helper and last_person is not None and when - last_person > ALONE_HOURS * 3600,
                        "prompt": prompts[-1][2] if prompts else None}
                item = messages[key]
                # A streamed answer is logged several times. Keep one, with the final (largest) numbers.
                for name, value in counts.items():
                    item[name] = max(item[name], value)
                item["fast"] = item["fast"] or usage.get("speed") == "fast"
                item["us"] = item["us"] or usage.get("inference_geo") == "us"
                for block in blocks:
                    if block.get("type") == "tool_use" and isinstance(block.get("id"), str) and block["id"] not in tools:
                        name = str(block.get("name"))
                        if is_lookup(name, block.get("input")):
                            lookups += 1
                        else:
                            others += 1
                        step = digest(name + json.dumps(block.get("input"), sort_keys=True))
                        tools[block["id"]] = (step, key, name)
            elif record.get("type") in ("user", "attachment"):
                for block in blocks:
                    call = tools.get(block.get("tool_use_id")) if block.get("type") == "tool_result" and isinstance(
                        block.get("tool_use_id"), str) else None
                    if call:
                        text = result_text(block.get("content"))
                        mark = digest(text)
                        steps[(call[0], mark, prompt_no)][call[1]] = True
                        if len(text) >= BIG_OUTPUT and when >= cut:
                            side = messages[call[1]]["helper"]
                            results[side].append((block["tool_use_id"], mark, len(text) // 4, sent[side], call[2] == "Read"))
                        if call[2] == "AskUserQuestion" and not block.get("is_error"):
                            last_person = when      # a person picked an answer
                if not any(b.get("type") == "tool_result" for b in blocks):
                    prompt = prompt_of(record)
                    if prompt:
                        prompt_no += 1
                        prompts.append((record.get("uuid") if isinstance(record.get("uuid"), str) else None,
                                        when, prompt[0], prompt[1]))
                        if prompt[1] or last_person is None:
                            last_person = when

    for same in steps.values():
        if len(same) >= SAME_STEP:
            for key in list(same)[1:]:
                messages[key]["stuck"] = True
    ordered, priced = list(messages.values()), []
    for side in (False, True):
        stream = [m for m in ordered if m["helper"] == side]
        price(stream)
        priced += carry_cost(results[side], stream)
    small = lookups > 0 and others == 0 and sum(m["out"] for m in ordered) <= SMALL_ANSWER
    return {"messages": [m for m in ordered if m["when"] >= cut], "broken": broken, "cwds": cwds,
            "prompts": prompts, "results": priced, "small": small}


def price(ordered):
    """Add the price-based weight, and the part of it spent on old history above LONG_CHAT."""
    before = 0
    for m in ordered:
        size = m["fresh"] + m["written"] + m["read"]
        m["size"] = size
        if m["model"] is None:
            m["weight"] = m["old"] = 0.0
            m["read_price"] = m["write_price"] = 0.0
            continue
        scale = 1e-6 * (FAST_MODE if m["fast"] else 1)
        scale *= US_ONLY if m["us"] and m["model"][1:] >= (4, 6) else 1
        scale *= 5 if m["model"] == ("haiku", 5, 5) and size > HAIKU_LONG else 1
        fresh, short, hour, read, out = (p * scale for p in prices_for(m["model"]))
        m["weight"] = (m["fresh"] * fresh + (m["written"] - m["hour"]) * short + m["hour"] * hour
                       + m["read"] * read + m["out"] * out)
        m["read_price"], m["write_price"] = read, hour if m["hour"] else short if m["written"] else fresh
        # Old history = what the turn before had already sent. It is either read from the cache
        # or, after a break, written to the cache again at the higher price.
        old = min(before, size)
        reread = max(0, min(m["read"], old) - LONG_CHAT)
        rewritten = min(max(0, old - max(m["read"], LONG_CHAT)), m["written"])
        m["old"] = reread * read + rewritten * m["write_price"]
        before = size


def carry_cost(results, ordered):
    """Cost of a tool output: written once, then re-read on every later turn until the chat is cut down."""
    place, sized = [], []       # an output is sent with the next message that has a size
    for m in ordered:
        place.append(len(sized))
        if m["size"]:
            sized.append(m)
    ordered = sized
    total, sums, ends, end = 0.0, [0.0], [0] * (len(ordered) + 1), len(ordered)
    for m in ordered:
        total += m["read_price"]
        sums.append(total)
    for i in range(len(ordered) - 1, -1, -1):
        ends[i] = end
        if i and ordered[i]["size"] < ordered[i - 1]["size"] / 2:
            end = i
    results = [(tool_id, mark, tokens, place[at], is_read) for tool_id, mark, tokens, at, is_read in results
               if at < len(place) and place[at] < len(ordered)]
    together = collections.defaultdict(dict)
    for tool_id, _, tokens, at, _ in results:
        together[at][tool_id] = tokens
    together = {at: sum(sizes.values()) for at, sizes in together.items()}
    priced = []
    for tool_id, mark, tokens, at, is_read in results:
        size = ordered[at]["size"]      # one message never sent more than this, so its outputs share it
        cost = tokens * min(1, size / together[at]) * (ordered[at]["write_price"] + sums[max(ends[at], at + 1)] - sums[at + 1])
        priced.append((tool_id, mark, min(tokens, size), cost, is_read))
    return priced


# ---------- finding and reading all logs ----------

def log_folders():
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    homes = [h for h in custom.split(",") if h.strip()] if custom else ["~/.claude", "~/.config/claude"]
    if custom and os.path.isdir(os.path.expanduser(custom)):
        homes = [custom]            # one folder with a comma in its name
    found = []
    for home in homes:
        folder = os.path.realpath(os.path.join(os.path.expanduser(home.strip()), "projects"))
        if os.path.isdir(folder) and folder not in found:
            found.append(folder)
    return found


def is_link(path):
    """A link, or a Windows junction, which is a folder that points somewhere else."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == 0xA0000003


def last_date(path, size):
    """The newest date near the end of a log. A copied or restored file can have a file date that is too old."""
    try:
        with open_regular(path) as handle:
            handle.seek(max(0, size - 65536))
            dates = re.findall(rb'"timestamp"\s*:\s*"([^"]{1,40})"', handle.read(65536))
    except OSError:
        return 0
    return max([timestamp(d.decode("ascii", "replace")) or 0 for d in dates], default=0)


def find_logs(roots, cut, old_until=float("inf")):
    """The logs to read. Logs with an old file date are looked into only until old_until."""
    files, skipped = [], collections.Counter()
    for root in roots:
        def unreadable(_error):
            skipped["unreadable"] += 1
        for folder, subfolders, names in os.walk(root, onerror=unreadable, followlinks=False):
            links = {s for s in subfolders if is_link(os.path.join(folder, s))}
            skipped["links"] += len(links)
            subfolders[:] = [s for s in subfolders if s not in links]
            for name in names:
                if not name.endswith(".jsonl"):
                    continue
                path = os.path.join(folder, name)
                try:
                    info = os.lstat(path)
                except OSError:
                    skipped["unreadable"] += 1
                    continue
                if stat.S_ISLNK(info.st_mode):
                    skipped["links"] += 1
                elif not stat.S_ISREG(info.st_mode):
                    skipped["not regular files"] += 1
                elif info.st_mtime < cut and time.time() > old_until:
                    skipped["not read in time"] += 1
                elif info.st_mtime >= cut or last_date(path, info.st_size) >= cut:
                    if info.st_size > MAX_FILE:
                        skipped["too big"] += 1
                        continue
                    parts = os.path.relpath(path, root).split(os.sep)
                    helper = len(parts) > 2
                    files.append({"path": path, "folder": (root, parts[0]), "helper": helper,
                                  "chat": parts[1] if helper else name[:-6],
                                  "size": info.st_size, "mtime": info.st_mtime})
    return files, skipped


def ignore_ctrl_c():
    """For the workers: the main program stops them."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def hold_ctrl_c(on):
    """Ctrl-C waits while workers start, and they start with it off. Windows has no way to do this."""
    if hasattr(signal, "pthread_sigmask"):
        signal.pthread_sigmask(signal.SIG_BLOCK if on else signal.SIG_UNBLOCK, {signal.SIGINT})


def read_all(files, cut, skipped, deadline):
    """Read every file, the largest first, on several cores when there is a lot to read."""
    files.sort(key=lambda f: -f["size"])
    live = sys.stderr.isatty()
    if not live:
        print("Reading %s ..." % plural(len(files), "log file"), file=sys.stderr)

    def keep(i, file, get):
        try:
            file["log"] = get()
        except concurrent.futures.BrokenExecutor:
            lost.append(file)       # a worker died, and took the logs of all the others with it
            return
        except Exception:       # a bad file must never stop the report
            skipped["unreadable"] += 1
            return
        if file["log"].get("late"):
            del file["log"]
            skipped["not read in time"] += 1
        if live:
            print("\rReading log %d of %d " % (i, len(files)), end="", file=sys.stderr, flush=True)

    pool, lost = None, []
    if len(files) > 1 and sum(f["size"] for f in files) > 50e6:
        try:
            pool = concurrent.futures.ProcessPoolExecutor(
                min(6, os.cpu_count() or 1), multiprocessing.get_context("spawn"),      # makes no temporary files
                ignore_ctrl_c)
            hold_ctrl_c(True)
            waiting = {pool.submit(read_log, f["path"], f["helper"], cut, deadline): f for f in files}
        except (OSError, ImportError, RuntimeError):
            pool = None
        finally:
            hold_ctrl_c(False)
    if pool:
        for i, future in enumerate(concurrent.futures.as_completed(waiting), 1):
            keep(i, waiting[future], future.result)
        pool.shutdown()
    left = lost if pool else files      # after a worker died, read what is left here, on one core
    for i, file in enumerate(left, len(files) - len(left) + 1):
        keep(i, file, lambda: read_log(file["path"], file["helper"], cut, deadline))
    if live:
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr, flush=True)
    return [f for f in files if "log" in f]


# A folder path as Claude Code writes it in its own folder names, like -Users-sam-shop or C--Users-sam-shop.
CODED_HOME = re.compile(r"(?i)(?:[a-z]-)?-+(?:[^-]+-){0,7}(?:users|home)-")


def name_projects(files):
    """folder -> (project path). Work trees made by Claude Code count under their own project."""
    paths = {}
    for file in sorted(files, key=lambda f: (f["helper"], f["mtime"])):
        folder = file["folder"]
        for cwd in file["log"]["cwds"]:
            exact = coded(cwd) == folder[1]
            if folder not in paths or (exact and not paths[folder][1]):
                paths[folder] = (cwd, exact)
    home = os.path.expanduser("~")
    names = {}
    for file in files:
        folder = file["folder"]
        if folder in paths:
            path = re.split(r"[\\/]\.claude[\\/]worktrees[\\/]", paths[folder][0])[0].rstrip("\\/")
        else:
            own = coded(home)
            path = folder[1]
            if (path + "-").lower().startswith(own.lower() + "-"):
                rest = path[len(own):].strip("-")
                path = "~/" + rest if rest else home
            elif not CODED_HOME.match(path):
                path = path.strip("-") or home
        names[folder] = path
    return names, home


# The folder that holds the accounts: /Users or /home, first in the path or right after a drive or volume,
# also as /var/home (Fedora) and /System/Volumes/Data/Users (Mac).
HOMES = re.compile(r"(?i)(?:[a-z]:|[\\/][a-z]|[\\/](?:mnt|cygdrive|media|volumes)[\\/][^\\/]+"
                   r"|[\\/]{2}[^\\/]+(?:[\\/][^\\/]+)?)?(?:[\\/]+var|[\\/]+system[\\/]+volumes[\\/]+data)?"
                   r"[\\/]+(?:users|home)(?=[\\/]+[^\\/])")


def show_names(ranked, home, share):
    """Project path -> the name on screen: the folder name only, never the full path."""
    if share:
        return {p: "Project " + (chr(65 + i) if i < 26 else str(i + 1)) for i, p in enumerate(ranked)}

    def pieces(path):
        return [p for p in re.split(r"[\\/]", path) if p]

    def clean(piece):
        if CODED_HOME.match(piece):
            return "(name hidden)"
        return re.sub(r"[^\w .~@+()&-]", lambda m: m[0] if unicodedata.category(m[0]) in ("Mn", "Mc") else "?", piece)

    own = pieces(home.lower())

    def split(path):
        """The folders in a path. Everything up to an account name becomes ~, on this computer or an older one."""
        parts = pieces(path)
        account = len(own) if own and pieces(path.lower())[:len(own)] == own else 0
        homes = HOMES.match(path)
        if homes:
            account = max(account, len(pieces(homes[0])) + 1)
        return [clean(p) for p in ["~"] * bool(account) + parts[account:]] or ["(top folder)"]

    folders = {path: split(path) for path in ranked}
    same = collections.defaultdict(list)
    for path in ranked:
        same[folders[path][-1]].append(path)
    shown = {}
    for name, twins in same.items():
        # Folders with the same name: add the nearest folder above that tells them apart.
        above = collections.Counter((up, part) for path in twins if len(twins) > 1
                                    for up, part in enumerate(folders[path][-2::-1], 2))
        for path in twins:
            shown[path] = "(home folder)" if name == "~" else name
            for up, part in enumerate(folders[path][-2::-1], 2):
                if above[(up, part)] == 1:
                    shown[path] = part + ("/" if up == 2 else "/../") + name
                    break
    used, last = set(), collections.Counter()
    for path in ranked:                         # last resort: number the ones that still look the same
        name = shown[path] = shown[path] if len(shown[path]) <= MAX_NAME else shown[path][:MAX_NAME - 3] + "..."
        while shown[path] in used:
            last[name] += 1
            shown[path] = "%s (%d)" % (name, last[name] + 1)
        used.add(shown[path])
    return shown


# ---------- working out the leaks ----------

def plural(n, word, many=None):
    return "{:,} {}".format(n, word if n == 1 else many or word + "s")


def on_a_timer(sent):
    """The same prompt many times, marked as scheduled or at even gaps. A person repeating it is not a loop."""
    if len(sent) < SAME_PROMPT:
        return False
    if sum(not person for _, person in sent) >= SAME_PROMPT:
        return True
    times = sorted(when for when, _ in sent)
    gaps = sorted(b - a for a, b in zip(times, times[1:]))
    middle = gaps[len(gaps) // 2]
    even = sum(abs(g - middle) <= middle * 0.2 for g in gaps)
    return middle >= 60 and even >= len(gaps) * 0.6


def analyse(files, cut, share):
    # A resumed or forked chat copies old messages into a new file. Main chats come first, then chats
    # that began in their own folder, then older files, so every message is counted once, where it was first sent.
    def moved(file):
        return any(coded(cwd) != file["folder"][1] for cwd in file["log"]["cwds"][:1])
    files.sort(key=lambda f: (f["helper"], moved(f), f["mtime"], f["path"]))
    paths, home = name_projects(files)
    seen, seen_prompts, seen_results = {}, set(), set()
    kept, copies, prompt_times = [], 0, collections.defaultdict(list)
    prompts_by, repeats = collections.Counter(), collections.defaultdict(list)
    loads = collections.defaultdict(list)
    for number_, file in enumerate(files):
        project, log = paths[file["folder"]], file["log"]
        for m in log["messages"]:
            if m["id"] in seen:
                copies += 1
                first = seen[m["id"]]
                if m["weight"] > first["weight"]:       # the first copy stopped before the answer was done
                    first.update({k: m[k] for k in ("weight", "size", "old")})
                continue
            seen[m["id"]] = m
            m.update(project=project, file=number_, chat=file["chat"])
            kept.append(m)
        if not file["helper"]:
            for uid, when, mark, person in log["prompts"]:
                prompt_times[file["chat"]].append(when)
                uid = uid or (when, mark)
                if when < cut or uid in seen_prompts:
                    continue
                seen_prompts.add(uid)
                prompts_by[project] += 1
                if mark:
                    repeats[(project, mark)].append((when, person))
        for tool_id, mark, tokens, cost, is_read in log["results"]:
            if cost > 0 and tool_id not in seen_results:       # no cost: not a Claude model
                seen_results.add(tool_id)
                loads[(project, mark)].append((cost, tokens, is_read))

    unpriced = sum(m["model"] is None for m in kept)
    guessed = sorted({model_label(m["model"]) for m in kept if m["model"] and m["model"] not in PRICES})
    kept = [m for m in kept if m["model"]]
    total = sum(m["weight"] for m in kept)

    def table(key):
        weight, count = collections.Counter(), collections.Counter()
        for m in kept:
            weight[key(m)] += m["weight"]
            count[key(m)] += 1
        return [{"name": k, "share": w / total if total else 0, "messages": count[k]}
                for k, w in weight.most_common()]
    projects = table(lambda m: m["project"])
    names = show_names([p["name"] for p in projects], home, share)
    tables = {
        "by_project": [dict(p, name=names[p["name"]]) for p in projects],
        "by_model": table(lambda m: model_label(m["model"])),
        "main_or_helpers": table(lambda m: "Subagents" if m["helper"] else "Main chat"),
        "by_day": sorted(table(lambda m: datetime.fromtimestamp(m["when"]).strftime("%Y-%m-%d")),
                         key=lambda d: d["name"]),
    }
    leaks = []

    def leak(shape, weight, phrase, how, fix, least=MIN_SHARE):
        if total and weight / total >= least:
            leaks.append({"shape": shape, "share": min(1.0, weight / total), "headline": phrase, "how": how, "fix": fix})

    def weigh(items):
        return sum(m["weight"] for m in items)

    def mostly(items):
        by = collections.Counter()
        for project, weight in items:
            by[project] += weight
        return names[by.most_common(1)[0][0]]

    # 1. One project out of proportion to how much you asked of it.
    asked = sum(prompts_by.values())
    if len(projects) > 1 and asked >= 10:
        top = projects[0]
        part = prompts_by[top["name"]] / asked
        if top["share"] >= part * PROJECT_SKEW:
            leak("one_project", top["share"] * total, "came from one project: " + names[top["name"]],
                 "It got %s of your prompts but used %s of everything." % (percent(part), percent(top["share"])),
                 "Open that project first and check what runs there without you.", PROJECT_SHARE)

    # 2. Many helpers for one job, or helper agents in general.
    runs = collections.defaultdict(list)
    for m in kept:
        if m["helper"]:
            runs[m["file"]].append(m)
    jobs = collections.defaultdict(list)
    prompt_times = {chat: sorted(times) for chat, times in prompt_times.items()}
    for file_no, items in runs.items():
        chat = files[file_no]["chat"]
        if files[file_no]["helper"] and chat in prompt_times:      # without its main log, no telling which prompt
            job = bisect.bisect_right(prompt_times[chat], min(m["when"] for m in items))
            jobs[(chat, job)].append(weigh(items))
    big_jobs = [j for j in jobs.values() if len(j) >= MANY_HELPERS]
    fanned, helped = sum(map(sum, big_jobs)), sum(map(weigh, runs.values()))
    if big_jobs:
        leak("many_helpers", fanned,
             "came from %s that started %d or more subagents" % (plural(len(big_jobs), "job"), MANY_HELPERS),
             "We counted the subagent logs started after each prompt. The biggest job started %d." % max(map(len, big_jobs)),
             'Add a limit to your prompt, like "use at most 3 subagents".')
    if fanned < helped * 0.7 or not any(l["shape"] == "many_helpers" for l in leaks):
        leak("helper_agents", helped, "came from subagents",
             "Subagents keep their own logs. We added up %s." % plural(len(runs), "subagent run"),
             "Ask for subagents only on big jobs, and give them a smaller model.", HELPER_SHARE)

    # 3. Old history sent again and again.
    long_turns = [m for m in kept if not m["helper"] and m["old"] > 0]
    if long_turns:
        leak("long_chats", sum(m["old"] for m in long_turns), "went on re-reading old history in long chats",
             "%s sent over %s tokens of old chat again. We count only the part above that. Longest chat: %s tokens."
             % (plural(len(long_turns), "message"), "{:,}".format(LONG_CHAT),
                "{:,}".format(max(m["size"] for m in long_turns))),
             "Type /clear when you start a new task, or /compact to keep going.")

    # 4. The most expensive models used only to look things up.
    whole = collections.defaultdict(list)
    for m in kept:
        whole[m["file"]].append(m)
    small = [items for n, items in whole.items() if files[n]["log"]["small"]
             and all(m["model"][0] in ("opus", "fable", "mythos") for m in items)]
    if small:
        used = collections.Counter(model_label(m["model"]) for items in small for m in items).most_common(1)[0][0]
        helpers = sum(items[0]["helper"] for items in small)
        leak("big_model_small_jobs", sum(map(weigh, small)), "came from big models doing small look-ups",
             "%s (%s of them subagents), mostly on %s, only searched or read files and wrote a short answer."
             % (plural(len(small), "whole run"), "{:,}".format(helpers), used),
             'For look-ups, start a new chat and type /model sonnet there. '
             'For subagents, put "model: haiku" in the subagent\'s file.')

    # 5. The same big output loaded again and again.
    again = {k: v for k, v in loads.items() if len(v) >= SAME_READS and k[0] in names}
    if again:
        extra = {k: sum(c for c, _, _ in v[1:]) for k, v in again.items()}
        worst = max(again, key=lambda k: extra[k])
        leak("same_output_again", sum(extra.values()), "went on loading the same big output again",
             "%s came back word for word %d or more times. The worst (%s, about %s tokens) came back %d times in %s. "
             "Token sizes are estimated from text length."
             % (plural(len(again), "output"), SAME_READS, "a file" if again[worst][0][2] else "a tool result",
                "{:,}".format(again[worst][0][1]), len(again[worst]), names[worst[0]]),
             "Put a short summary in CLAUDE.md, or ask Claude to read only the lines it needs.")

    # 6. A chat left running, or going round in circles.
    timed = {k: len(v) for k, v in repeats.items() if on_a_timer(v)}
    loop = [m for m in kept if not m["helper"] and (m["project"], m["prompt"]) in timed]
    stuck = [m for m in kept if m["stuck"]]
    alone = [m for m in kept if m["alone"]]
    union = {m["id"]: m for m in loop + stuck + alone}.values()
    if union:
        where = mostly((m["project"], m["weight"]) for m in union)
        kinds = [
            (weigh(loop), "The same prompt was sent on a timer, up to %d times"
             % max([timed[(m["project"], m["prompt"])] for m in loop] or [0]),
             "If you no longer need it, ask Claude to cancel the loop, or turn the schedule off."),
            (weigh(stuck), "%s repeated a step that had already given the same result" % plural(len(stuck), "message"),
             "Press Esc when you see the same step repeat, then tell Claude what to try instead."),
            (weigh(alone), "%s came more than %d hours after the last prompt" % (plural(len(alone), "message"), ALONE_HOURS),
             "If you did not mean it to run, close that chat and check /tasks for work still running."),
        ]
        kinds.sort(key=lambda k: -k[0])
        leak("left_running", weigh(union), "came from chats left running or looping",
             ". ".join(k[1] for k in kinds if k[0] > 0) + ". Mostly in %s." % where, kinds[0][2])

    leaks.sort(key=lambda l: -l["share"])
    return {"messages": len(kept), "copies_ignored": copies, "prompts": asked,
            "list_price_usd": round(total, 2), "leaks": leaks[:5], "tables": tables,
            "unpriced_messages": unpriced, "guessed_prices": guessed}


# ---------- showing the answer ----------

def percent(part):
    return "under 1%" if 0 < part < 0.01 else "%.0f%%" % (part * 100)


def in_words(part):
    for low, high, words in ((.47, .53, "Half"), (.31, .355, "A third"), (.235, .265, "A quarter"),
                             (.645, .685, "Two thirds"), (.735, .765, "Three quarters")):
        if low <= part <= high:
            return words
    return percent(part)


NONE_READ = "Logs were found, but none could be read."


def answer(report):
    if report["messages"] < MIN_MESSAGES:
        return "Too little to judge: only %s in this window." % plural(report["messages"], "message")
    if not report["leaks"]:
        top = report["tables"]["by_project"][0]
        return "No clear leak found. Your biggest project, %s, used %s." % (top["name"], percent(top["share"]))
    top = report["leaks"][0]
    line = "%s of your usage %s." % (in_words(top["share"]), top["headline"])
    return line if top["share"] >= 0.15 else "No big leak. The largest is small: " + line


def side_by_side(left, right):
    width = 38
    for i in range(max(len(left), len(right))):
        a = left[i] if i < len(left) else ""
        b = right[i] if i < len(right) else ""
        yield (a.ljust(width) + "  " + b).rstrip()


def small_table(title, rows, limit):
    out = [title]
    for row in rows[:limit]:
        name = row["name"] if len(row["name"]) <= 27 else row["name"][:24] + "..."
        out.append("  %-27s %8s" % (name, percent(row["share"])))
    if len(rows) > limit:
        out.append("  %-27s %8s" % ("%d more" % (len(rows) - limit), percent(sum(r["share"] for r in rows[limit:]))))
    return out


def skipped_line(report):
    parts = ["%s %s" % ("{:,}".format(n), what) for what, n in sorted(report["skipped"].items()) if n]
    return "Skipped: " + ", ".join(parts) + "." if parts else ""


def screen(report):
    out = ["", "LEAK FINDER   last %s, %s" % (plural(report["days"], "day"), plural(report["messages"], "message")), ""]

    def wrapped(text, first="", rest=""):
        out.extend(textwrap.wrap(text, 80, initial_indent=first, subsequent_indent=rest))
    wrapped(report["answer"])
    out.append("")
    for i, leak in enumerate(report["leaks"], 1):
        wrapped("%s %s" % (percent(leak["share"]).rjust(4), leak["headline"]), "%d. " % i, " " * 8)
        wrapped(leak["how"], "        How we know: ", " " * 8)
        wrapped(leak["fix"], "        Do this: ", " " * 8)
    if report["leaks"]:
        out.append("")
    if report["messages"]:
        tables = report["tables"]
        days = tables["by_day"]
        title = "BY DAY"
        if len(days) > 8:
            days, title = sorted(days, key=lambda d: -d["share"])[:8], "BUSIEST DAYS"
        left = small_table("BY PROJECT", tables["by_project"], 5) + small_table("BY MODEL", tables["by_model"], 4)
        right = small_table("MAIN CHAT AGAINST SUBAGENTS", tables["main_or_helpers"], 2) + small_table(title, days, 8)
        out.extend(side_by_side(left, right))
        out.append("")
    wrapped("Shares are estimated from API prices (%s), not Anthropic's real meter." % PRICES_CHECKED)
    if report["leaks"]:
        wrapped("They show where usage went, not what you would save, and they can overlap.")
    if report["unpriced_messages"]:
        wrapped("Left out: %s from models that are not Claude." % plural(report["unpriced_messages"], "message"))
    if report["guessed_prices"]:
        wrapped("No listed price for %s, so the nearest version was used." % ", ".join(report["guessed_prices"]))
    if report["skipped"].get("not read in time"):
        wrapped("WARNING: some logs were not read in time, so these numbers are incomplete. Try fewer days.")
    if skipped_line(report):
        wrapped(skipped_line(report))
    return "\n".join(out) + "\n"


def can_analyse(file, cut, share):
    try:
        analyse([file], cut, share)
        return True
    except Exception:
        return False


def build(roots, days, share=False, now=None):
    now = now or time.time()
    cut = now - days * 86400
    start = time.time()
    files, skipped = find_logs(roots, cut, start + TIME_LIMIT / 3)      # the rest is for reading
    files = read_all(files, cut, skipped, start + TIME_LIMIT) if files else []
    none_read = not files and any(skipped[k] for k in ("unreadable", "too big", "not read in time"))
    skipped["broken lines"] += sum(f["log"]["broken"] for f in files)
    report = {"days": days}
    try:
        report.update(analyse(files, cut, share))
    except Exception:       # leave out the logs that cause it, count them, and report the rest
        good = [f for f in files if can_analyse(f, cut, share)]
        if not good or len(good) == len(files):
            raise
        skipped["unreadable"] += len(files) - len(good)
        print("Something in %s was not as expected, so it was left out." % plural(len(files) - len(good), "log"),
              file=sys.stderr)
        report.update(analyse(good, cut, share))
    if report["messages"] < MIN_MESSAGES:
        report["leaks"] = []
    report["skipped"] = {k: v for k, v in skipped.items() if v}
    report["prices_checked"] = PRICES_CHECKED
    report["answer"] = NONE_READ if none_read else answer(report)
    return report


def day_count(text):
    value = int(text)
    if not 1 <= value <= 3650:
        raise ValueError
    return value


def main():
    parser = argparse.ArgumentParser(description="See where your Claude Code usage went. Read only, never online.")
    parser.add_argument("--days", type=day_count, default=7, metavar="N", help="how many days to look back (default 7)")
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    parser.add_argument("--share", action="store_true", help="hide project names, so the result is safe to post")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    report = build(log_folders(), args.days, args.share)
    if args.json:
        print(json.dumps(report, indent=2))
    elif not report["messages"]:
        if report["answer"] == NONE_READ:
            print("\n" + NONE_READ)
        elif report["unpriced_messages"]:
            print("\nNo messages from Claude models found on this computer in the last %s." % plural(args.days, "day"))
            print("Left out: %s from models that are not Claude." % plural(report["unpriced_messages"], "message"))
        else:
            print("\nNo Claude Code messages found on this computer in the last %s." % plural(args.days, "day"))
            print("If you use Claude Code here, try a longer window: --days 30")
        if skipped_line(report):
            print(skipped_line(report))
    else:
        print(screen(report))
    return 0


def run():
    try:
        if signal.getsignal(signal.SIGINT) == signal.SIG_DFL:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        return main()
    except KeyboardInterrupt:
        ignore_ctrl_c()             # a second Ctrl-C must not break the clean stop
        for worker in multiprocessing.active_children():
            worker.terminate()
        print("\nStopped.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except Exception:           # no details: they could show a path or a name
        print("Sorry, something went wrong, so there is no report. Your logs were not changed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
