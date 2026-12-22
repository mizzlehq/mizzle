// node --test src/lib/pg-text.test.ts (Node 24 runs TypeScript as is)
import assert from "node:assert/strict"
import { test } from "node:test"
import {
  editedText,
  enteredText,
  filterValue,
  jsonArrayToPg,
  newRow,
  textareaValue,
  toDbText,
} from "./pg-text.ts"

const column = (type: string) => ({ name: "c", type, not_null: false, default: null })

test("array numbers keep every digit (B04)", () => {
  assert.equal(toDbText(column("bigint[]"), "[9007199254740993]"), '{"9007199254740993"}')
  assert.equal(
    toDbText(column("numeric[]"), "[1.0000000000000001, -2e400]"),
    '{"1.0000000000000001","-2e400"}'
  )
})

test("arrays: strings, nulls, nesting and JSON objects", () => {
  assert.equal(jsonArrayToPg('[["a\\"b", null], []]'), '{{"a\\"b",NULL},{}}')
  assert.equal(
    jsonArrayToPg('[{"n": 12345678901234567890, "s": "}"}]'),
    '{"{\\"n\\": 12345678901234567890, \\"s\\": \\"}\\"}"}'
  )
  assert.equal(jsonArrayToPg("[true, false]"), '{"true","false"}')
})

test("not JSON: the text goes to the server as typed", () => {
  assert.equal(jsonArrayToPg("[0:1]={5,6}"), null)
  assert.equal(toDbText(column("int[]"), "[0:1]={5,6}"), "[0:1]={5,6}")
  assert.equal(jsonArrayToPg("[1,]"), null)
  assert.equal(jsonArrayToPg('["open]'), null)
  assert.equal(toDbText(column("text"), "[1]"), "[1]")
})

test("a whole number typed as 2.0 or 1e3 goes to an integer array as digits", () => {
  assert.equal(toDbText(column("int[]"), "[1e3, 2.0, -5E+1, 0.0]"), '{"1000","2","-50","0"}')
  assert.equal(toDbText(column("numeric[]"), "[2.50, 1.5e1, 1e-2]"), '{"2.50","1.5e1","1e-2"}')
})

test("JSON array elements stay JSON documents (B20)", () => {
  for (const type of ["json[]", "jsonb[]"]) {
    assert.equal(
      toDbText(column(type), '["true","123","null",true,9007199254740993,[1,2]]'),
      String.raw`{"\"true\"","\"123\"","\"null\"","true","9007199254740993","[1,2]"}`
    )
  }
})

test("domains use the underlying JSON array conversion", () => {
  for (const type of ["doc[]", "documents"]) {
    const domain = { ...column(type), base_type: "jsonb[]" }
    assert.equal(toDbText(domain, '["true","42"]'), toDbText(column("jsonb[]"), '["true","42"]'))
  }
})

test("floating and decimal arrays keep signed zero and scale (B33)", () => {
  assert.equal(toDbText(column("double precision[]"), "[-0.0]"), '{"-0.0"}')
  assert.equal(toDbText(column("numeric[]"), "[1.00]"), '{"1.00"}')
  const domain = { ...column("prices"), base_type: "numeric[]" }
  assert.equal(toDbText(domain, "[[1.00], [0.000]]"), '{{"1.00"},{"0.000"}}')
})

test("a new row keeps a column named __proto__ (F44)", () => {
  const columns = [
    { ...column("integer"), name: "id" },
    { ...column("text"), name: "__proto__" },
  ]
  const typed = new Map([
    ["id", "1"],
    ["__proto__", "typed"],
  ])
  assert.equal(JSON.stringify(newRow(columns, typed)), '{"id":"1","__proto__":"typed"}')
  // Untyped and empty fields are left out, so the default applies.
  assert.equal(JSON.stringify(newRow(columns, new Map([["id", ""]]))), "{}")
})

test("Enter on an untouched NULL cell keeps it NULL (H20)", () => {
  assert.equal(enteredText(true, ""), null)
  assert.equal(enteredText(true, "x"), "x")
  // An empty string that was opened as one stays an empty string.
  assert.equal(enteredText(false, ""), "")
})

test("malformed array numbers and non-array JSON are left alone", () => {
  for (const text of ["[01]", "[-01.0]", "[1, 02e3]", "[[00]]", "1", "true", "{}"]) {
    assert.equal(jsonArrayToPg(text), null)
    assert.equal(toDbText(column("integer[]"), text), text)
  }
  assert.equal(jsonArrayToPg("  [0, -0, 0.5, 0e-3]  "), '{"0","-0","0.5","0e-3"}')
})

test("box[] elements are separated by a semicolon", () => {
  assert.equal(
    toDbText(column("box[]"), '["(1,1),(0,0)","(2,2),(1,1)"]'),
    '{"(1,1),(0,0)";"(2,2),(1,1)"}'
  )
  assert.equal(
    toDbText({ ...column("d[]"), base_type: "box[]" }, '[["(1,1),(0,0)"],[null]]'),
    '{{"(1,1),(0,0)"};{NULL}}'
  )
  assert.equal(toDbText(column("point[]"), '["(1,2)","(3,4)"]'), '{"(1,2)","(3,4)"}')
})

test("a filter takes the text the grid shows", () => {
  assert.equal(filterValue(column("integer[]"), "eq", "[1,2]"), '{"1","2"}')
  assert.equal(filterValue(column("text"), "eq", "[1,2]"), "[1,2]")
  assert.equal(filterValue(column("integer[]"), "ilike", "[1,2]"), "%[1,2]%")
  assert.equal(filterValue(column("text"), "ilike", "50%_\\"), "%50\\%\\_\\\\%")
  // An array of composites goes as its JSON: the server reads it.
  assert.equal(filterValue(column("pair[]"), "eq", '[{"a":1}]', true), '[{"a":1}]')
})

test("an edit keeps the carriage returns it does not touch", () => {
  const text = "a\r\nb\nc\rd"
  assert.equal(textareaValue(text), "a\nb\nc\nd")
  assert.equal(editedText(text, "a\nb\nc\nd"), text)
  assert.equal(editedText(text, "a\nb\nc\nd!"), `${text}!`)
  assert.equal(editedText(text, "a\nB\nc\nd"), "a\r\nB\nc\rd")
  assert.equal(editedText(text, "a\nb\nc\nd\n"), `${text}\r\n`) // a new one is like the first
  assert.equal(editedText(text, "a\nbc\nd"), "a\r\nbc\rd")
  assert.equal(editedText(text, ""), "")
  assert.equal(editedText("\r\n\r\n", "\n"), "\r\n")
  assert.equal(editedText("x\r", "x\n\ud83d\ude00"), "x\r\ud83d\ude00")
  assert.equal(editedText("a\nb", "a\n\nb"), "a\n\nb")
  assert.equal(editedText("10%\r20%\nok", "10%\n\nok"), "10%\n\nok") // not one "\r\n"
})
