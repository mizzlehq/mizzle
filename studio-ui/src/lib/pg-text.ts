// Text the Studio sends for a cell. No browser globals here: `node --test` imports it.
import type { Column } from "./api"

const pgQuote = (text: string) => `"${text.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`

/**
 * A JSON array's text as a PostgreSQL array literal, or null when it is not one. Read from
 * the text itself, not JSON.parse: that turned 9007199254740993 into 9007199254740992 and
 * 1.0000000000000001 into 1 (B04). Numbers and objects keep the digits the user typed.
 */
export function jsonArrayToPg(text: string): string | null {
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
  const value = (): string => {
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
          items.push(value())
          space()
          if (text[i] === ",") i++
          else if (text[i] === "]") {
            i++
            return `{${items.join(",")}}`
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
        const token = /^(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)/.exec(text.slice(i))
        if (token === null) throw new SyntaxError("not a JSON value")
        i += token[0].length
        return token[0] === "null" ? "NULL" : pgQuote(token[0])
      }
    }
  }
  try {
    const literal = value()
    space()
    return i === text.length ? literal : null
  } catch {
    return null
  }
}

/** Convert what the user typed into the text form the server casts to the column type. */
export function toDbText(column: Column, text: string): string {
  if (column.type.endsWith("[]")) {
    const trimmed = text.trim()
    if (trimmed.startsWith("[")) {
      // Not JSON: the array's own text, "[0:1]={5,6}" with its bounds (S6-4).
      return jsonArrayToPg(trimmed) ?? text
    }
  }
  return text
}
