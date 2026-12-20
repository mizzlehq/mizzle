// node --test src/lib/selection.test.ts
import assert from "node:assert/strict"
import { test } from "node:test"
import { keptSelection, newTableSchema } from "./selection.ts"

test("a new table goes in a schema this Studio shows (H23)", () => {
  assert.equal(newTableSchema(["app"], null), "app")
  assert.equal(newTableSchema(["app", "public"], { schema: "public" }), "public")
  // An open table outside the list (none should be) falls back to the first schema.
  assert.equal(newTableSchema(["app"], { schema: "other" }), "app")
})

test("a dropped table's selection moves to a table that exists", () => {
  const a = '["public","a"]'
  const b = '["public","b"]'
  assert.equal(keptSelection(b, [a, b]), b)
  assert.equal(keptSelection(b, [a]), a)
  assert.equal(keptSelection(null, [a]), a)
  assert.equal(keptSelection(a, []), null)
})
