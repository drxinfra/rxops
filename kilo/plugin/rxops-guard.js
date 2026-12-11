// rxops-guard: плагин Kilo для агента rxops (формат плагинов Kilo / OpenCode V1, без зависимостей).
// Ставится в plugin/ каталога конфигурации Kilo рядом со skills/ (install.py).
//
// В сессиях агента rxops:
//   tool.execute.after   вывод bash / read / grep проходит через mask_secrets.py, и модель получает
//                        «‹скрыто›» вместо паролей, токенов и ключей. Сбой или таймаут маскировщика —
//                        вывод модели не передаётся (fail closed);
//   tool.execute.before  если маскировщик недоступен, инструмент не запускается;
//   журнал               одна строка JSON на выполненный вызов в journal.jsonl, команда с масками,
//                        вывод команд в журнал не пишется.
// Других агентов плагин не трогает: сессия относится к rxops, если так звали агента в chat.params
// или chat.message либо если в системном промпте сессии есть маркер rxops:agent:v1.
//
// Окружение (всё необязательное):
//   RXOPS_GUARD=off              выключить плагин целиком
//   RXOPS_GUARD_JOURNAL=off      не писать журнал
//   RXOPS_MASK_SECRETS=<путь>    путь к mask_secrets.py (по умолчанию ../skills/rx-incident/scripts/)
//   RXOPS_PYTHON=<имя>           интерпретатор, по умолчанию python3
//   RXOPS_STATE_DIR=<каталог>    каталог журнала (по умолчанию $XDG_STATE_HOME/rxops или
//                                ~/.local/state/rxops)
//   RXOPS_MASK_TIMEOUT_MS=<мс>   таймаут маскировщика, по умолчанию 10000
import { spawn } from "node:child_process"
import { access, appendFile, mkdir, rename, stat } from "node:fs/promises"
import { homedir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const ID = "rxops-guard"
const AGENT = "rxops"
const MARKER = "rxops:agent:v1"
const MASK = "‹скрыто›"
const TOOLS = new Set(["bash", "read", "grep"])
const MAX_SESSIONS = 5000
const MAX_JOURNAL_BYTES = 10 * 1024 * 1024
const MAX_TARGET = 512
const DEFAULT_TIMEOUT_MS = 10000
// Ключи в title и metadata, значения которых идентифицируют файл или тип и секретов не содержат.
const KEEP_KEYS = new Set(["path", "filePath", "file_path", "filepath", "filename", "filenames", "type", "mode", "mime", "mimeType"])

const GUARDED = "[rxops-guard] Вывод скрыт: маскировщик не сработал ({error}). Исходный текст модели не передан. " +
  "Проверьте, что установлен python3 и доступен mask_secrets.py из скила rx-incident."
const NOTE = "\n\n[rxops-guard] Скрыто значений: {count}. Это пароли, токены или ключи. Они спрятаны намеренно: " +
  "не пытайтесь получить их другим способом. Если значение нужно, попросите пользователя посмотреть самому."

function fill(text, values) {
  return text.replace(/\{(\w+)\}/g, (m, k) => (k in values ? String(values[k]) : m))
}

function env(name) {
  const v = process.env[name]
  return v && v.trim() ? v.trim() : ""
}

function isOff(name) {
  return env(name).toLowerCase() === "off"
}

function settings() {
  const timeout = Number(env("RXOPS_MASK_TIMEOUT_MS"))
  return {
    off: isOff("RXOPS_GUARD"),
    journalOff: isOff("RXOPS_GUARD_JOURNAL"),
    script: env("RXOPS_MASK_SECRETS") ||
      resolve(dirname(fileURLToPath(import.meta.url)), "..", "skills", "rx-incident", "scripts", "mask_secrets.py"),
    python: env("RXOPS_PYTHON") || "python3",
    state: env("RXOPS_STATE_DIR") ||
      (process.env.XDG_STATE_HOME ? join(process.env.XDG_STATE_HOME, "rxops") : join(homedir(), ".local", "state", "rxops")),
    timeout: timeout > 0 ? timeout : DEFAULT_TIMEOUT_MS,
  }
}

function remember(map, key, value) {
  if (!key || !value) return
  if (map.size >= MAX_SESSIONS && !map.has(key)) map.clear()
  map.set(key, value)
}

function count(text) {
  return text.split(MASK).length - 1
}

// Kilo кладёт исходное содержимое не только в output.output, но и в title и metadata
// (у read это preview и display.text). Модель их не читает, но они остаются в истории
// сессии и в интерфейсе, поэтому строки там маскируются тем же способом.
function collectStrings(value, out) {
  if (typeof value === "string") {
    if (value.length > 0) out.push(value)
  } else if (Array.isArray(value)) {
    for (const item of value) collectStrings(item, out)
  } else if (value && typeof value === "object") {
    for (const k of Object.keys(value)) {
      if (!KEEP_KEYS.has(k)) collectStrings(value[k], out)
    }
  }
}

function restoreStrings(value, texts, cursor, hide) {
  if (typeof value === "string") {
    if (value.length === 0) return value
    const text = hide ? MASK : texts[cursor.n]
    cursor.n++
    return text
  }
  if (Array.isArray(value)) return value.map((item) => restoreStrings(item, texts, cursor, hide))
  if (value && typeof value === "object") {
    const copy = {}
    for (const k of Object.keys(value)) {
      copy[k] = KEEP_KEYS.has(k) ? value[k] : restoreStrings(value[k], texts, cursor, hide)
    }
    return copy
  }
  return value
}

// Пакет строк для одного запуска маскировщика. mask_secrets.py работает построчно и каждой
// строке добавляет перевод строки, поэтому после каждой строки стоит своя строка-маркер
// с номером: построчные правила не склеивают соседние строки, а разложение не зависит от того,
// оканчивалась ли исходная строка переводом строки.
function pack(strings) {
  return strings.map((s, i) => s + "\n\x00rxops-guard-split-" + i + "\x00").join("\n")
}

// Возвращает массив замаскированных строк или null, если структура пакета изменилась.
function unpack(text, count) {
  const parts = []
  const rx = /\n\x00rxops-guard-split-(\d+)\x00\n/g
  let last = 0
  let m
  while ((m = rx.exec(text)) !== null) {
    if (Number(m[1]) !== parts.length) return null
    parts.push(text.slice(last, m.index))
    last = rx.lastIndex
  }
  return parts.length === count && text.slice(last) === "" ? parts : null
}

// Один запуск маскировщика: текст на stdin, замаскированный текст на stdout.
// Возвращает {ok, text, hidden} либо {ok: false, error}.
function runMask(s, text) {
  return new Promise((done) => {
    let child
    try {
      child = spawn(s.python, [s.script], {
        stdio: ["pipe", "pipe", "pipe"],
        env: { ...process.env, PYTHONIOENCODING: "utf-8" },
      })
    } catch (e) {
      done({ ok: false, error: e.message })
      return
    }
    const out = []
    const err = []
    let finished = false
    const finish = (res) => {
      if (finished) return
      finished = true
      clearTimeout(timer)
      done(res)
    }
    const fail = (error) => {
      if (finished) return
      try {
        child.kill("SIGKILL")
      } catch {
        // процесс уже завершился
      }
      finish({ ok: false, error })
    }
    const timer = setTimeout(() => fail("таймаут " + s.timeout + " мс"), s.timeout)
    // Если скрипт упал, не прочитав stdin, запись в stdin даёт EPIPE: это уже ошибка маскировщика.
    child.stdin.on("error", () => {})
    child.stdout.on("data", (c) => out.push(c))
    child.stderr.on("data", (c) => err.push(c))
    child.on("error", (e) => fail(e.message))
    child.on("close", (code) => {
      if (finished) return
      const stdout = Buffer.concat(out).toString("utf8")
      const stderr = Buffer.concat(err).toString("utf8")
      if (code !== 0) {
        finish({ ok: false, error: (stderr.trim() || "код выхода " + code).slice(0, 300) })
        return
      }
      if (text.length > 0 && stdout.length === 0) {
        finish({ ok: false, error: "пустой вывод маскировщика" })
        return
      }
      // mask_secrets.py пишет в stderr «mask_secrets: скрыто значений: N».
      const m = /скрыто значений:\s*(\d+)/.exec(stderr)
      finish({ ok: true, text: stdout, hidden: m ? Number(m[1]) : Math.max(0, count(stdout) - count(text)) })
    })
    try {
      child.stdin.end(text, "utf8")
    } catch (e) {
      fail(e.message)
    }
  })
}

async function journal(s, rec) {
  if (s.journalOff) return
  try {
    await mkdir(s.state, { recursive: true, mode: 0o700 })
    const path = join(s.state, "journal.jsonl")
    const st = await stat(path).catch(() => null)
    if (st && st.size >= MAX_JOURNAL_BYTES) await rename(path, path + ".1").catch(() => {})
    await appendFile(path, JSON.stringify(rec) + "\n", { mode: 0o600 })
  } catch {
    // журнал не должен мешать работе агента
  }
}

function exitCode(metadata) {
  if (!metadata || typeof metadata !== "object") return undefined
  for (const k of ["exit", "exitCode", "exit_code", "returncode", "returnCode", "code"]) {
    if (typeof metadata[k] === "number") return metadata[k]
  }
  return undefined
}

const RxopsGuard = async ({ directory } = {}) => {
  const base = directory || process.cwd()
  const agents = new Map() // sessionID → имя агента из chat.message / chat.params
  const marked = new Map() // sessionID → маркер в системном промпте
  const pending = new Map() // callID → { args, started }

  const rxops = (sessionID) =>
    !!sessionID && (agents.get(sessionID) === AGENT || marked.get(sessionID) === true)

  return {
    "chat.message": async (input) => {
      remember(agents, input.sessionID, input.agent)
    },
    "chat.params": async (input) => {
      remember(agents, input.sessionID, input.agent)
    },
    "experimental.chat.system.transform": async (input, output) => {
      if (!input.sessionID || !output || !Array.isArray(output.system)) return
      if (output.system.some((s) => typeof s === "string" && s.includes(MARKER))) {
        remember(marked, input.sessionID, true)
      }
    },

    "tool.execute.before": async (input, output) => {
      if (!TOOLS.has(input.tool) || !rxops(input.sessionID)) return
      const s = settings()
      if (s.off) return
      const args = (output && output.args) || {}
      pending.set(input.callID, { args, started: Date.now() })
      if (pending.size > MAX_SESSIONS) pending.clear()
      // Маскировать вывод нечем: инструмент не запускаем, пока пользователь не починил маскировщик.
      try {
        await access(s.script)
      } catch {
        pending.delete(input.callID)
        throw new Error(
          "rxops-guard: mask_secrets.py не найден: " + s.script +
            ". Команда не запущена: вывод нечем скрыть от модели. Установите скилы rxops рядом с плагином" +
            " или задайте путь в RXOPS_MASK_SECRETS.",
        )
      }
    },

    "tool.execute.after": async (input, output) => {
      const call = pending.get(input.callID)
      pending.delete(input.callID)
      if (!TOOLS.has(input.tool) || !rxops(input.sessionID)) return
      const s = settings()
      if (s.off) return
      if (!output || typeof output.output !== "string") return

      const args = (call && call.args) || input.args || {}
      const raw = output.output
      const strings = []
      collectStrings(output.title, strings)
      collectStrings(output.metadata, strings)
      // Вывод и пакет строк title/metadata маскируются двумя запусками маскировщика.
      let [res, extra] = await Promise.all([
        raw.length > 0 ? runMask(s, raw) : { ok: true, text: raw, hidden: 0 },
        strings.length > 0 ? runMask(s, pack(strings)) : { ok: true, text: "", hidden: 0 },
      ])
      if (!res.ok) {
        output.output = fill(GUARDED, { error: res.error })
      } else if (res.hidden > 0) {
        output.output = res.text + fill(NOTE, { count: res.hidden })
      }
      let hidden = res.ok ? res.hidden : 0
      if (strings.length > 0) {
        const parts = extra.ok ? unpack(extra.text, strings.length) : null
        if (parts) hidden += extra.hidden
        else if (extra.ok) extra = { ok: false, error: "пакет строк title/metadata изменил число строк" }
        const cursor = { n: 0 }
        if (output.title != null) output.title = restoreStrings(output.title, parts, cursor, !parts)
        if (output.metadata != null) output.metadata = restoreStrings(output.metadata, parts, cursor, !parts)
      }

      const rec = {
        ts: new Date().toISOString(),
        agent: AGENT,
        session: input.sessionID,
        tool: input.tool,
        guard: res.ok && extra.ok ? "ok" : "failed",
      }
      if (call && call.started) rec.duration_ms = Date.now() - call.started
      if (input.tool === "bash") {
        rec.cwd = typeof args.workdir === "string" && args.workdir ? args.workdir : base
        // Команду журнал хранит с масками: она тоже может содержать пароль.
        // Маскировщик не сработал — команду в журнал не пишем.
        const cmd = typeof args.command === "string" ? args.command : ""
        if (cmd.length > 0 && res.ok) {
          const masked = await runMask(s, cmd)
          if (masked.ok) rec.command = masked.text.replace(/\n+$/, "")
          else rec.guard = "failed"
        }
        const code = exitCode(output.metadata)
        if (code !== undefined) rec.exit = code
      } else {
        const target = typeof args.filePath === "string" ? args.filePath : args.path
        if (typeof target === "string") rec.target = target.slice(0, MAX_TARGET)
      }
      if (hidden > 0) rec.masked = hidden
      await journal(s, rec)
    },
  }
}

export default { id: ID, server: RxopsGuard }
