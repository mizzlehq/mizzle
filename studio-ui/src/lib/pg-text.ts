// Text the Studio sends for a cell. No browser globals here: `node --test` imports it.
import type { Column, FilterOp } from "./api"

const pgQuote = (text: string) => `"${text.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`

/**
 * A JSON array's text as a PostgreSQL array literal, or null when it is not one. Read from
 * the text itself, not JSON.parse: that turned 9007199254740993 into 9007199254740992 and
 * 1.0000000000000001 into 1 (B04). Numbers and objects keep the digits the user typed.
 */
export function jsonArrayToPg(text: string, arrayType = ""): string | null {
  // box is the one built-in type whose array elements are not separated by a comma.
  const separator = arrayType === "box[]" ? ";" : ","
  const jsonElements = arrayType === "json[]" || arrayType === "jsonb[]"
  // Normalizing all whole numbers loses numeric scale and floating-point -0 (B33).
  const integerElements = /^(?:smallint|integer|bigint|int[248]?|oid)\[\]$/.test(arrayType)
  let i = 0
  const space = () => {
    while (i < text.length && " \t\n\r".includes(text[i])) i++
  }
  const skipString = () => {
    i++ // the opening quote
    while (i < text.length && text[i] !== '"') i += text[i] === "\\" ? 2 : 1
    if (i >= text.length) throw new SyntaxError("unclosed string")
    i++
  }
  const value = (outer = false): string => {
    space()
    const start = i
    switch (text[i]) {
      case "[": {
        i++
        const items: string[] = []
        space()
        if (text[i] === "]") {
          i++
          return "{}"
        }
        for (;;) {
          space()
          const from = i
          const item = value()
          // For json[] each element is itself a document. Keep its original JSON,
          // including string quotes, nested arrays and exact numbers (B20).
          items.push(outer && jsonElements && item !== "NULL" ? pgQuote(text.slice(from, i)) : item)
          space()
          if (text[i] === ",") i++
          else if (text[i] === "]") {
            i++
            return `{${items.join(separator)}}`
          } else throw new SyntaxError("expected , or ]")
        }
      }
      case '"':
        skipString()
        return pgQuote(JSON.parse(text.slice(start, i)) as string)
      case "{": {
        let depth = 0
        do {
          if (text[i] === '"') {
            skipString()
            continue
          }
          if (text[i] === "{") depth++
          else if (text[i] === "}") depth--
          i++
        } while (depth > 0 && i < text.length)
        const raw = text.slice(start, i)
        JSON.parse(raw) // valid JSON, kept as typed
        return pgQuote(raw)
      }
      default: {
        const token = /^(?:-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)/.exec(
          text.slice(i)
        )
        if (token === null) throw new SyntaxError("not a JSON value")
        i += token[0].length
        if (token[0] === "null") return "NULL"
        return pgQuote(integerElements ? wholeNumber(token[0]) : token[0])
      }
    }
  }
  try {
    space()
    if (text[i] !== "[") return null
    const literal = value(true)
    space()
    return i === text.length ? literal : null
  } catch {
    return null
  }
}

/**
 * A number whose exact value is whole ("2.0", "1e3") as plain digits ("2", "1000"), so an
 * integer array takes it; any other number as typed, every digit kept (B04).
 */
function wholeNumber(token: string): string {
  const m = /^(-?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(token)
  if (m === null || (m[3] === undefined && m[4] === undefined)) return token
  const fraction = m[3] ?? ""
  let digits = (m[2] + fraction).replace(/^0+(?=\d)/, "")
  let exponent = Number(m[4] ?? "0") - fraction.length
  while (exponent < 0 && digits.length > 1 && digits.endsWith("0")) {
    digits = digits.slice(0, -1)
    exponent++
  }
  if (digits === "0") return "0"
  if (exponent < 0 || exponent > 100) return token
  return m[1] + digits + "0".repeat(exponent)
}

/** Convert what the user typed into the text form the server casts to the column type. */
export function toDbText(column: Column, text: string): string {
  const type = column.base_type ?? column.type
  if (type.endsWith("[]")) {
    const trimmed = text.trim()
    if (trimmed.startsWith("[")) {
      // Not JSON: the array's own text, "[0:1]={5,6}" with its bounds (S6-4).
      return jsonArrayToPg(trimmed, type) ?? text
    }
  }
  return text
}

/** A filter's value: the text the grid shows, in the form the server compares. */
export function filterValue(column: Column, op: FilterOp, text: string, composite = false): string {
  // S16: escape LIKE wildcards (backslash is the default LIKE escape) so "50%" means 50%.
  if (op === "ilike") return `%${text.replace(/[\\%_]/g, "\\$&")}%`
  // The server reads a composite's JSON, and an array's of them, itself.
  return composite ? text : toDbText(column, text)
}

/**
 * A new row's values from what the user typed; empty fields are left out so the default
 * applies. Built from entries: assigning row["__proto__"] set the prototype, and the
 * value never reached the request (F44).
 */
export function newRow(columns: Column[], typed: Map<string, string>): Record<string, unknown> {
  return Object.fromEntries(
    columns.flatMap((column) => {
      const text = typed.get(column.name)
      return text ? [[column.name, toDbText(column, text)]] : []
    })
  )
}

/** What Enter saves: an untouched NULL cell opens as "" and stays NULL, not '' (H20). */
export function enteredText(wasNull: boolean, text: string): string | null {
  return wasNull && text === "" ? null : text
}

/** A text as a textarea shows it: a browser makes every line break "\n" there. */
export function textareaValue(text: string): string {
  return text.replace(/\r\n?/g, "\n")
}

/**
 * `text` after one change in a textarea, which now shows `typed`. The line breaks the change
 * did not touch stay "\r\n" or "\r"; a new one is like the first one there.
 */
export function editedText(text: string, typed: string): string {
  if (!text.includes("\r")) return typed
  const old = text.match(/\r\n|[\s\S]/g) ?? []
  const most = Math.min(old.length, typed.length)
  const same = (i: number, j: number) => textareaValue(old[i]) === typed[j]
  let start = 0
  while (start < most && same(start, start)) start++
  let end = 0
  while (end < most - start && same(old.length - 1 - end, typed.length - 1 - end)) end++
  const lineBreak = old.find((c) => /[\r\n]/.test(c)) ?? "\n"
  const edited =
    old.slice(0, start).join("") +
    typed.slice(start, typed.length - end).replaceAll("\n", lineBreak) +
    old.slice(old.length - end).join("")
  // A "\r" that now stands before a "\n" would make one line break of two.
  return textareaValue(edited) === typed ? edited : typed
}
