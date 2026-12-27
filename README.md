# Leak finder

Keep running out of Claude? This shows where your Claude Code usage went, and one thing to do about each leak.

![Example report with made-up numbers: half of the usage came from one project](example.png)

The numbers in the picture are made up.

## Run it

You need Python 3.9 or newer. There is nothing to install. Press the green **Code** button above, choose **Download ZIP**, and unzip it. Then open a terminal in this folder and type:

    python3 -I leak_finder.py

On Windows, type `python -I leak_finder.py`. The `-I` tells Python to ignore any other code left in the folder.

| Add this | What it does |
| --- | --- |
| `--days 30` | Look back 30 days. The normal window is 7. |
| `--share` | Hide project names, so you can post the result. |
| `--json` | Print the numbers for another program. |

## What it looks for

1. One project that uses far more than its share of your prompts.
2. One prompt that started 10 or more subagents (the small agents Claude starts to help), or subagents taking 40% or more.
3. Long chats that send a big old history again with every message.
4. Opus, Fable or Mythos doing whole runs of small look-ups.
5. The same big output, like a file, loaded 3 or more times.
6. Chats left running, or repeating the same step.

It shows up to 5 leaks. If it finds none, it says so. It leaves out leaks under 5%.

## Is it safe?

- It only reads. It saves no files, changes none, and never goes online.
- It never shows your messages, commands or file names. It shows numbers, dates, model names and project folder names, sometimes with the folder above. It hides your computer account name when it is part of a normal home folder path. With `--share` it hides the folder names too.
- It skips links and Windows junctions inside the log folder, pipes, files it cannot read, and files over 2 GB. It also skips lines that are cut off or over 64 MB, and messages with a damaged date or usage number, or with no date, ID, model name or usage numbers. It tells you how many files, links and lines it skipped.
- If the log folder itself is a link, it reads the folder the link points to.
- It stops reading after about 45 seconds. A very long line can add some seconds, because it finishes the line it is on. If some logs were not read by then, it tells you how many.

It is one plain file, so you can read it first, or ask Claude to check it for you.

## Good to know

- **The shares are estimates.** They use Claude's public API prices from 2026-12-24. Anthropic does not publish how its plan limits are counted, so your real meter can differ.
- **A share is where usage went, not what you would save.** Leaks can overlap.
- **It only sees Claude Code on this computer.** Claude on the web, your phone or another computer is not in these logs.
- **Old logs may be gone.** Claude Code deletes logs after 30 days unless you change that.
- **Not counted:** the short summary Claude Code writes when a chat gets too long, web search fees, and Codex.

## Check it yourself

    python3 -m unittest discover -s tests

The tests use made-up logs only.

MIT License. Made by Your Growth System.
