import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import ts from 'typescript'

const source = readFileSync(new URL('../src/features/notices/noticeQuery.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
const { noticePageNumbers, readFilters, serializeFilters } = await import('data:text/javascript;base64,' + Buffer.from(compiled).toString('base64'))

test('pagination begins at current page and retains the last three pages', () => {
  assert.deepEqual(noticePageNumbers(30, 56), [30, 31, 32, 54, 55, 56])
  assert.deepEqual(noticePageNumbers(1, 56), [1, 2, 3, 54, 55, 56])
  assert.deepEqual(noticePageNumbers(53, 56), [53, 54, 55, 56])
  assert.deepEqual(noticePageNumbers(56, 56), [56])
  assert.deepEqual(noticePageNumbers(1, 1), [1])
})

test('removed file filters in saved URLs no longer affect requests', () => {
  globalThis.window = { location: { search: '?fileType=pdf&ocrDone=true&region=서울&page=30' } }
  const filters = readFilters()
  const query = serializeFilters(filters)
  assert.equal(query.has('fileType'), false)
  assert.equal(query.has('ocrDone'), false)
  assert.equal(query.get('region'), '서울')
  assert.equal(query.get('page'), '30')
})
