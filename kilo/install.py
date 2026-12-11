#!/usr/bin/env python3
"""Устанавливает агента rxops, скилы и плагин rxops-guard в каталог конфигурации Kilo Code.

  python3 kilo/install.py                  глобально: ~/.config/kilo
  python3 kilo/install.py --project        в проект: ./.kilo
  python3 kilo/install.py --project КАТАЛОГ
  python3 kilo/install.py --check          только проверить: 0 всё актуально, 1 есть отличия, 2 конфликт
  python3 kilo/install.py --target КАТАЛОГ  явный каталог конфигурации Kilo (тесты и нестандартные пути)

Что ставится:
  agent/rxops.md           агент rxops (mode: primary)
  skills/<скил>/...        скилы rx-* из skills/ архива
  plugin/rxops-guard.js    маскировка вывода bash/read/grep и журнал команд
  .rxops-manifest.json     список установленных файлов с контрольными суммами

Установщик не читает и не меняет kilo.json, .env, учётки, MCP-серверы и чужие плагины.
Повторный запуск с теми же файлами ничего не пишет. Обновляет только файлы из своего
манифеста; чужой файл с тем же именем не перезаписывает, а останавливается с кодом 2,
не записав ничего. Ничего не удаляет: файлы прежних версий, которых больше нет в архиве,
перечисляются в отчёте.

Запускать из распакованного архива rxops: рядом должны быть kilo/ и skills/.
Только стандартная библиотека, Python 3.6+.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AGENT = "rxops"
MANIFEST = ".rxops-manifest.json"
GUARD = "rxops-guard.js"
MASKER = "skills/rx-incident/scripts/mask_secrets.py"
SKIP_DIRS = {"__pycache__", ".git"}
SKIP_FILES = {".DS_Store"}
EXIT_OK, EXIT_DIFFERS, EXIT_CONFLICT = 0, 1, 2


def say(text=""):
    """Пишет UTF-8 байтами: в Python 3.6 при LANG=C обычный print падает на русских буквах."""
    sys.stdout.buffer.write((text + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def stop(text):
    sys.stderr.buffer.write(("Ошибка: " + text + "\n").encode("utf-8"))
    raise SystemExit(EXIT_CONFLICT)


def files_under(path):
    if os.path.isfile(path):
        yield path
        return
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for f in sorted(files):
            if f not in SKIP_FILES and not f.endswith(".pyc"):
                yield os.path.join(root, f)


def rel(path):
    return path.replace(os.sep, "/")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def version():
    """Версия релиза из .claude-plugin/plugin.json; в отдельном наборе файлов её может не быть."""
    p = os.path.join(ROOT, ".claude-plugin", "plugin.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f).get("version") or "unknown"
    except (OSError, ValueError, AttributeError):
        return "unknown"


def sources():
    """[(путь в архиве, путь в каталоге конфигурации)]: агент, скилы, плагин."""
    agent = os.path.join(HERE, "agent", AGENT + ".md")
    guard = os.path.join(HERE, "plugin", GUARD)
    skills = os.path.join(ROOT, "skills")
    missing = [p for p in (agent, guard, skills) if not os.path.exists(p)]
    if missing:
        stop("нет частей архива: %s. Запускайте из распакованного архива rxops." % ", ".join(missing))
    out = [(agent, "agent/" + AGENT + ".md")]
    for name in sorted(os.listdir(skills)):
        d = os.path.join(skills, name)
        if not os.path.isfile(os.path.join(d, "SKILL.md")):
            continue
        for src in files_under(d):
            out.append((src, "skills/" + name + "/" + rel(os.path.relpath(src, d))))
    out.append((guard, "plugin/" + GUARD))
    if not any(r == MASKER for _, r in out):
        stop("в скиле rx-incident нет %s: плагину rxops-guard нечем маскировать вывод." % MASKER)
    return sorted(out, key=lambda x: x[1])


def load_manifest(target):
    """Суммы файлов прежней установки: {путь: sha256}. Нет манифеста или он битый: пусто."""
    try:
        with open(os.path.join(target, MANIFEST), encoding="utf-8") as f:
            data = json.load(f)
        files = data.get("files")
        return {k: v for k, v in files.items() if isinstance(v, str)} if isinstance(files, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def symlink_in_path(target, relpath):
    """Первая часть пути (skills, skills/<скил>), которая оказалась симлинком."""
    part = ""
    for piece in relpath.split("/")[:-1]:
        part = piece if not part else part + "/" + piece
        if os.path.islink(os.path.join(target, *part.split("/"))):
            return part
    return None


def dst_path(target, relpath):
    return os.path.join(target, *relpath.split("/"))


class Plan(object):
    def __init__(self, target, scope):
        self.target = os.path.abspath(target)
        self.scope = scope
        self.version = version()
        self.files = []      # (путь в архиве, путь в каталоге)
        self.write = []      # (путь в архиве, путь в каталоге, файл новый)
        self.added = 0       # из write стоят впервые
        self.same = 0        # уже стоят такие же
        self.old = {}        # манифест прежней установки
        self.conflicts = []  # (путь, причина)
        self.stale = []      # файлы прежнего манифеста, которых нет в этой версии


def plan(target, scope):
    p = Plan(target, scope)
    p.old = load_manifest(p.target)
    p.files = sources()
    seen_links = set()
    for src, relpath in p.files:
        dst = dst_path(p.target, relpath)
        if not os.path.lexists(dst):
            p.write.append((src, relpath, True))
            p.added += 1
        else:
            new, cur = sha256(src), sha256(dst) if os.path.isfile(dst) else None
            if cur == new:
                p.same += 1
            elif os.path.islink(dst):
                p.conflicts.append((relpath, "симлинк"))
            elif os.path.isdir(dst):
                p.conflicts.append((relpath, "по этому пути каталог"))
            elif relpath in p.old and cur == p.old[relpath]:
                p.write.append((src, relpath, False))  # наш файл прежней версии
            else:
                p.conflicts.append((relpath, "файл с таким именем существует и поставлен не этим архивом"))
        link = symlink_in_path(p.target, relpath)
        if link and link not in seen_links:
            seen_links.add(link)
            p.conflicts.append((link, "симлинк в пути"))
    fresh = set(r for _, r in p.files)
    p.stale = sorted(r for r in p.old if r not in fresh and os.path.lexists(dst_path(p.target, r)))
    return p


def write_atomic(src, dst):
    """Пишет во временный файл в том же каталоге и подменяет цель: читатель не видит половину файла."""
    d = os.path.dirname(dst)
    if not os.path.isdir(d):
        os.makedirs(d)
    fd, tmp = tempfile.mkstemp(prefix=".rxops-", dir=d)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
        os.chmod(tmp, 0o755 if os.access(src, os.X_OK) else 0o644)
        os.replace(tmp, dst)
    except BaseException:
        remove_quietly(tmp)
        raise


def remove_quietly(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def write_manifest(p, files):
    if not os.path.isdir(p.target):
        os.makedirs(p.target)
    fd, tmp = tempfile.mkstemp(prefix=".rxops-", dir=p.target)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"name": "rxops", "version": p.version, "agent": AGENT, "files": files},
                      f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(p.target, MANIFEST))
    except BaseException:
        remove_quietly(tmp)
        raise


def apply(p):
    """Конфликты проверены до записи, поэтому записывается либо всё, либо ничего."""
    if p.conflicts:
        say("Конфликт: ничего не записано. В %s есть файлы, поставленные не этим архивом:" % p.target)
        for relpath, why in p.conflicts:
            say("  %s: %s" % (relpath, why))
        say("Переместите или удалите их вручную и повторите установку.")
        return EXIT_CONFLICT
    for src, relpath, _ in p.write:
        write_atomic(src, dst_path(p.target, relpath))
    files = dict((r, sha256(src)) for src, r in p.files)
    if p.write or p.old != files:
        write_manifest(p, files)
    return EXIT_OK


def report(p, checked):
    skills = sorted(set(r.split("/")[1] for _, r in p.files if r.startswith("skills/")))
    say("%s rxops %s (%s): %s" % ("Проверка" if checked else "Установлено", p.version, p.scope, p.target))
    say("  агент:   agent/%s.md (mode: primary)" % AGENT)
    say("  скилы:   %d (%s)" % (len(skills), ", ".join(skills)))
    say("  плагин:  plugin/%s (маскировка вывода, журнал команд)" % GUARD)
    say("  файлов:  %d, совпадают %d, новых %d, обновлённых %d" %
        (len(p.files), p.same, p.added, len(p.write) - p.added))
    for _, relpath, is_new in p.write:
        say("    %s: %s" % (relpath, "новый" if is_new else "обновлён"))
    if not checked and not p.write and not p.conflicts:
        say("  всё уже актуально, ничего не записано")
    for relpath, why in p.conflicts:
        say("    конфликт: %s (%s)" % (relpath, why))
    if p.stale:
        say("  файлы прежней версии, которых нет в этой (не удалены):")
        for relpath in p.stale:
            say("    " + relpath)
    if not checked and not p.conflicts:
        say()
        say("Перезапустите Kilo (в VS Code перезагрузите окно) и выберите агента %s." % AGENT)
        say("Агент запускает команды Bash только после вашего подтверждения и не редактирует файлы.")
        say("rxmcp по желанию подключите вручную, см. kilo/README.md. Запись в RX агенту запрещена.")


def target_dir(args):
    if sum(1 for v in (args.global_, args.project is not None, bool(args.target)) if v) > 1:
        stop("--global, --project и --target взаимоисключающие.")
    if args.target:
        return os.path.abspath(args.target), "каталог конфигурации"
    if args.project is not None:
        return os.path.abspath(os.path.join(args.project, ".kilo")), "проект"
    return os.path.expanduser("~/.config/kilo"), "глобально"


def main(argv):
    ap = argparse.ArgumentParser(prog="install.py", description="Установка агента rxops в Kilo Code.")
    ap.add_argument("--global", dest="global_", action="store_true", help="в ~/.config/kilo (по умолчанию)")
    ap.add_argument("--project", nargs="?", const=".", default=None, metavar="КАТАЛОГ",
                    help="в .kilo проекта (по умолчанию текущий каталог)")
    ap.add_argument("--check", action="store_true", help="только проверить, ничего не записывать")
    ap.add_argument("--target", metavar="КАТАЛОГ", help="явный каталог конфигурации Kilo")
    args = ap.parse_args(argv)
    target, scope = target_dir(args)
    p = plan(target, scope)
    if args.check:
        report(p, True)
        if p.conflicts:
            return EXIT_CONFLICT
        return EXIT_OK if not p.write else EXIT_DIFFERS
    code = apply(p)
    if code == EXIT_CONFLICT:
        return code
    report(p, False)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
