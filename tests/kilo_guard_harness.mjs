// Мостик для tests/test_kilo_guard.py: загружает плагин Kilo и прогоняет цепочку хуков.
//   node kilo_guard_harness.mjs <плагин.js> <каталог> <сценарий.json>
// Сценарий: {steps: [{hook, input, output, env}]} — env выставляется перед шагом.
// Ответ в stdout: {steps: [{output | error}], journal: <текст journal.jsonl или null>}.
import { readFileSync } from "node:fs"
import { pathToFileURL } from "node:url"

const [plugin, directory, scenarioPath] = process.argv.slice(2)
const scenario = JSON.parse(readFileSync(scenarioPath, "utf8"))
const mod = await import(pathToFileURL(plugin).href)
const hooks = await mod.default.server({ directory })
const steps = []
for (const step of scenario.steps || []) {
  for (const [k, v] of Object.entries(step.env || {})) {
    if (v === null) delete process.env[k]
    else process.env[k] = v
  }
  // output мутируется хуком, поэтому каждый шаг получает свою копию
  const output = JSON.parse(JSON.stringify(step.output === undefined ? {} : step.output))
  try {
    await hooks[step.hook](step.input, output)
    steps.push({ output })
  } catch (e) {
    steps.push({ error: String((e && e.message) || e) })
  }
}
let journal = null
try {
  journal = readFileSync((process.env.RXOPS_STATE_DIR || "") + "/journal.jsonl", "utf8")
} catch {
  journal = null
}
process.stdout.write(JSON.stringify({ id: mod.default.id, steps, journal }))
