"""Run with:  python3 -m unittest discover -s tests"""
import ast
import concurrent.futures.process
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import leak_finder as lf            # noqa: E402
from fake_logs import Logs, example, healthy  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.logs = Logs(self.home)
        err, sys.stderr = sys.stderr, open(os.devnull, "w")
        self.addCleanup(lambda null=sys.stderr: (setattr(sys, "stderr", err), null.close()))

    def report(self, **options):
        return lf.build([self.logs.projects], options.pop("days", 7), **options)

    def shapes(self):
        return {l["shape"]: l for l in self.report()["leaks"]}

    def run_tool(self, *args):
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home))
        return subprocess.run([sys.executable, "-I", "-B", str(HERE.parent / "leak_finder.py"), *args],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=60)


class LeakShapes(Base):
    def test_no_leak(self):
        healthy(self.logs)
        report = self.report()
        self.assertEqual(report["leaks"], [])
        self.assertIn("No clear leak", report["answer"])

    def test_one_project(self):
        healthy(self.logs)
        chat = self.logs.chat("night-bot", hours_ago=10)
        chat.ask("SECRET-PROMPT one single job")
        chat.work(60, 1500, 4000)
        found = self.shapes()
        self.assertEqual(set(found), {"one_project"})
        self.assertIn("night-bot", found["one_project"]["headline"])

    def test_busy_project_you_asked_for_is_not_a_leak(self):
        healthy(self.logs, ("side-a", "side-b"))
        for c in range(6):
            chat = self.logs.chat("main-job", "claude-sonnet-5-6", hours_ago=15 + 20 * c)
            for q in "abcdefgh":
                chat.ask("SECRET-PROMPT " + q * 50)
                chat.work(4)
        report = self.report()
        self.assertGreater(report["tables"]["by_project"][0]["share"], 0.5)
        self.assertEqual(report["leaks"], [])

    def test_helper_agents(self):
        for c in range(6):
            chat = self.logs.chat("app-%d" % (c % 3), hours_ago=15 + 20 * c)
            for q in range(3):
                chat.ask("SECRET-PROMPT job " + "xyz"[q])
                chat.work(3)
                run = self.logs.chat("app-%d" % (c % 3), hours_ago=(self.logs.now - chat.clock) / 3600, parent=chat)
                run.work(8, 3000)
        self.assertEqual(set(self.shapes()), {"helper_agents"})

    def test_many_helpers_for_one_job(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", hours_ago=9)
        chat.ask("SECRET-PROMPT small job")
        chat.work(1)
        for _ in range(3):
            self.logs.chat("notes-app", hours_ago=8.9, parent=chat).work(3)
        chat.clock = self.logs.now - 8 * 3600
        chat.ask("SECRET-PROMPT big job")
        chat.work(1)
        for _ in range(14):
            self.logs.chat("notes-app", hours_ago=7.5, parent=chat).work(3)
        leak = self.shapes()["many_helpers"]
        self.assertIn("1 job ", leak["headline"])
        self.assertIn("started 14", leak["how"])

    def test_long_chat(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", hours_ago=9)
        chat.ask("SECRET-PROMPT start")
        chat.work(120, 4000, 200)
        self.assertIn("long_chats", self.shapes())

    def test_long_chat_cost_is_only_the_part_above_the_line(self):
        chat = self.logs.chat("one")
        chat.context = 150_000
        chat.say(new=0)             # first turn: nothing is old yet
        chat.say(new=1000)          # re-reads 150,000, so 50,000 above the line
        chat.say(new=0, cold=True)  # cache is gone: 151,005 old tokens written again
        log = lf.read_log(chat.path, False, 0, time.time() + 9)
        old = [round(m["old"], 6) for m in log["messages"]]
        self.assertEqual(old[0], 0)
        self.assertAlmostEqual(old[1], 50_000 * 0.20e-6, delta=0.0001)
        self.assertAlmostEqual(old[2], 51_000 * 5e-6, delta=0.0001)

    def test_big_model_small_jobs(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", hours_ago=9)
        chat.ask("SECRET-PROMPT look things up")
        chat.work(1)
        for i in range(6):
            run = self.logs.chat("notes-app", hours_ago=8.9, parent=chat)
            run.say(20000, 200, "Grep", {"pattern": "SECRET %d" % i})
            run.say(3000, 200, "Bash", {"command": "cd /x && ls -la 2>/dev/null | head -5"})
            run.say(500, 300)
        self.assertIn("6 whole runs (6 of them subagents)", self.shapes()["big_model_small_jobs"]["how"])

    def test_same_output_again(self):
        healthy(self.logs)
        for c in range(6):
            chat = self.logs.chat("notes-app", "claude-sonnet-5-6", hours_ago=9 + c * 5)
            chat.ask("SECRET-PROMPT read " + "abcdef"[c] * 40)
            chat.say(500, 100, "Read", {"file_path": "/work/SECRET-FILE"}, result="SECRET-LINE " * 7000)
            chat.say(21000, 100, "Edit", {"n": c})
            chat.work(4)
        leak = self.shapes()["same_output_again"]
        self.assertIn("a file, about 21,000 tokens", leak["how"])
        self.assertIn("6 times in notes-app", leak["how"])

    def test_loop_on_a_timer(self):
        healthy(self.logs)
        chat = self.logs.chat("watcher", "claude-sonnet-5-6", hours_ago=30)
        for i in range(30):
            chat.ask("SECRET-PROMPT run number %d: check the site for changes please" % i, step=1800)
            chat.say(800, 300)
        self.assertIn("up to 30 times", self.shapes()["left_running"]["how"])

    def test_person_repeating_a_prompt_is_not_a_loop(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", "claude-sonnet-5-6", hours_ago=30)
        for i in range(14):
            chat.ask("SECRET-PROMPT please carry on with the next step of the plan", step=60 * (1 + i * i % 37))
            chat.work(2)
        self.assertNotIn("left_running", self.shapes())

    def test_stuck_on_the_same_step(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", hours_ago=9)
        chat.ask("SECRET-PROMPT fix it")
        for _ in range(40):
            chat.say(500, 300, "Bash", {"command": "make"}, result="SECRET same error")
        self.assertIn("39 messages repeated a step", self.shapes()["left_running"]["how"])

    def test_kept_working_after_you_left(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", hours_ago=30)
        chat.ask("SECRET-PROMPT go")
        for _ in range(30):
            chat.say(1500, 400, "Edit", {"n": self.logs.n}, step=1200)
        self.assertIn("more than 3 hours after the last prompt", self.shapes()["left_running"]["how"])

    def test_shares_are_sorted_and_at_most_five(self):
        example(self.logs)
        shares = [l["share"] for l in self.report()["leaks"]]
        self.assertEqual(shares, sorted(shares, reverse=True))
        self.assertTrue(3 <= len(shares) <= 5)
        self.assertTrue(all(0 < s <= 1 for s in shares))


class Counting(Base):
    def test_streamed_copies_count_once_with_the_final_number(self):
        chat = self.logs.chat("one")
        message = {"id": "msg_x", "model": "claude-opus-5-6", "content": []}
        for out in (1, 50, 1000):
            chat.add("assistant", message=dict(message, usage={"output_tokens": out}))
        report = self.report()
        self.assertEqual((report["messages"], report["list_price_usd"]), (1, 0.02))

    def test_resumed_chat_counts_once(self):
        chat = self.logs.chat("one")
        chat.ask("SECRET-PROMPT hello")
        chat.work(30)
        before = self.report()
        Path(chat.path).with_name("resumed.jsonl").write_text(Path(chat.path).read_text())
        after = self.report()
        self.assertEqual(after["copies_ignored"], 30)
        self.assertEqual({k: before[k] for k in ("messages", "prompts", "list_price_usd")},
                         {k: after[k] for k in ("messages", "prompts", "list_price_usd")})

    def test_prices(self):
        def cost(model, **usage):
            chat = self.logs.chat("p", model)
            chat.add("assistant", message={"id": self.logs.uid(), "model": model, "usage": usage})
            return lf.read_log(chat.path, False, 0, time.time() + 9)["messages"][0]["weight"]
        million = 1_000_000
        self.assertAlmostEqual(cost("claude-opus-5-6", input_tokens=million, output_tokens=million), 24)
        self.assertAlmostEqual(cost("claude-opus-5-5", cache_read_input_tokens=million, speed="fast"), 0.4)
        self.assertAlmostEqual(cost("claude-sonnet-5-6", input_tokens=million, inference_geo="us"), 2.2)
        self.assertAlmostEqual(cost("claude-haiku-5-5", input_tokens=100_000), 0.01)
        self.assertAlmostEqual(cost("claude-haiku-5-5", input_tokens=200_000), 0.1)
        self.assertAlmostEqual(cost("claude-fable-5-2", cache_creation_input_tokens=million,
                                    cache_creation={"ephemeral_1h_input_tokens": 400_000}), 6 + 6.4)

    def test_model_names(self):
        for name, key in (("claude-opus-5-6", ("opus", 5, 6)), ("claude-opus-4-20250514", ("opus", 4, 0)),
                          ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", ("sonnet", 4, 5)),
                          ("claude-3-5-haiku-20241022", ("haiku", 3, 5)), ("claude-opus-5-6[1m]", ("opus", 5, 6)),
                          ("some-other-model", None), (None, None)):
            self.assertEqual(lf.model_key(name), key)

    def test_unknown_models_are_reported(self):
        healthy(self.logs)
        self.logs.chat("x", "some-other-model").work(3)
        self.logs.chat("x", "claude-opus-9-9").work(1)
        report = self.report()
        self.assertEqual((report["unpriced_messages"], report["guessed_prices"]), (3, ["Opus 9.9"]))

    def test_days_window(self):
        self.logs.chat("old", hours_ago=24 * 20).work(30)
        self.logs.chat("new", hours_ago=24).work(25)
        self.assertEqual(self.report(days=7)["messages"], 25)
        self.assertEqual(self.report(days=30)["messages"], 55)

    def test_worktree_counts_under_its_project(self):
        self.logs.chat("site").work(12)
        self.logs.chat("site/.claude/worktrees/fix-1").work(12)
        self.assertEqual([p["name"] for p in self.report()["tables"]["by_project"]], ["site"])

    def test_lookup_commands(self):
        for command, expected in (("ls -la", True), ("grep 'a|b' x | head", True), ("cd a && git log 2>&1", True),
                                  ("cat a > b", False), ("ls; rm x", False), ("find . -delete", False),
                                  ("cat $(make x)", False), ("npm test", False), ("cd x", False)):
            self.assertEqual(lf.is_lookup("Bash", {"command": command}), expected, command)


class BadInput(Base):
    def test_empty_and_missing_folder(self):
        done = self.run_tool()
        self.assertEqual(done.returncode, 0)
        self.assertIn("No Claude Code messages found", done.stdout)
        os.rmdir(self.logs.projects)
        self.assertEqual(self.run_tool().returncode, 0)
        self.assertEqual(json.loads(self.run_tool("--json").stdout)["messages"], 0)

    def test_broken_files_do_not_stop_it(self):
        healthy(self.logs)
        good = self.report()
        folder = Path(self.logs.projects) / "-work-broken"
        folder.mkdir()
        (folder / "a.jsonl").write_bytes(b'{"type":"user", cut off\n\x00\xff\xfe"usage"\n[1,"usage"]\n')
        (folder / "b.jsonl").write_bytes(b"")
        (folder / "c.jsonl").write_text('"usage"' + "[" * 200_000 + "\n")
        odd = [None, 5, "x", [], {"usage": 5}, {"usage": {"input_tokens": "9", "output_tokens": -4}, "id": "m"},
               {"usage": {"output_tokens": 1e300}, "id": ["a"]}, {"content": [None, {"type": "tool_result"}]},
               {"usage": {}, "id": "n", "model": 7, "content": [{"type": "tool_use", "id": 3}]}]
        with open(folder / "d.jsonl", "w") as handle:
            for message in odd:
                for kind in ("assistant", "user"):
                    for when in ("2026-13-99", None, 5, chat_time(self.logs)):
                        handle.write(json.dumps({"type": kind, "timestamp": when, "message": message, "usage": 1}) + "\n")
        bad = self.report()
        # 4 unreadable lines, 9 messages x 2 kinds x 3 bad dates, and 9 dated answers with no id, model or good usage
        self.assertEqual(bad["skipped"], {"broken lines": 4 + 54 + 9})
        self.assertEqual(bad["list_price_usd"], good["list_price_usd"])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs pipes")
    def test_links_and_pipes_are_skipped(self):
        healthy(self.logs)
        count = self.report()["messages"]
        outside = self.home / "outside"
        outside.mkdir()
        chat = self.logs.chat("notes-app")
        chat.work(5)
        os.rename(chat.path, outside / "real.jsonl")
        folder = Path(chat.path).parent
        os.symlink(outside / "real.jsonl", folder / "link.jsonl")
        os.symlink(outside, folder / "linked-folder")
        os.mkfifo(folder / "pipe.jsonl")
        started = time.time()
        report = self.report()
        self.assertLess(time.time() - started, 5)
        self.assertEqual(report["messages"], count)
        self.assertEqual(report["skipped"], {"links": 2, "not regular files": 1})
        for name in ("link.jsonl", "pipe.jsonl"):
            with self.assertRaises(OSError):
                lf.open_regular(str(folder / name))

    def test_huge_file_and_huge_line(self):
        self.logs.chat("ok").work(5)
        big = self.logs.chat("ok")
        big.work(1)
        with open(big.path, "a") as handle:
            handle.write('"usage"' + "x" * 5000 + "\n")
        big.work(1)
        self.addCleanup(setattr, lf, "MAX_LINE", lf.MAX_LINE)
        self.addCleanup(setattr, lf, "MAX_FILE", lf.MAX_FILE)
        lf.MAX_LINE = 2000
        report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (7, {"broken lines": 1}))
        lf.MAX_FILE = 6000
        report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (5, {"too big": 1}))

    def test_time_limit(self):
        healthy(self.logs)
        self.addCleanup(setattr, lf, "TIME_LIMIT", lf.TIME_LIMIT)
        lf.TIME_LIMIT = -1
        report = self.report()
        self.assertEqual(report["skipped"], {"not read in time": 12})
        self.assertIn("incomplete", lf.screen(report))


def chat_time(logs):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(logs.now - 3600))


class Privacy(Base):
    def test_nothing_private_is_printed(self):
        example(self.logs)
        for args in ((), ("--json",), ("--share",), ("--share", "--json"), ("--days", "30")):
            done = self.run_tool(*args)
            self.assertEqual(done.returncode, 0, done.stderr)
            text = done.stdout + done.stderr
            for word in ("SECRET", str(self.home), "/work", "example.com", "chat_0", "msg_0"):
                self.assertNotIn(word, text)
            shown = [n for n in ("online-shop", "research-agent", "notes-app") if n in text]
            self.assertEqual(bool(shown), "--share" not in args)

    def test_home_folder_name_is_hidden(self):
        home = "/Users/some-person"
        shown = lf.show_names([home, home + "/app", "/x/app", "/y/we\x1b[31mird"], home, False)
        self.assertEqual(list(shown.values()), ["(home folder)", "~/app", "x/app", "we??31mird"])

    def test_same_folder_name_is_told_apart(self):
        paths = ["/a/one/api/web", "/a/two/api/web", "/a/one/shop/web", "/a/solo"]
        self.assertEqual(list(lf.show_names(paths, "/Users/x", False).values()),
                         ["web", "two/../web", "shop/web", "solo"])
        paths = ["/a/x/web", "/a/y/web", "/b/x/web", "/b/y/web"]
        self.assertEqual(len(set(lf.show_names(paths, "/Users/x", False).values())), 4)

    def test_fits_an_80_wide_screen(self):
        example(self.logs)
        lines = self.run_tool().stdout.splitlines()
        self.assertLessEqual(max(map(len, lines)), 80)
        self.assertLessEqual(len(lines), 50)
        self.assertTrue(all(ord(c) < 128 for line in lines for c in line))

    def test_reads_only_and_stays_offline(self):
        example(self.logs)
        before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.home.rglob("*")}
        self.run_tool()
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.home.rglob("*")})
        source = (HERE.parent / "leak_finder.py").read_text()
        names = {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"_signal", "argparse", "bisect", "collections", "concurrent.futures", "datetime", "hashlib",
                                 "json", "multiprocessing", "os", "re", "signal", "stat", "sys", "textwrap", "time", "unicodedata"})
        self.assertIsNone(re.search(r"os\.(remove|unlink|rename|mkdir|system|popen)|(?<![.\w])open\(", source))


class Regressions(Base):
    """One test for each fault found when the tool was attacked."""
    def write(self, chat, *lines):
        with open(chat.path, "a", encoding="utf-8") as handle:
            handle.writelines((l if isinstance(l, str) else json.dumps(l)) + "\n" for l in lines)

    def answer_dated(self, date):
        return {"type": "assistant", "timestamp": date, "cwd": "/work/one", "message": {
            "id": self.logs.uid(), "model": "claude-opus-5-6", "usage": {"input_tokens": 1000}}}

    def names(self, *paths, home="/Users/me"):
        return list(lf.show_names(list(paths), home, False).values())

    def test_dates_in_the_future_are_broken_lines(self):
        chat = self.logs.chat("one")
        chat.work(30)
        self.write(chat, self.answer_dated("9999-12-31T23:59:59-12:00"), self.answer_dated("2099-01-01T00:00:00Z"))
        report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (30, {"broken lines": 2}))
        self.assertEqual(self.run_tool("--share").returncode, 0)

    def test_long_run_of_letters_does_not_hang(self):
        chat = self.logs.chat("one")
        chat.ask("a" * 200_000)
        chat.work(3)
        started = time.time()
        self.assertEqual(self.report()["prompts"], 1)
        self.assertLess(time.time() - started, 5)

    def test_prompts_with_the_same_long_start_are_different(self):
        def mark(text):
            return lf.prompt_of({"type": "user", "message": {"content": text}})[0]
        start = "SECRET-PROMPT follow the house rules and answer in plain words. " * 60
        for i, word in enumerate("cats rain bread ships music glass trees money sleep maps salt birds".split()):
            chat = self.logs.chat("book", hours_ago=20 - i / 6)
            chat.ask(start + "Now review the chapter about " + word)
            chat.work(3)
        self.assertEqual(self.report()["leaks"], [])
        self.assertEqual(len({mark(start + word) for word in ("cats", "rain", "defaced")}), 3)
        self.assertEqual(mark(start + "run 12, 0a1b2c3d4e"), mark(start + "run 7, ffffffff9"))
        for long in ("a" * 1_000_000, 'id="' * 250_000, "word 12 " * 125_000):
            started = time.process_time()
            mark(long)
            self.assertLess(time.process_time() - started, 1)

    def test_outputs_of_one_message_share_its_size(self):
        chat = self.logs.chat("one")
        chat.ask("SECRET-PROMPT read it")
        flat = {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        calls = [self.logs.uid("toolu") for _ in range(30)]
        for call in calls:
            message = {"id": self.logs.uid("msg"), "model": chat.model, "usage": dict(flat, input_tokens=3000, output_tokens=9),
                       "content": [{"type": "tool_use", "id": call, "name": "Read", "input": {"n": call}}]}
            chat.add("assistant", message=message)
        for call in calls:
            chat.ask([{"type": "tool_result", "tool_use_id": call, "content": "x" * 200_000}], step=0)
        chat.say(0, 9, **dict(flat, input_tokens=50_000))
        log = lf.read_log(chat.path, False, 0, time.time() + 9)
        self.assertAlmostEqual(sum(r[3] for r in log["results"]), 50_000 * 4e-6)
        self.assertAlmostEqual(self.shapes()["same_output_again"]["share"], 0.34, delta=0.01)

    def test_message_with_no_tokens_does_not_hide_a_repeated_output(self):
        def costs(empty):
            chat = self.logs.chat("one")
            for i in range(6):
                chat.say(26_000, 9, "Edit", {"n": i}, "x" * 100_000)
                if empty:
                    chat.say(0, 0, input_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0)
            chat.work(3)
            return [round(r[3], 9) for r in lf.read_log(chat.path, False, 0, time.time() + 9)["results"]]
        self.assertEqual(len(costs(False)), 6)
        self.assertEqual(costs(False), costs(True))

    def test_answering_a_question_counts_as_being_there(self):
        for failed in (False, True):
            chat = self.logs.chat("one", hours_ago=30)
            chat.ask("SECRET-PROMPT plan my trip")
            for i in range(30):
                chat.say(1500, 400, "AskUserQuestion", {"q": i}, step=1000)
                if failed:      # nobody answered, like in a script
                    record = chat.records[-1]
                    record["message"]["content"][0]["is_error"] = True
            if failed:
                Path(chat.path).write_text("".join(json.dumps(r) + "\n" for r in chat.records))
            alone = [m["alone"] for m in lf.read_log(chat.path, False, 0, time.time() + 9)["messages"]]
            self.assertEqual(any(alone), failed)

    def big_logs(self):
        for name in "abcdefgh":
            chat = self.logs.chat(name)
            chat.ask("y" * 9_000_000)
            chat.work(5)

    @unittest.skipIf(os.name == "nt", "needs process groups")
    def test_ctrl_c_shows_no_error_text(self):
        for name in "abcdefgh":
            chat = self.logs.chat(name)
            chat.ask([{"type": "text", "text": "y"}] * 300_000)
            Path(chat.path).write_bytes(Path(chat.path).read_bytes() * 8)
        for wait in (0, 0.05, 0.1, 0.2, 0.4, 0.8, 1.2):
            tool = subprocess.Popen([sys.executable, "-I", "-B", str(HERE.parent / "leak_finder.py")], text=True,
                                    env=dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home)), start_new_session=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
            self.assertEqual(tool.stderr.readline(), "Reading 8 log files ...\n")
            time.sleep(wait)
            os.killpg(tool.pid, signal.SIGINT)
            started = time.time()
            out, err = tool.communicate(timeout=60)
            self.assertLess(time.time() - started, 5)
            self.assertEqual((out, err), ("", "\nStopped.\n"))

    def test_logs_of_a_dead_worker_are_read_again(self):
        self.big_logs()

        class DeadPool:
            def __init__(self, *_):
                pass

            def submit(self, *_):
                future = concurrent.futures.Future()
                future.set_exception(concurrent.futures.process.BrokenProcessPool())
                return future

            def shutdown(self):
                pass
        with mock.patch.object(lf.concurrent.futures, "ProcessPoolExecutor", DeadPool):
            report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (40, {}))

    def test_logs_found_but_not_read_are_not_called_missing(self):
        self.logs.chat("one").work(3)
        with mock.patch.object(lf, "read_log", side_effect=MemoryError()):
            self.assertEqual(self.report()["answer"], "Logs were found, but none could be read.")
            with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home)), mock.patch.object(sys, "argv", ["x"]), \
                    mock.patch("sys.stdout", io.StringIO()) as out:
                lf.main()
        self.assertEqual(out.getvalue(), "\nLogs were found, but none could be read.\nSkipped: 1 unreadable.\n")

    def test_projects_inside_a_folder_named_users_or_home_keep_their_name(self):
        self.assertEqual(self.names("/work/users/api", "/srv/home/shop", "/work/home"), ["api", "shop", "home"])
        for start in ("", "C:", "/c", "/mnt/c", "/Volumes/Old Mac", "\\\\wsl.localhost\\Ubuntu", "\\\\?\\C:"):
            for folder in ("/Users/janedoe", "\\home\\janedoe"):
                self.assertEqual(self.names(start + folder, start + folder + "/app"), ["(home folder)", "app"])

    def test_clock_is_checked_before_every_very_long_line(self):
        chat = self.logs.chat("one")
        for _ in range(4):
            chat.ask("y" * 2_000_000)
        clock = iter([0, 0, 0, 100])        # latest date, line 1, line 2, then too late
        with mock.patch.object(lf.time, "time", lambda: next(clock)):
            self.assertEqual(lf.read_log(chat.path, False, 0, 45), {"late": True})

    def test_no_share_is_over_100_percent(self):
        chat = self.logs.chat("one")
        chat.ask("SECRET-PROMPT read it")
        small = {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "input_tokens": 1000}
        for i in range(30):
            chat.say(0, 100, "Read" if i < 4 else "Edit", {"n": i}, "x" * 3_000_000 if i < 4 else "ok %d" % i, **small)
        report = self.report()
        self.assertTrue(all(l["share"] <= 1 for l in report["leaks"]))
        sizes = [r[2] for r in lf.read_log(chat.path, False, 0, time.time() + 9)["results"]]
        self.assertEqual(sizes, [1000] * 4)
        with mock.patch.object(lf, "carry_cost", lambda results, _: [(r[0], r[1], r[2], 1e6, r[4]) for r in results]):
            self.assertEqual(self.report()["leaks"][0]["share"], 1)
            self.assertIn("100% went on loading", lf.screen(self.report()))

    def test_cut_off_and_damaged_lines_are_counted(self):
        chat = self.logs.chat("one")
        chat.work(30)
        no_id = self.answer_dated(chat_time(self.logs))
        no_id["message"].pop("id")
        self.write(chat, *['{"type":"assistant","mess'] * 5, "random \x00 words", self.answer_dated("bad date"), no_id,
                   '{"type":"assistant","message":{"id":{}}', "", '{"type":"summary","note":"assistant"}')
        report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (30, {"broken lines": 9}))

    def test_picture_only_prompt_counts_as_a_person(self):
        for kind in ("image", "document"):
            chat = self.logs.chat("one", hours_ago=20)
            chat.ask("SECRET-PROMPT start with words")
            chat.clock += 5 * 3600
            for i in range(30):
                chat.ask([{"type": kind, "source": {}}])
                chat.say(1500, 400, "Edit", {"n": self.logs.n})
        report = self.report()
        self.assertEqual((report["prompts"], report["leaks"]), (62, []))
        self.assertIsNone(lf.prompt_of({"type": "user", "isMeta": True, "message": {"content": [{"type": "image"}]}}))
        self.assertIsNone(lf.prompt_of({"type": "user", "message": {"content": []}}))

    def test_odd_date_types_lose_one_line_not_the_file(self):
        chat = self.logs.chat("one")
        chat.work(30)
        self.write(chat, *[self.answer_dated(d) for d in ({"a": 1}, [1], 5, None, True)])
        report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (30, {"broken lines": 5}))

    def test_advice(self):
        source = (HERE.parent / "leak_finder.py").read_text(encoding="utf-8")
        self.assertIn("start a new chat and type /model sonnet there", source)
        self.assertNotIn("Use /model sonnet", source)
        chat = self.logs.chat("one")
        chat.ask("SECRET-PROMPT go")
        for _ in range(30):
            chat.say(1500, 400, "Edit", {"n": self.logs.n}, step=1200)
        self.assertIn("If you did not mean it to run", self.shapes()["left_running"]["fix"])

    def test_many_folders_with_the_same_name_are_quick(self):
        started = time.time()
        shown = self.names(*["/w/%d/x/y/app" % i for i in range(3000)], *["/w/%s/app" % ("L" * 90 + str(i)) for i in range(3000)])
        self.assertLess(time.time() - started, 5)
        self.assertEqual((len(set(shown)), shown[7]), (6000, "7/../app"))

    def test_planted_module_does_not_run(self):
        folder = self.home / "tool"
        folder.mkdir()
        (folder / "leak_finder.py").write_bytes((HERE.parent / "leak_finder.py").read_bytes())
        (folder / "json.py").write_text("print('PLANTED RAN')")
        readme = (HERE.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn("    python3 -I leak_finder.py\n", readme)
        self.assertIn("`python -I leak_finder.py`", readme)
        done = subprocess.run([sys.executable, "-I", "leak_finder.py"], cwd=str(folder), stdout=subprocess.PIPE,
                              env=dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home)), stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, 0)
        self.assertNotIn(b"PLANTED", done.stdout)

    def test_account_name_is_hidden(self):
        self.assertEqual(self.names("/Users/janedoe"), ["(home folder)"])
        self.assertEqual(self.names("/USERS/ME", "/users/Me/app"), ["(home folder)", "app"])
        self.assertEqual(self.names("c:\\Users\\JaneDoe\\app", "D:\\x\\app", home="C:\\Users\\janedoe"), ["~/app", "x/app"])
        for path in ("/home/janedoe", "/mnt/c/Users/janedoe", "/Volumes/Old/Users/janedoe", "C:\\Users\\janedoe",
                     "-Users-janedoe-clients-acme", "C--Users-janedoe-app", "/x/-Users-janedoe-app"):
            for shown in self.names(path, path + "/app", "/x/app"):
                self.assertNotIn("janedoe", shown)
        def coded(folder, home):
            with mock.patch.dict(os.environ, HOME=home, USERPROFILE=home):
                files = [{"folder": ("r", folder), "helper": False, "mtime": 0, "log": {"cwds": []}}]
                paths, home = lf.name_projects(files)
                return self.names(*paths.values(), home=home)
        self.assertEqual(coded("-Users-jane-shop", "/Users/jane"), ["shop"])
        self.assertEqual(coded("-Users-jane", "/users/Jane"), ["(home folder)"])
        self.assertEqual(coded("-Users-janedoe-shop", "/Users/jane"), ["(name hidden)"])
        self.assertEqual(coded("-work-shop", "/Users/jane"), ["work-shop"])

    def test_long_names_are_cut_and_marks_are_kept(self):
        shown = self.names("/w/" + "L" * 5400, "/w/" + "L" * 5401, "/w/हिन्दी")
        self.assertEqual(shown[:2], ["L" * 57 + "...", "L" * 57 + "... (2)"])
        self.assertEqual(shown[2], "हिन्दी")

    def test_one_huge_number_is_ignored(self):
        self.assertEqual([lf.number(n) for n in (9_999_999_999, 10_000_000, 9_999_999)], [0, 0, 9_999_999])

    def test_very_long_number_is_a_broken_line(self):
        chat = self.logs.chat("one")
        chat.work(30)
        self.write(chat, '{"usage":' + "9" * 2_000_000 + "}")
        started = time.time()
        report = self.report()
        self.assertLess(time.time() - started, 5)
        self.assertEqual((report["messages"], report["skipped"]), (30, {"broken lines": 1}))

    def test_config_folder_with_a_comma(self):
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home / "a,b")):
            (self.home / "a,b" / "projects").mkdir(parents=True)
            self.assertEqual(lf.log_folders(), [os.path.realpath(self.home / "a,b" / "projects")])
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR="%s, %s" % (self.home, self.home / "c")):
            (self.home / "c" / "projects").mkdir(parents=True)
            self.assertEqual(len(lf.log_folders()), 2)

    def test_windows_junctions_are_skipped(self):
        self.logs.chat("one").work(3)
        self.logs.chat("junction").work(3)
        real = os.lstat

        def lstat(path, **more):
            info = real(path, **more)
            if str(path).endswith("junction"):
                return mock.Mock(st_mode=info.st_mode, st_reparse_tag=0xA0000003)
            return info
        with mock.patch.object(lf.os, "lstat", lstat):
            report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (3, {"links": 1}))

    def test_linked_projects_folder_is_read(self):
        self.logs.chat("one").work(3)
        os.rename(self.logs.projects, self.home / "real")
        os.symlink(self.home / "real", self.logs.projects)
        self.assertEqual(json.loads(self.run_tool("--json").stdout)["messages"], 3)

    def test_several_cores(self):
        for name in "abcdef":
            chat = self.logs.chat(name)
            chat.ask("y" * 9_000_000)
            chat.work(5)
        done = self.run_tool("--json")
        self.assertEqual((json.loads(done.stdout)["messages"], json.loads(done.stdout)["skipped"]), (30, {}))
        self.assertEqual(done.stderr, "Reading 6 log files ...\n")

    def test_unexpected_error_is_one_plain_sentence(self):
        for error in (RuntimeError("/Users/janedoe/x"), MemoryError(), RecursionError()):
            with mock.patch.object(lf, "main", side_effect=error), mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(lf.run(), 1)
                self.assertEqual(err.getvalue(), "Sorry, something went wrong, so there is no report. "
                                                 "Your logs were not changed.\n")

    def test_report_survives_one_log_that_breaks_the_sums(self):
        healthy(self.logs)
        good = self.report()["messages"]
        self.logs.chat("odd").work(3)
        real = lf.read_log

        def read_log(path, *more):
            log = real(path, *more)
            if "-odd" in path:
                log["messages"][1]["when"] = None
            return log
        with mock.patch.object(lf, "read_log", read_log), mock.patch("sys.stderr", io.StringIO()) as err:
            report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (good, {"unreadable": 1}))
        self.assertIn("Something in 1 log was not as expected, so it was left out.", err.getvalue())

    def answer(self, model="claude-opus-5-6", key=None, **usage):
        record = self.answer_dated(chat_time(self.logs))
        record["message"].update(id=key or self.logs.uid(), model=model, usage=usage or {"input_tokens": 100_000})
        return record

    def totals(self, **options):
        report = self.report(**options)
        return report["messages"], report["list_price_usd"], report["skipped"]

    def load_same_output(self, project, model, times=4):
        for i in range(times):
            chat = self.logs.chat(project, model, hours_ago=9 - i)
            chat.ask("SECRET-PROMPT read " + "abcdefgh"[i] * 40)
            chat.say(500, 100, "Read", {"file_path": "/f"}, result="LINE " * 8000)
            chat.work(3)

    def test_repeated_output_of_another_model_does_not_crash(self):
        self.load_same_output("local", "some-other-model")
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.load_same_output("shop", "claude-opus-5-6", 7)
        self.assertIn("1 output came back", self.shapes()["same_output_again"]["how"])

    def test_repeated_output_whose_answers_are_too_old_does_not_drop_the_log(self):
        healthy(self.logs)
        chat = self.logs.chat("edge", hours_ago=24 * 9)
        for _ in range(4):
            chat.say(500, 100, "Read", {"n": 1}, result="LINE " * 8000)
        for record in chat.records:
            if record["type"] == "user":
                record["timestamp"] = chat_time(self.logs)
        Path(chat.path).write_text("".join(json.dumps(r) + "\n" for r in chat.records))
        self.assertEqual((self.report()["messages"], self.report()["skipped"]), (192, {}))

    def test_damaged_or_missing_token_numbers_are_broken_lines(self):
        chat = self.logs.chat("one")
        good = {"input_tokens": 100_000}
        self.write(chat, *[self.answer(**good, output_tokens=None) for _ in range(30)])
        bad = ["400", -5, 1e300, True, [400], {"n": 4}, 99_999_999_999, float("nan"), float("inf")]
        self.write(chat, *[self.answer(**good, output_tokens=value) for value in bad],
                   self.answer(output_tokens=None), self.answer(**good, cache_creation={"ephemeral_1h_input_tokens": "9"}))
        empty = self.answer()
        empty["message"]["usage"] = {}
        self.write(chat, empty)
        self.assertEqual(self.totals(), (30, 12.0, {"broken lines": len(bad) + 3}))

    def test_cache_split_is_used_when_its_total_is_missing(self):
        split = {"ephemeral_1h_input_tokens": 100_000, "ephemeral_5m_input_tokens": 100_000}
        self.write(self.logs.chat("one"), *[self.answer(input_tokens=0, cache_creation=split) for _ in range(20)])
        self.assertEqual(self.totals(), (20, 26.0, {}))

    def test_first_streamed_copy_can_be_incomplete(self):
        chat = self.logs.chat("one")
        for i in range(20):
            for model in (None, {"x": 1}, " ", "claude-opus-5-6"):
                self.write(chat, self.answer(model, "a%d" % i))
            for speed, place in ((None, None), ("fast", "us")):
                self.write(chat, self.answer(key="b%d" % i, input_tokens=100_000, speed=speed, inference_geo=place))
        report = self.report()
        self.assertEqual((report["messages"], report["unpriced_messages"], report["list_price_usd"], report["skipped"]),
                         (40, 0, 20 * 0.4 + 20 * 0.88, {"broken lines": 60}))

    def test_more_spellings_of_model_names(self):
        for name, key in (("Claude-Opus-5-6", ("opus", 5, 6)), ("claude-5-1-fable", ("fable", 5, 1)),
                          ("claude-5-mythos", ("mythos", 5, 0))):
            self.assertEqual(lf.model_key(name), key)

    def test_only_other_models_is_said(self):
        self.logs.chat("one", "some-other-model").work(30)
        shown = self.run_tool().stdout
        self.assertIn("Left out: 30 messages from models that are not Claude.", shown)
        self.assertNotIn("No Claude Code messages", shown)

    def test_dates_mean_the_same_on_every_python(self):
        start = lf.timestamp("2026-12-01T10:00:00Z")
        self.assertEqual(start, 1796119200)
        for text in ("2026-12-01T20:00:00.000000000+10:00", "2026-12-01T00:00:00.0-10:00", "2026-12-01T00:00:00-1000",
                     "2026-12-01T00:00:00 -10", "2026-12-01t10:00:00z", "2026-12-01 10:00:00"):
            self.assertEqual(lf.timestamp(text), start, text)
        self.assertEqual(lf.timestamp("2026-12-01T10:00:00.123456789Z"), start + 0.123456)
        for text in ("2026-12-01T10:00:00Zjunk", "2026-12-01T10:00:00+99:99", "2026-12-01T10:00:00+1", "2026-12-01T10:00:00\0",
                     "2026-12-01T10:00:61Z", "2026-02-30T10:00:00Z", "2026-12-01", "", None):
            self.assertIsNone(lf.timestamp(text), text)

    def test_prompt_after_a_reminder_is_counted(self):
        note = "<system-reminder>today is Monday</system-reminder>"

        def prompt(content):
            return lf.prompt_of({"type": "user", "message": {"content": content}})
        words = "SECRET-PROMPT please fix the page of my shop today"
        for content in (note + "\n" + words, [{"text": note}, {"text": words}], [{"text": note + words}],
                        [{"text": "<system-reminder>cut"}, {"text": words}]):
            self.assertEqual(prompt(content), prompt(words))
        self.assertEqual(prompt([{"text": note}, {"type": "image"}]), (None, True))
        for content in (note, note + note, [{"text": note}, {"text": note}], note + "<task-notification>x", "<system-reminder>cut"):
            self.assertIsNone(prompt(content))
        started = time.process_time()
        prompt("<system-reminder>" * 200_000)
        prompt(note * 50_000 + "<system-reminder>")
        self.assertLess(time.process_time() - started, 1)

    def test_copied_prompts_without_an_id_count_once(self):
        chat = self.logs.chat("one")
        for letter in "abcdefghijkl":
            chat.ask("SECRET-PROMPT " + letter * 50)
        text = "".join(json.dumps({k: v for k, v in r.items() if k != "uuid"}) + "\n" for r in chat.records)
        for name in (chat.path, str(Path(chat.path).with_name("copy.jsonl"))):
            Path(name).write_text(text)
        self.assertEqual(self.report()["prompts"], 12)

    def test_copy_that_stopped_mid_answer_does_not_hide_the_final_numbers(self):
        chat = self.logs.chat("one")
        self.write(chat, *[self.answer(key="m%d" % i, output_tokens=100_000) for i in range(20)])
        stopped = Path(chat.path).with_name("stopped.jsonl")
        stopped.write_text(Path(chat.path).read_text().replace("100000", "1"))
        for age in (9000, 1):       # the stopped copy is older, then newer
            os.utime(stopped, (self.logs.now - age,) * 2)
            os.utime(chat.path, (self.logs.now - 100,) * 2)
            self.assertEqual(self.totals(), (20, 40.0, {}))

    def test_forked_chat_stays_with_the_project_it_began_in(self):
        chat = self.logs.chat("shop")
        chat.work(20)
        other = self.logs.chat("other")
        other.work(1)
        Path(other.path).write_text(Path(chat.path).read_text() + Path(other.path).read_text())
        chat.work(5)                # the first chat went on, so its file is the newer one
        os.utime(other.path, (self.logs.now - 9000,) * 2)
        rows = self.report()["tables"]["by_project"]
        self.assertEqual({p["name"]: p["messages"] for p in rows}, {"shop": 25, "other": 1})

    def test_subagents_without_their_main_log_are_not_called_one_job(self):
        healthy(self.logs)
        chat = self.logs.chat("notes-app", hours_ago=9)
        for i in range(5):
            chat.clock = self.logs.now - (9 - i) * 3600
            chat.ask("SECRET-PROMPT job " + "abcde"[i] * 40)
            for _ in range(4):
                self.logs.chat("notes-app", hours_ago=8.8 - i, parent=chat).work(3)
        self.assertNotIn("many_helpers", self.shapes())
        os.remove(chat.path)
        self.assertNotIn("many_helpers", self.shapes())

    def test_subagent_lines_inside_a_main_log_do_not_change_its_costs(self):
        found = []
        for mixed in (False, True):
            chat = self.logs.chat("mixed-%s" % mixed)
            for i in range(40):
                chat.say(5000, 200, "Read" if i < 4 else "Edit", {"n": i}, "LINE " * 7000 if i < 4 else None)
                if mixed:
                    self.write(chat, dict(self.answer(input_tokens=2000), isSidechain=True))
            log = lf.read_log(chat.path, False, 0, time.time() + 9)
            found.append(([m["old"] for m in log["messages"] if not m["helper"]], [r[2:] for r in log["results"]]))
        self.assertGreater(sum(found[0][0]), 0)
        self.assertEqual(found[0], found[1])

    def test_same_step_very_many_times_is_quick(self):
        chat = self.logs.chat("one")
        lines, when = [], chat_time(self.logs)
        for i in range(30_000):
            call = {"type": "tool_use", "id": "t%d" % i, "name": "Bash", "input": {}}
            answer = self.answer()
            answer["message"]["content"] = [call]
            lines += [answer, {"type": "user", "timestamp": when, "message": {
                "content": [{"type": "tool_result", "tool_use_id": "t%d" % i, "content": "x"}]}}]
        self.write(chat, *lines)
        started = time.process_time()
        log = lf.read_log(chat.path, False, 0, time.time() + 60)
        self.assertLess(time.process_time() - started, 3)
        self.assertEqual(sum(m["stuck"] for m in log["messages"]), 29_999)

    def test_mark_at_the_start_of_a_file(self):
        chat = self.logs.chat("one")
        chat.work(3)
        Path(chat.path).write_bytes(b"\xef\xbb\xbf" + Path(chat.path).read_bytes())
        self.assertEqual((self.report()["messages"], self.report()["skipped"]), (3, {}))

    def test_folder_with_an_emoji_keeps_its_name(self):
        files = [{"folder": ("r", "-work---app"), "helper": False, "mtime": 0,
                  "log": {"cwds": ["/work/\U0001F600app/sub", "/work/\U0001F600app"]}}]
        self.assertEqual(list(lf.name_projects(files)[0].values()), ["/work/\U0001F600app"])

    def test_empty_part_in_the_config_folder_list(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.home)         # this folder has its own "projects"
        (self.home / "real" / "projects").mkdir(parents=True)
        for value in ("%s,", ",%s", "%s, "):
            with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=value % (self.home / "real")):
                self.assertEqual(lf.log_folders(), [os.path.realpath(self.home / "real" / "projects")])

    def test_wrong_file_date_does_not_hide_a_log(self):
        self.logs.chat("new").work(5)
        self.logs.chat("old", hours_ago=24 * 20).work(5)
        for path in Path(self.logs.projects).rglob("*.jsonl"):
            os.utime(path, (0, 0))
        files, _ = lf.find_logs([self.logs.projects], self.logs.now - 7 * 86400)
        self.assertEqual([f["folder"][1] for f in files], ["-work-new"])
        self.assertEqual(self.report()["messages"], 5)

    def test_account_name_of_another_computer_is_never_shown(self):
        homes = ["/Users/janedoe", "/home/janedoe", "/var/home/janedoe", "/System/Volumes/Data/Users/janedoe",
                 "/Volumes/Old Mac/System/Volumes/Data/Users/janedoe", "//home//janedoe"]
        for home in homes:
            for own in ("/Users/me", "/home", "/"):
                for shown in self.names(home, home + "/app", "/x/app", home=own):
                    self.assertNotIn("janedoe", shown, (home, own))
        self.assertEqual(self.names("/var/www/home/shop", "/system/users/api"), ["shop", "api"])
        folders = [lf.coded(home) for home in homes] + ["--wsl-localhost-Ubuntu-home-janedoe"]
        for i, home in enumerate(homes):
            chat = self.logs.chat("one%d" % i)
            chat.cwd = home + "/app" * (i % 2)
            chat.work(5)
        for i, name in enumerate(folders):          # logs that do not say their folder
            chat = self.logs.chat("two%d" % i)
            chat.cwd = None
            chat.work(5)
            os.rename(Path(chat.path).parent, Path(self.logs.projects) / (name + "-shop"))
        unreadable = self.logs.chat("three")
        unreadable.work(1)
        os.chmod(unreadable.path, 0)
        os.rename(Path(unreadable.path).parent, Path(self.logs.projects) / "-var-home-janedoe")
        for args in ((), ("--json",), ("--share",), ("--share", "--json")):
            done = self.run_tool(*args)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn("janedoe", (done.stdout + done.stderr).lower(), args)
        with mock.patch.object(lf, "build", side_effect=OSError("/var/home/janedoe")), mock.patch.object(sys, "argv", ["x"]), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(lf.run(), 1)
        self.assertNotIn("janedoe", err.getvalue())

    def test_checking_old_logs_counts_into_the_time_limit(self):
        self.logs.chat("new").work(25)
        for i in range(10):
            chat = self.logs.chat("old", hours_ago=24 * 20)
            chat.work(1)
            os.utime(chat.path, (0, 0))
        real, passed = time.time, [0]

        def slow(_path, _size):
            passed[0] += lf.TIME_LIMIT / 10
            return 0
        with mock.patch.object(lf, "last_date", slow), mock.patch("time.time", lambda: real() + passed[0]):
            report = self.report()
        # Old logs get a third of the time: 4 were checked, 6 were not, and the new log was still read.
        self.assertEqual((report["messages"], report["skipped"]), (25, {"not read in time": 6}))
        self.assertIn("Skipped: 6 not read in time.", lf.screen(report))

    def test_line_over_16_mb_is_skipped_and_counted(self):
        chat = self.logs.chat("one")
        chat.work(3)
        for size in (15, 17):
            record = self.answer()
            record["message"]["content"] = [{"type": "text", "text": "x" * (size * 1024 ** 2)}]
            self.write(chat, record)
        chat.work(3)
        report = self.report()
        self.assertEqual((report["messages"], report["skipped"]), (7, {"broken lines": 1}))
        self.assertIn("over 16 MB", (HERE.parent / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
