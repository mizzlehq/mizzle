import assert from "node:assert/strict"
import { resolve } from "node:path"
import { test } from "node:test"
import type { ReactElement, ReactNode } from "react"
import { runnerImport } from "vite"
import type { SqlStatementResult } from "../lib/api"

type Element = ReactElement<{ children?: ReactNode }>
type Console = { ResultTable: (props: { result: SqlStatementResult }) => Element }

/** The keys of every list below `node`. */
function lists(node: ReactNode): string[][] {
  if (Array.isArray(node)) return [node.map((n: Element) => String(n.key)), ...node.flatMap(lists)]
  if (node === null || typeof node !== "object" || !("props" in node)) return []
  return lists((node as Element).props.children)
}

test("columns with the same name have their own keys", async () => {
  // api.ts reads the token from the page's address.
  Object.assign(globalThis, { window: { location: { hash: "" } } })
  const root = resolve(import.meta.dirname, "..")
  const { module } = await runnerImport<Console>(resolve(root, "components/sql-console.tsx"), {
    configFile: false,
    logLevel: "error",
    resolve: { alias: { "@": root } },
  })
  const table = module.ResultTable({
    result: {
      statement: "select 1 as a, 2 as a, 3 as b",
      columns: ["a", "a", "b"],
      rows: [[1, 2, 3]],
      truncated: false,
      count: 1,
    },
  })
  const keyed = lists(table).filter((keys) => keys.every((k) => k !== "null"))
  assert.deepEqual(
    keyed.map((keys) => keys.length),
    [3, 1, 3]
  )
  for (const keys of keyed) assert.equal(new Set(keys).size, keys.length)
})
