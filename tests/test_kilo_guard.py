"""Проверки плагина rxops-guard для Kilo Code: python3 -m unittest tests.test_kilo_guard

Плагин загружается настоящим node, хуки вызываются так, как их вызывает Kilo
(tool.execute.before и after, chat.params, experimental.chat.system.transform).
Нужны node 22+ и python3. Без node тесты пропускаются.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "kilo", "plugin", "rxops-guard.js")
HARNESS = os.path.join(ROOT, "tests", "kilo_guard_harness.mjs")
MASKER = os.path.join(ROOT, "skills", "rx-incident", "scripts", "mask_secrets.py")
MASK = "‹скрыто›"
GUARDED = "Вывод скрыт: маскировщик не сработал"
NOTE = "[rxops-guard] Скрыто значений:"


def node_major():
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, timeout=20).stdout.decode()
        return int(out.strip().lstrip("v").split(".")[0])
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


@unittest.skipUnless(node_major() and node_major() >= 22, "нужен node 22+")
class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rxops-guard-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.work = os.path.join(self.tmp, "work")
        os.mkdir(self.work)
        self.sid = "ses_test"
        self.n = 0
        # Образцы собираются из частей, чтобы в файле не было строк, похожих на настоящие секреты.
        self.secret = "S3cr" + "3t!x"
        self.line = "Host=db;Username=rx;Pass" + "word=" + self.secret + "\n"

    # ---------- вызов плагина ----------

    def run_steps(self, steps, env=None):
        scenario = os.path.join(self.tmp, "scenario-%d.json" % self.n)
        self.n += 1
        with open(scenario, "w", encoding="utf-8") as f:
            json.dump({"steps": steps}, f, ensure_ascii=False)
        e = dict((k, v) for k, v in os.environ.items() if not k.startswith("RXOPS_"))
        e["RXOPS_STATE_DIR"] = self.state
        # В репозитории плагин лежит не рядом со skills/, путь задаём явно.
        e["RXOPS_MASK_SECRETS"] = MASKER
        e.update(env or {})
        started = time.time()
        p = subprocess.run(["node", HARNESS, PLUGIN, self.work, scenario],
                           capture_output=True, env=e, timeout=180)
        if p.returncode != 0:
            self.fail(p.stderr.decode("utf-8", "replace"))
        res = json.loads(p.stdout.decode("utf-8"))
        res["seconds"] = time.time() - started
        return res

    def records(self, res):
        text = res.get("journal")
        return [json.loads(line) for line in text.splitlines() if line.strip()] if text else []

    # ---------- шаги ----------

    def as_rxops(self, agent="rxops", sid=None):
        return {"hook": "chat.params", "input": {"sessionID": sid or self.sid, "agent": agent}}

    def before(self, tool, call, args):
        return {"hook": "tool.execute.before",
                "input": {"tool": tool, "sessionID": self.sid, "callID": call},
                "output": {"args": args}}

    def after(self, tool, call, args, output, metadata=None, sid=None):
        return {"hook": "tool.execute.after",
                "input": {"tool": tool, "sessionID": sid or self.sid, "callID": call, "args": args},
                "output": {"title": "t", "output": output, "metadata": metadata or {}}}

    def bash(self, call, command, output, metadata=None):
        args = {"command": command, "workdir": "/srv/rx"}
        return [self.before("bash", call, args),
                self.after("bash", call, args, output, metadata if metadata is not None else {"exit": 0})]

    def stub(self, body):
        """Маскировщик-заглушка вместо настоящего."""
        path = os.path.join(self.tmp, "stub-%d.py" % self.n)
        with open(path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(body))
        return {"RXOPS_MASK_SECRETS": path}

    # ---------- маскировка ----------

    def assert_masked(self, text):
        self.assertNotIn(self.secret, text, text)
        self.assertIn(MASK, text, text)

    def test_bash_output_masked_and_noted(self):
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", " ok\n" + self.line + "done\n")
        out = self.run_steps(steps)["steps"][-1]["output"]
        self.assert_masked(out["output"])
        self.assertIn("Host=db;Username=rx;", out["output"])
        self.assertIn(" ok\n", out["output"])
        self.assertIn("done\n", out["output"])
        self.assertIn(NOTE + " 1", out["output"])
        self.assertIn("не пытайтесь получить их другим способом", out["output"])
        self.assertEqual(out["title"], "t")

    def test_read_and_grep_masked(self):
        read_args = {"filePath": "/srv/rx/config.yml"}
        grep_args = {"pattern": "password", "path": "/srv/rx"}
        steps = [self.as_rxops(),
                 self.before("read", "r1", read_args),
                 self.after("read", "r1", read_args, self.line),
                 self.before("grep", "g1", grep_args),
                 self.after("grep", "g1", grep_args, "config.yml:3:" + self.line)]
        res = self.run_steps(steps)
        self.assert_masked(res["steps"][2]["output"]["output"])
        self.assert_masked(res["steps"][4]["output"]["output"])
        self.assertIn("config.yml:3:", res["steps"][4]["output"]["output"])

    def test_clean_output_is_byte_identical(self):
        text = "статус: healthy\nпроверок: 12, ошибок: 0\n"
        steps = [self.as_rxops()] + self.bash("c1", "./do.sh all check", text)
        out = self.run_steps(steps)["steps"][-1]["output"]
        self.assertEqual(out["output"], text)
        self.assertNotIn("rxops-guard", out["output"])

    def test_other_agent_untouched(self):
        steps = [self.as_rxops(agent="build"),
                 self.before("read", "r1", {"filePath": "/x.yml"}),
                 self.after("read", "r1", {"filePath": "/x.yml"}, self.line)]
        res = self.run_steps(steps)
        self.assertEqual(res["steps"][2]["output"]["output"], self.line)
        self.assertIsNone(res["journal"])

    def test_session_without_signals_untouched(self):
        steps = [self.before("read", "r1", {"filePath": "/x.yml"}),
                 self.after("read", "r1", {"filePath": "/x.yml"}, self.line)]
        res = self.run_steps(steps)
        self.assertEqual(res["steps"][1]["output"]["output"], self.line)
        self.assertIsNone(res["journal"])

    def test_marker_in_system_prompt_scopes_session(self):
        steps = [{"hook": "experimental.chat.system.transform",
                  "input": {"sessionID": self.sid},
                  "output": {"system": ["общий промпт", "<!-- rxops:agent:v1 -->\n# rxops"]}},
                 self.before("read", "r1", {"filePath": "/x.yml"}),
                 self.after("read", "r1", {"filePath": "/x.yml"}, self.line)]
        res = self.run_steps(steps)
        self.assert_masked(res["steps"][2]["output"]["output"])
        self.assertEqual(res["steps"][0]["output"]["system"][0], "общий промпт")

    def test_marker_in_another_session_does_not_apply(self):
        steps = [{"hook": "experimental.chat.system.transform",
                  "input": {"sessionID": "ses_other"},
                  "output": {"system": ["<!-- rxops:agent:v1 -->"]}},
                 self.after("read", "r1", {"filePath": "/x.yml"}, self.line)]
        self.assertEqual(self.run_steps(steps)["steps"][1]["output"]["output"], self.line)

    def test_chat_message_scopes_session(self):
        steps = [{"hook": "chat.message", "input": {"sessionID": self.sid, "agent": "rxops"}},
                 self.after("read", "r1", {"filePath": "/x.yml"}, self.line)]
        self.assert_masked(self.run_steps(steps)["steps"][1]["output"]["output"])

    def test_tools_outside_scope_untouched(self):
        steps = [self.as_rxops(),
                 self.before("edit", "e1", {"filePath": "/x.yml"}),
                 self.after("edit", "e1", {"filePath": "/x.yml"}, self.line),
                 self.after("glob", "l1", {}, "/x\n/y\n"),
                 self.after("webfetch", "w1", {}, self.line)]
        res = self.run_steps(steps)
        self.assertEqual(res["steps"][2]["output"]["output"], self.line)
        self.assertEqual(res["steps"][3]["output"]["output"], "/x\n/y\n")
        self.assertEqual(res["steps"][4]["output"]["output"], self.line)
        self.assertEqual(self.records(res), [])

    # ---------- fail closed ----------

    def test_title_and_metadata_masked_paths_kept(self):
        # Kilo кладёт исходное содержимое файла ещё в metadata.preview и metadata.display.text
        args = {"filePath": "/srv/rx/config.yml"}
        state = {"title": "PGPASSWORD=hunter2 psql", "output": "ok\n",
                 "metadata": {"preview": self.line, "truncated": False,
                              "display": {"type": "file", "path": "/srv/rx/config.yml", "text": self.line, "lineStart": 1},
                              "approval": {"source": "rule", "rule": {"permission": "read", "pattern": "*", "action": "allow"}}}}
        steps = [self.as_rxops(), self.before("read", "r1", args), self.after("read", "r1", args, "ok\n"), ]
        steps[2]["output"] = state
        res = self.run_steps(steps)
        out = res["steps"][2]["output"]
        dumped = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(self.secret, dumped, dumped)
        self.assertNotIn("hunter2", dumped, dumped)
        self.assertIn(MASK, out["title"])
        self.assertTrue(out["title"].startswith("PGPASSWORD=" + MASK + " psql"), out["title"])
        self.assertIn(MASK, out["metadata"]["preview"])
        self.assertIn(MASK, out["metadata"]["display"]["text"])
        self.assertEqual(out["metadata"]["display"]["path"], "/srv/rx/config.yml")
        self.assertEqual(out["metadata"]["display"]["type"], "file")
        self.assertEqual(out["metadata"]["display"]["lineStart"], 1)
        self.assertEqual(out["metadata"]["approval"]["rule"]["action"], "allow")
        self.assertEqual(out["output"], "ok\n")
        self.assertEqual(self.records(res)[0]["masked"], 3)

    def test_metadata_hidden_when_packet_is_broken(self):
        # Маскировщик вернул текст, но разделитель пакета пропал: строки title и metadata скрываются целиком
        env = self.stub("import sys\n"
                        "data = sys.stdin.buffer.read().replace(b'\\\\x00', b'')\n"
                        "sys.stdout.buffer.write(data)\n")
        args = {"filePath": "/srv/rx/config.yml"}
        state = {"title": "t", "output": "ok\n",
                 "metadata": {"preview": self.line, "display": {"type": "file", "path": "/x", "text": self.line}}}
        steps = [self.as_rxops(), self.before("read", "r1", args), self.after("read", "r1", args, "ok\n")]
        steps[2]["output"] = state
        res = self.run_steps(steps, env)
        out = res["steps"][2]["output"]
        self.assertEqual(out["output"], "ok\n")
        self.assertEqual(out["metadata"]["preview"], MASK)
        self.assertEqual(out["metadata"]["display"]["text"], MASK)
        self.assertEqual(out["metadata"]["display"]["path"], "/x")
        self.assertEqual(out["title"], MASK)
        self.assertEqual(self.records(res)[0]["guard"], "failed")

    def test_title_and_metadata_hidden_when_masker_fails(self):
        env = self.stub("import sys\nsys.exit(3)\n")
        state = {"title": self.secret, "output": self.line, "metadata": {"preview": self.line}}
        steps = [self.as_rxops(), self.before("read", "r1", {"filePath": "/x.yml"}), self.after("read", "r1", {"filePath": "/x.yml"}, self.line)]
        steps[2]["output"] = state
        res = self.run_steps(steps, env)
        out = res["steps"][2]["output"]
        self.assertIn(GUARDED, out["output"])
        self.assertEqual(out["title"], MASK)
        self.assertEqual(out["metadata"]["preview"], MASK)
        self.assertEqual(self.records(res)[0]["guard"], "failed")

    def test_missing_masker_blocks_tool(self):
        steps = [self.as_rxops(), self.before("bash", "c1", {"command": "ls"})]
        res = self.run_steps(steps, {"RXOPS_MASK_SECRETS": "/nonexistent/mask_secrets.py"})
        step = res["steps"][1]
        self.assertIn("error", step, step)
        self.assertIn("mask_secrets.py не найден", step["error"])
        self.assertIn("Команда не запущена", step["error"])
        # Kilo не вызывает tool.execute.after после ошибки в before: записи в журнале нет
        self.assertIsNone(res["journal"])

    def test_failing_masker_hides_output(self):
        env = self.stub("import sys\nsys.exit(3)\n")
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", self.line)
        res = self.run_steps(steps, env)
        out = res["steps"][-1]["output"]["output"]
        self.assertIn(GUARDED, out)
        self.assertIn("код выхода 3", out)
        self.assertNotIn(self.secret, out)

    def test_empty_masker_output_hides_output(self):
        env = self.stub("pass\n")
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", self.line)
        out = self.run_steps(steps, env)["steps"][-1]["output"]["output"]
        self.assertIn("пустой вывод маскировщика", out)
        self.assertNotIn(self.secret, out)

    def test_missing_python_hides_output(self):
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", self.line)
        out = self.run_steps(steps, {"RXOPS_PYTHON": "rxops-no-such-python"})["steps"][-1]["output"]["output"]
        self.assertIn(GUARDED, out)
        self.assertNotIn(self.secret, out)

    def test_timeout_hides_output(self):
        env = self.stub("import time\ntime.sleep(60)\n")
        env["RXOPS_MASK_TIMEOUT_MS"] = "300"
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", self.line)
        res = self.run_steps(steps, env)
        out = res["steps"][-1]["output"]["output"]
        self.assertIn("таймаут 300 мс", out)
        self.assertNotIn(self.secret, out)
        self.assertLess(res["seconds"], 30)

    def test_empty_output_not_replaced(self):
        # Пустой вывод не гоняет через маскировщик и не превращается в сообщение об ошибке
        env = self.stub("import sys\nsys.exit(5)\n")
        steps = [self.as_rxops()] + self.bash("c1", "true", "")
        out = self.run_steps(steps, env)["steps"][-1]["output"]
        self.assertEqual(out["output"], "")
        self.assertNotIn(GUARDED, out["output"])

    # ---------- выключение ----------

    def test_off_switch(self):
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", self.line)
        res = self.run_steps(steps, {"RXOPS_GUARD": "off"})
        self.assertEqual(res["steps"][-1]["output"]["output"], self.line)
        self.assertIsNone(res["journal"])

    def test_after_works_without_pending_args(self):
        # Если плагин был выключен в before (или Kilo не передал args в before), after берёт args из input
        steps = [self.as_rxops(),
                 dict(self.bash("c1", "cat config.yml", self.line)[0], env={"RXOPS_GUARD": "off"}),
                 dict(self.bash("c1", "cat config.yml", self.line)[1], env={"RXOPS_GUARD": None})]
        res = self.run_steps(steps)
        self.assert_masked(res["steps"][2]["output"]["output"])
        recs = self.records(res)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["cwd"], "/srv/rx")
        self.assertEqual(recs[0]["command"], "cat config.yml")
        self.assertNotIn("duration_ms", recs[0])

    # ---------- журнал ----------

    def test_journal_hides_secret_keeps_no_output(self):
        cmd = "PGPASSWORD=hunter2 psql -c 'select 1'"
        output = self.line + "rows: 1\n"
        steps = [self.as_rxops()] + self.bash("c1", cmd, output, {"exit": 1})
        recs = self.records(self.run_steps(steps))
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertNotIn("hunter2", json.dumps(rec, ensure_ascii=False))
        self.assertNotIn(self.secret, json.dumps(rec, ensure_ascii=False))
        self.assertNotIn("rows: 1", json.dumps(rec, ensure_ascii=False))
        self.assertEqual(rec["agent"], "rxops")
        self.assertEqual(rec["session"], self.sid)
        self.assertEqual(rec["tool"], "bash")
        self.assertEqual(rec["cwd"], "/srv/rx")
        self.assertEqual(rec["exit"], 1)
        self.assertEqual(rec["guard"], "ok")
        self.assertEqual(rec["masked"], 1)
        self.assertTrue(rec["command"].startswith("PGPASSWORD=" + MASK + " psql"), rec["command"])
        self.assertFalse(rec["command"].endswith("\n"))
        for key in ("ts", "duration_ms"):
            self.assertIn(key, rec)
        self.assertNotIn("output", rec)

    def test_journal_read_records_target_only(self):
        args = {"filePath": "/srv/rx/config.yml"}
        steps = [self.as_rxops(), self.before("read", "r1", args), self.after("read", "r1", args, self.line)]
        recs = self.records(self.run_steps(steps))
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["tool"], "read")
        self.assertEqual(recs[0]["target"], "/srv/rx/config.yml")
        self.assertEqual(recs[0]["masked"], 1)
        self.assertNotIn("command", recs[0])

    def test_journal_command_omitted_when_masker_fails(self):
        env = self.stub("import sys\nsys.exit(3)\n")
        steps = [self.as_rxops()] + self.bash("c1", "PGPASSWORD=hunter2 psql", self.line)
        recs = self.records(self.run_steps(steps, env))
        self.assertEqual(recs[0]["guard"], "failed")
        self.assertNotIn("command", recs[0])
        self.assertNotIn("hunter2", json.dumps(recs, ensure_ascii=False))

    def test_journal_rejected_command_not_logged(self):
        # Kilo не вызывает tool.execute.after, если пользователь отклонил подтверждение
        steps = [self.as_rxops(), self.before("bash", "c1", {"command": "ls"})]
        self.assertEqual(self.records(self.run_steps(steps)), [])

    @unittest.skipIf(os.name == "nt", "права файлов проверяются на POSIX")
    def test_journal_file_mode_0600_and_dir_0700(self):
        steps = [self.as_rxops()] + self.bash("c1", "true", "")
        self.run_steps(steps)
        path = os.path.join(self.state, "journal.jsonl")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o700)

    def test_journal_rotates_at_10mb(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "journal.jsonl"), "wb") as f:
            f.write(b"x" * (10 * 1024 * 1024))
        steps = [self.as_rxops()] + self.bash("c1", "true", "")
        res = self.run_steps(steps)
        self.assertTrue(os.path.exists(os.path.join(self.state, "journal.jsonl.1")))
        self.assertEqual(len(self.records(res)), 1)

    def test_journal_off(self):
        steps = [self.as_rxops()] + self.bash("c1", "cat config.yml", self.line)
        res = self.run_steps(steps, {"RXOPS_GUARD_JOURNAL": "off"})
        self.assert_masked(res["steps"][-1]["output"]["output"])
        self.assertIsNone(res["journal"])

    def test_plugin_id(self):
        steps = [self.as_rxops()] + self.bash("c1", "true", "")
        self.assertEqual(self.run_steps(steps)["id"], "rxops-guard")


if __name__ == "__main__":
    sys.exit(unittest.main())
