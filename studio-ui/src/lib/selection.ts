// Which table and schema the shell shows. No browser globals here: `node --test` imports it.

/** The schema a new table goes in: the open table's, else this Studio's first (H23). */
export function newTableSchema(schemas: string[], open: { schema: string } | null): string {
  return open && schemas.includes(open.schema) ? open.schema : (schemas[0] ?? "public")
}

/** The selected table, or the first one when it is gone (dropped in the Structure tab). */
export function keptSelection(current: string | null, keys: string[]): string | null {
  return current !== null && keys.includes(current) ? current : (keys[0] ?? null)
}
