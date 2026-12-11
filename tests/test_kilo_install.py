"""Проверки установщика агента rxops для Kilo Code: python3 -m unittest tests.test_kilo_install

Установщик гоняется на маленькой копии архива во временном каталоге, настоящий репозиторий
не меняется. Kilo для тестов не нужен.
"""
import importlib.util
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(ROOT, "kilo", "install.py")
EXIT_OK, EXIT_DIFFERS, EXIT_CONFLICT = 0, 1, 2


def load():
    spec = importlib.util.spec_from_file_location("rxops_kilo_install", INSTALL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Stream(object):
    """Замена sys.stdout/stderr: установщик пишет байтами через .buffer."""

    def __init__(self):
        self.buffer = io.BytesIO()

    def text(self):
        return self.buffer.getvalue().decode("utf-8")


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.install = load()
        self.tmp = tempfile.mkdtemp(prefix="rxops-install-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = os.path.join(self.tmp, "archive")
        self.target = os.path.join(self.tmp, "config-kilo")
        self.make_archive()
        self.out, self.err = Stream(), Stream()
        self.stdout, self.stderr = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = self.out, self.err

    def tearDown(self):
        sys.stdout, sys.stderr = self.stdout, self.stderr

    # ---------- архив-образец ----------

    def copy(self, relpath, new_name=None):
        src = os.path.join(ROOT, relpath)
        dst = os.path.join(self.src, new_name or relpath)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        return dst

    def make_archive(self):
        self.copy(os.path.join("kilo", "agent", "rxops.md"))
        self.copy(os.path.join("kilo", "plugin", "rxops-guard.js"))
        self.copy(os.path.join("skills", "rx-incident", "SKILL.md"))
        self.copy(os.path.join("skills", "rx-incident", "scripts", "mask_secrets.py"))
        self.copy(os.path.join("skills", "rx-incident", "scripts", "collect.sh"))
        self.copy(os.path.join("skills", "rx-postgresql", "SKILL.md"))
        os.makedirs(os.path.join(self.src, ".claude-plugin"))
        with open(os.path.join(self.src, ".claude-plugin", "plugin.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "rxops", "version": "9.9.9"}, f)
        self.install.HERE = os.path.join(self.src, "kilo")
        self.install.ROOT = self.src

    def run_install(self, *args):
        return self.install.main(list(args))

    def target_file(self, relpath):
        return os.path.join(self.target, *relpath.split("/"))

    def manifest(self):
        with open(self.target_file(".rxops-manifest.json"), encoding="utf-8") as f:
            return json.load(f)

    def mtimes(self):
        out = {}
        for root, _, files in os.walk(self.target):
            for f in files:
                p = os.path.join(root, f)
                out[os.path.relpath(p, self.target)] = os.stat(p).st_mtime_ns
        return out

    def append_to(self, relpath, text):
        with open(os.path.join(self.src, *relpath.split("/")), "a", encoding="utf-8") as f:
            f.write(text)

    # ---------- установка ----------

    def test_first_install_puts_all_parts(self):
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        for relpath in ("agent/rxops.md", "plugin/rxops-guard.js", ".rxops-manifest.json",
                        "skills/rx-incident/SKILL.md", "skills/rx-incident/scripts/mask_secrets.py",
                        "skills/rx-incident/scripts/collect.sh", "skills/rx-postgresql/SKILL.md"):
            self.assertTrue(os.path.isfile(self.target_file(relpath)), relpath)
        data = self.manifest()
        self.assertEqual(data["name"], "rxops")
        self.assertEqual(data["version"], "9.9.9")
        self.assertEqual(data["agent"], "rxops")
        self.assertIn("agent/rxops.md", data["files"])
        self.assertNotIn(".rxops-manifest.json", data["files"])
        text = self.out.text()
        self.assertIn("Установлено rxops 9.9.9", text)
        self.assertIn("mode: primary", text)
        self.assertIn("Перезапустите Kilo", text)
        self.assertEqual(self.err.text(), "")

    @unittest.skipIf(os.name == "nt", "права файлов проверяются на POSIX")
    def test_executable_bit_kept_and_files_are_user_writable(self):
        self.run_install("--target", self.target)
        self.assertEqual(stat.S_IMODE(os.stat(self.target_file("skills/rx-incident/scripts/collect.sh")).st_mode), 0o755)
        for relpath in ("agent/rxops.md", "plugin/rxops-guard.js", "skills/rx-postgresql/SKILL.md"):
            self.assertEqual(stat.S_IMODE(os.stat(self.target_file(relpath)).st_mode), 0o644, relpath)

    def test_installs_real_repository_files(self):
        # Настоящий архив: агент, плагин и все скилы из репозитория
        self.install.HERE = os.path.join(ROOT, "kilo")
        self.install.ROOT = ROOT
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        files = self.manifest()["files"]
        skills = sorted(set(r.split("/")[1] for r in files if r.startswith("skills/")))
        self.assertEqual(len(skills), 11, skills)
        self.assertIn("skills/rx-incident/scripts/mask_secrets.py", files)
        for relpath, digest in files.items():
            self.assertTrue(os.path.isfile(self.target_file(relpath)), relpath)
            self.assertEqual(self.install.sha256(self.target_file(relpath)), digest, relpath)

    def test_project_target_uses_kilo_subdir(self):
        project = os.path.join(self.tmp, "project")
        os.makedirs(project)
        self.assertEqual(self.run_install("--project", project), EXIT_OK)
        self.assertTrue(os.path.isfile(os.path.join(project, ".kilo", "agent", "rxops.md")))
        self.assertIn("(проект)", self.out.text())

    def test_rerun_writes_nothing(self):
        self.run_install("--target", self.target)
        self.out.buffer.truncate(0)
        self.out.buffer.seek(0)
        before = self.mtimes()
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        self.assertEqual(self.mtimes(), before)
        self.assertIn("всё уже актуально", self.out.text())
        self.assertEqual(self.run_install("--target", self.target, "--check"), EXIT_OK)

    def test_check_codes(self):
        self.assertEqual(self.run_install("--target", self.target, "--check"), EXIT_DIFFERS)
        self.assertIn("agent/rxops.md: новый", self.out.text())
        self.run_install("--target", self.target)
        self.out.buffer.truncate(0)
        self.out.buffer.seek(0)
        self.assertEqual(self.run_install("--target", self.target, "--check"), EXIT_OK)
        self.assertNotIn("Перезапустите Kilo", self.out.text())
        self.append_to("kilo/agent/rxops.md", "\nновая строка\n")
        self.assertEqual(self.run_install("--target", self.target, "--check"), EXIT_DIFFERS)

    def test_check_does_not_write(self):
        self.assertFalse(os.path.exists(self.target))
        self.run_install("--target", self.target, "--check")
        self.assertFalse(os.path.exists(self.target))

    # ---------- обновление ----------

    def test_update_rewrites_only_changed_and_new_files(self):
        self.run_install("--target", self.target)
        self.out.buffer.truncate(0)
        self.out.buffer.seek(0)
        before = self.mtimes()
        self.append_to("kilo/agent/rxops.md", "\nновая строка\n")
        self.copy(os.path.join("skills", "rx-incident", "references", "health-checks.md"))
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        after = self.mtimes()
        changed = sorted(k for k in after if before.get(k) != after[k])
        self.assertIn("agent/rxops.md", changed)
        self.assertIn(os.path.join("skills", "rx-incident", "references", "health-checks.md"), changed)
        self.assertIn(".rxops-manifest.json", changed)
        self.assertEqual(len(changed), 3, changed)
        text = self.out.text()
        self.assertIn("agent/rxops.md: обновлён", text)
        self.assertIn("references/health-checks.md: новый", text)
        self.assertIn("новых 1, обновлённых 1", text)
        self.assertEqual(self.install.sha256(self.target_file("agent/rxops.md")),
                         self.manifest()["files"]["agent/rxops.md"])

    def test_stale_file_listed_and_kept(self):
        self.run_install("--target", self.target)
        os.remove(os.path.join(self.src, "skills", "rx-postgresql", "SKILL.md"))
        os.rmdir(os.path.join(self.src, "skills", "rx-postgresql"))
        self.out.buffer.truncate(0)
        self.out.buffer.seek(0)
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        self.assertTrue(os.path.isfile(self.target_file("skills/rx-postgresql/SKILL.md")))
        self.assertNotIn("skills/rx-postgresql/SKILL.md", self.manifest()["files"])
        self.assertIn("skills/rx-postgresql/SKILL.md", self.out.text())
        self.assertIn("не удалены", self.out.text())

    def test_cache_files_not_installed(self):
        pycache = os.path.join(self.src, "skills", "rx-incident", "scripts", "__pycache__")
        os.makedirs(pycache)
        with open(os.path.join(pycache, "mask_secrets.cpython-39.pyc"), "wb") as f:
            f.write(b"x")
        with open(os.path.join(self.src, "skills", "rx-incident", "scripts", "old.pyc"), "wb") as f:
            f.write(b"x")
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        self.assertFalse(os.path.exists(self.target_file("skills/rx-incident/scripts/__pycache__")))
        self.assertFalse(os.path.exists(self.target_file("skills/rx-incident/scripts/old.pyc")))

    # ---------- конфликты ----------

    def test_foreign_file_blocks_whole_install(self):
        dst = self.target_file("skills/rx-incident/SKILL.md")
        os.makedirs(os.path.dirname(dst))
        with open(dst, "w", encoding="utf-8") as f:
            f.write("чужой файл\n")
        self.assertEqual(self.run_install("--target", self.target), EXIT_CONFLICT)
        self.assertEqual(open(dst, encoding="utf-8").read(), "чужой файл\n")
        self.assertFalse(os.path.exists(self.target_file("agent/rxops.md")))
        self.assertFalse(os.path.exists(self.target_file(".rxops-manifest.json")))
        self.assertFalse(os.path.exists(self.target_file("plugin")))
        text = self.out.text()
        self.assertIn("Конфликт: ничего не записано", text)
        self.assertIn("skills/rx-incident/SKILL.md", text)
        self.assertNotIn("Установлено", text)

    def test_foreign_file_appearing_after_install_blocks_update(self):
        self.run_install("--target", self.target)
        with open(self.target_file("skills/rx-postgresql/SKILL.md"), "w", encoding="utf-8") as f:
            f.write("теперь тут чужой файл\n")
        self.append_to("kilo/agent/rxops.md", "\nизменение\n")
        before = self.mtimes()
        self.assertEqual(self.run_install("--target", self.target), EXIT_CONFLICT)
        self.assertEqual(self.mtimes(), before)

    def test_same_content_without_manifest_is_accepted(self):
        dst = self.target_file("agent/rxops.md")
        os.makedirs(os.path.dirname(dst))
        shutil.copy2(os.path.join(self.src, "kilo", "agent", "rxops.md"), dst)
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        self.assertIn("agent/rxops.md", self.manifest()["files"])

    @unittest.skipIf(os.name == "nt", "симлинки проверяются на POSIX")
    def test_symlink_is_conflict(self):
        other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(other)
        os.makedirs(os.path.join(self.target, "agent"))
        os.symlink(os.path.join(other, "rxops.md"), self.target_file("agent/rxops.md"))
        self.assertEqual(self.run_install("--target", self.target), EXIT_CONFLICT)
        self.assertTrue(os.path.islink(self.target_file("agent/rxops.md")))
        self.assertEqual(os.listdir(other), [])

    @unittest.skipIf(os.name == "nt", "симлинки проверяются на POSIX")
    def test_symlinked_skill_directory_is_conflict(self):
        other = os.path.join(self.tmp, "other-skills")
        os.makedirs(other)
        os.makedirs(self.target)
        os.symlink(other, self.target_file("skills"))
        self.assertEqual(self.run_install("--target", self.target), EXIT_CONFLICT)
        self.assertEqual(os.listdir(other), [])
        self.assertIn("симлинк в пути", self.out.text())

    def test_directory_in_place_of_file_is_conflict(self):
        os.makedirs(self.target_file("plugin/rxops-guard.js"))
        self.assertEqual(self.run_install("--target", self.target), EXIT_CONFLICT)
        self.assertIn("по этому пути каталог", self.out.text())

    def test_broken_manifest_treats_files_as_foreign(self):
        self.run_install("--target", self.target)
        with open(self.target_file(".rxops-manifest.json"), "w", encoding="utf-8") as f:
            f.write("{ не json")
        self.append_to("kilo/agent/rxops.md", "\nизменение\n")
        self.assertEqual(self.run_install("--target", self.target), EXIT_CONFLICT)

    def test_unknown_config_files_left_alone(self):
        os.makedirs(os.path.join(self.target, "plugin"))
        with open(os.path.join(self.target, "kilo.json"), "w", encoding="utf-8") as f:
            f.write('{"model": "example/model"}\n')
        with open(os.path.join(self.target, "plugin", "other-plugin.js"), "w", encoding="utf-8") as f:
            f.write("// чужой плагин\n")
        before = {p: os.stat(os.path.join(self.target, p)).st_mtime_ns for p in ("kilo.json", "plugin/other-plugin.js")}
        self.assertEqual(self.run_install("--target", self.target), EXIT_OK)
        for p, mtime in before.items():
            self.assertEqual(os.stat(os.path.join(self.target, p)).st_mtime_ns, mtime, p)
        self.assertEqual(open(os.path.join(self.target, "kilo.json"), encoding="utf-8").read(), '{"model": "example/model"}\n')

    def test_partial_archive_refused_before_writing(self):
        os.remove(os.path.join(self.src, "skills", "rx-incident", "scripts", "mask_secrets.py"))
        with self.assertRaises(SystemExit) as cm:
            self.run_install("--target", self.target)
        self.assertEqual(cm.exception.code, EXIT_CONFLICT)
        self.assertFalse(os.path.exists(self.target))
        self.assertIn("mask_secrets.py", self.err.text())

    def test_scopes_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_install("--global", "--project", self.tmp)
        self.assertEqual(cm.exception.code, EXIT_CONFLICT)
        self.assertIn("взаимоисключающие", self.err.text())


if __name__ == "__main__":
    sys.exit(unittest.main())
