#!/usr/bin/env node
/**
 * 从后端 FastAPI app.openapi() 离线导出 OpenAPI Schema 并生成 TypeScript 契约类型。
 * 用法：
 *   cd frontend && pnpm run api:types          # 重新生成 openapi.generated.d.ts
 *   cd frontend && pnpm run api:types:check    # 校验 openapi.generated.d.ts 是否与后端最新契约一致
 */
import { execFileSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = dirname(fileURLToPath(import.meta.url))
const frontendDir = resolve(__dirname, '..')
const repoRoot = resolve(frontendDir, '..')
const outputPath = resolve(frontendDir, 'src/lib/api/openapi.generated.d.ts')
const checkMode = process.argv.includes('--check')

const venvCandidates =
  process.platform === 'win32'
    ? [resolve(repoRoot, '.venv', 'Scripts', 'python.exe')]
    : [resolve(repoRoot, '.venv', 'bin', 'python')]
const pythonBin = venvCandidates.find((p) => existsSync(p)) || (process.platform === 'win32' ? 'python' : 'python3')
const tempDir = mkdtempSync(join(tmpdir(), 'tg-signpulse-openapi-'))
const specPath = join(tempDir, 'openapi.json')

try {
  const pyCode = [
    'import json, sys',
    'from backend.main import app',
    'with open(sys.argv[1], "w", encoding="utf-8") as f:',
    '    json.dump(app.openapi(), f, ensure_ascii=False, indent=2)',
  ].join('\n')

  execFileSync(pythonBin, ['-c', pyCode, specPath], {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'pipe'],
  })

  const header = [
    '/**',
    ' * AUTO-GENERATED from FastAPI backend.main:app OpenAPI schema.',
    ' * Do not edit manually. Run `cd frontend && pnpm run api:types` to regenerate.',
    ' */',
    '',
  ].join('\n')

  const pnpmBin = process.platform === 'win32' ? 'pnpm.cmd' : 'pnpm'
  const generated = execFileSync(
    pnpmBin,
    ['exec', 'openapi-typescript', specPath],
    {
      cwd: frontendDir,
      encoding: 'utf8',
      maxBuffer: 32 * 1024 * 1024,
    },
  )

  const expected = header + generated
  if (checkMode) {
    const current = existsSync(outputPath) ? readFileSync(outputPath, 'utf8') : ''
    if (current !== expected) {
      console.error(
        'OpenAPI generated types are out of date: frontend/src/lib/api/openapi.generated.d.ts\n' +
          'Run `cd frontend && pnpm run api:types` and commit the updated file.',
      )
      process.exitCode = 1
    } else {
      console.log(`OpenAPI types are up to date -> ${outputPath}`)
    }
  } else {
    writeFileSync(outputPath, expected, 'utf8')
    console.log(`Generated OpenAPI types -> ${outputPath}`)
  }
} finally {
  rmSync(tempDir, { recursive: true, force: true })
}
