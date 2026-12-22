import { cn } from "cn"
import {
  ArrowDownIcon,
  ArrowUpIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  DownloadIcon,
  FilterIcon,
  PlusIcon,
  RefreshCwIcon,
  Trash2Icon,
  XIcon,
} from "lucide-react"
import { useCallback, useMemo, useState } from "react"
import { toast } from "sonner"
import { RowDialog } from "@/components/row-dialog"
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { useReload } from "@/hooks/use-reload"
import {
  api,
  editedText,
  editText,
  enteredText,
  type Filter,
  type FilterOp,
  filterValue,
  formatValue,
  type Row,
  type TableInfo,
  textareaValue,
  toDbText,
} from "@/lib/api"
import { isEnter } from "@/lib/utils"

const PAGE_SIZE = 50

const OPS: { value: FilterOp; label: string; needsValue: boolean }[] = [
  { value: "eq", label: "=", needsValue: true },
  { value: "ne", label: "≠", needsValue: true },
  { value: "lt", label: "<", needsValue: true },
  { value: "lte", label: "≤", needsValue: true },
  { value: "gt", label: ">", needsValue: true },
  { value: "gte", label: "≥", needsValue: true },
  { value: "ilike", label: "contains", needsValue: true },
  { value: "is_null", label: "is null", needsValue: false },
  { value: "is_not_null", label: "is not null", needsValue: false },
]

// S11: the edit carries the row's primary key, not just its index, so a save can
// never land on whatever row now sits at that index after a reload.
type Editing = { row: number; key: Row; column: string; text: string; wasNull: boolean }

/** The cell editor starts with the caret after its text. */
function focusEnd(editor: HTMLTextAreaElement | null) {
  editor?.focus()
  editor?.setSelectionRange(editor.value.length, editor.value.length)
}

function parseJson(text: string, fallback: () => unknown): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return fallback()
  }
}

function keyOf(table: TableInfo, row: Row): Row {
  return Object.fromEntries((table.primary_key?.columns ?? []).map((c) => [c, row[c]]))
}

function FilterBar({
  table,
  filters,
  onChange,
}: {
  table: TableInfo
  filters: Filter[]
  onChange: (filters: Filter[]) => void
}) {
  const columns = Object.keys(table.columns)
  const [column, setColumn] = useState(columns[0] ?? "")
  const [op, setOp] = useState<FilterOp>("eq")
  const [value, setValue] = useState("")
  const needsValue = OPS.find((o) => o.value === op)?.needsValue ?? true

  const add = () => {
    if (!column || (needsValue && value === "")) return
    const composite = table.read_only?.includes(column)
    onChange([
      ...filters,
      needsValue
        ? { column, op, value: filterValue(table.columns[column], op, value, composite) }
        : { column, op },
    ])
    setValue("")
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <Select
        value={column}
        onValueChange={(v) => setColumn(String(v))}
        items={columns.map((c) => ({ label: c, value: c }))}
      >
        <SelectTrigger size="sm" aria-label="Filter column">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {columns.map((c) => (
            <SelectItem key={c} value={c}>
              {c}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <Select
        value={op}
        onValueChange={(v) => setOp(v as FilterOp)}
        items={OPS.map((o) => ({ label: o.label, value: o.value }))}
      >
        <SelectTrigger size="sm" aria-label="Filter operator">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {OPS.map((o) => (
            <SelectItem key={o.value} value={o.value}>
              {o.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {needsValue && (
        <Input
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => isEnter(e) && add()}
          placeholder="value"
          aria-label="Filter value"
          className="h-7 w-40"
        />
      )}
      <Button size="sm" variant="outline" onClick={add}>
        <FilterIcon />
        Add filter
      </Button>
      {filters.map((f, i) => (
        <Badge key={i} variant="secondary" className="gap-1">
          {f.column} {OPS.find((o) => o.value === f.op)?.label} {f.value ?? ""}
          <button
            type="button"
            aria-label="Remove filter"
            onClick={() => onChange(filters.filter((_, j) => j !== i))}
          >
            <XIcon className="size-3" />
          </button>
        </Badge>
      ))}
    </div>
  )
}

export function DataGrid({ table, readOnly }: { table: TableInfo; readOnly: boolean }) {
  const [rows, setRows] = useState<Row[]>([])
  const [rowKeys, setRowKeys] = useState<Row[] | undefined>()
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const [order, setOrder] = useState<{ column: string; dir: "asc" | "desc" } | null>(null)
  const [filters, setFilters] = useState<Filter[]>([])
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [editing, setEditing] = useState<Editing | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  const columns = useMemo(() => Object.values(table.columns), [table])
  const editable = !readOnly && table.primary_key !== null

  const load = useCallback(
    async (signal: AbortSignal) => {
      setLoading(true)
      try {
        const data = await api.rows(
          table,
          {
            limit: PAGE_SIZE,
            offset,
            order: order?.column,
            dir: order?.dir,
            filters,
          },
          signal
        )
        if (signal.aborted) return
        if (data.rows.length === 0 && offset > 0) {
          // S4-12: the page is past the end (its rows were deleted): show the last page.
          setOffset(Math.max(0, Math.floor((data.total - 1) / PAGE_SIZE) * PAGE_SIZE))
          return
        }
        setRows(data.rows)
        setRowKeys(data.keys)
        setTotal(data.total)
        setSelected(new Set())
        setEditing(null) // S11: the open editor's row index no longer means the same row
        setError(null)
      } catch (e) {
        if (signal.aborted) return
        setError(e instanceof Error ? e.message : String(e))
      } finally {
        if (!signal.aborted) setLoading(false)
      }
    },
    [table, offset, order, filters]
  )

  const reload = useReload(load)

  const sortBy = (column: string) => {
    setOffset(0)
    setOrder((current) =>
      current?.column !== column
        ? { column, dir: "asc" }
        : current.dir === "asc"
          ? { column, dir: "desc" }
          : null
    )
  }

  const saveEdit = async (value: string | null) => {
    if (!editing) return
    const column = table.columns[editing.column]
    try {
      const original = rows[editing.row]?.[editing.column]
      // S4-8: an array or composite cell is to_jsonb's JSON; send it parsed and the server
      // reads it back into the column type. (JSON columns arrive as text, not objects.)
      const text =
        value === null
          ? null
          : typeof original === "object" &&
              original !== null &&
              !(column.base_type ?? column.type).endsWith("[]")
            ? parseJson(value, () => toDbText(column, value))
            : // An array as text: JSON.parse would round its big numbers (B04).
              toDbText(column, value)
      await api.update(table, editing.key, {
        [editing.column]: text,
      })
      setEditing(null)
      // A change can affect ordering, filter membership or trigger-generated values.
      reload()
      toast.success("Row updated")
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e))
    }
  }

  const deleteSelected = async () => {
    try {
      const keys = [...selected].map((i) => rowKeys?.[i] ?? keyOf(table, rows[i]))
      const { deleted } = await api.remove(table, keys)
      toast.success(`Deleted ${deleted} row${deleted === 1 ? "" : "s"}`)
      setConfirmDelete(false)
      reload()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e))
    }
  }

  const download = async (format: "csv" | "json") => {
    try {
      const blob = await api.export(
        table,
        { order: order?.column, dir: order?.dir, filters },
        format
      )
      const url = URL.createObjectURL(blob)
      const link = document.createElement("a")
      link.href = url
      link.download = `${table.schema}.${table.name}.${format}`
      link.click()
      URL.revokeObjectURL(url)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e))
    }
  }

  const allSelected = rows.length > 0 && selected.size === rows.length

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center gap-2 border-b px-4 py-2">
        <FilterBar
          table={table}
          filters={filters}
          onChange={(f) => {
            setOffset(0)
            setFilters(f)
          }}
        />
        <div className="ml-auto flex items-center gap-2">
          {editable && selected.size > 0 && (
            <Button size="sm" variant="destructive" onClick={() => setConfirmDelete(true)}>
              <Trash2Icon />
              Delete {selected.size}
            </Button>
          )}
          {!readOnly && (
            <Button size="sm" onClick={() => setAdding(true)}>
              <PlusIcon />
              Add row
            </Button>
          )}
          <Button size="sm" variant="outline" onClick={() => void download("csv")}>
            <DownloadIcon />
            CSV
          </Button>
          <Button size="sm" variant="outline" onClick={() => void download("json")}>
            <DownloadIcon />
            JSON
          </Button>
          <Button size="icon-sm" variant="ghost" onClick={reload} aria-label="Reload rows">
            <RefreshCwIcon className={cn(loading && "animate-spin")} />
          </Button>
        </div>
      </div>

      {error && (
        <div role="alert" className="bg-destructive/10 text-destructive border-b px-4 py-2 text-sm">
          {error}
        </div>
      )}
      {!readOnly && table.primary_key === null && (
        <div className="bg-muted text-muted-foreground border-b px-4 py-2 text-xs">
          This table has no primary key, so rows cannot be edited or deleted here. Use the SQL
          console.
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-auto">
        <Table className="font-mono text-xs">
          <TableHeader className="bg-background sticky top-0 z-10">
            <TableRow>
              {editable && (
                <TableHead className="w-8">
                  <Checkbox
                    checked={allSelected}
                    onCheckedChange={(checked) =>
                      setSelected(checked ? new Set(rows.map((_, i) => i)) : new Set())
                    }
                    aria-label="Select all rows"
                  />
                </TableHead>
              )}
              {columns.map((c) => (
                <TableHead key={c.name}>
                  <button
                    type="button"
                    onClick={() => sortBy(c.name)}
                    disabled={table.unsortable?.includes(c.name)}
                    className="inline-flex items-center gap-1 font-sans font-medium disabled:cursor-default"
                    title={c.type}
                  >
                    {c.name}
                    <span className="text-muted-foreground font-normal">{c.type}</span>
                    {order?.column === c.name &&
                      (order.dir === "asc" ? (
                        <ArrowUpIcon className="size-3" />
                      ) : (
                        <ArrowDownIcon className="size-3" />
                      ))}
                  </button>
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((row, i) => (
              <TableRow key={i} data-state={selected.has(i) ? "selected" : undefined}>
                {editable && (
                  <TableCell>
                    <Checkbox
                      checked={selected.has(i)}
                      onCheckedChange={(checked) =>
                        setSelected((current) => {
                          const next = new Set(current)
                          if (checked) next.add(i)
                          else next.delete(i)
                          return next
                        })
                      }
                      aria-label={`Select row ${i + 1}`}
                    />
                  </TableCell>
                )}
                {columns.map((c) => {
                  const value = row[c.name]
                  const isEditing = editing?.row === i && editing.column === c.name
                  return (
                    <TableCell
                      key={c.name}
                      className="max-w-80 truncate"
                      title={formatValue(value)}
                      onDoubleClick={() =>
                        editable &&
                        !isEditing &&
                        !table.read_only?.includes(c.name) &&
                        setEditing({
                          row: i,
                          key: rowKeys?.[i] ?? keyOf(table, row),
                          column: c.name,
                          text: editText(value),
                          wasNull: value === null || value === undefined,
                        })
                      }
                    >
                      {isEditing ? (
                        <div className="flex items-center gap-1">
                          <Textarea
                            ref={focusEnd}
                            rows={1}
                            value={textareaValue(editing.text)}
                            onChange={(e) =>
                              setEditing({
                                ...editing,
                                text: editedText(editing.text, e.target.value),
                              })
                            }
                            onKeyDown={(e) => {
                              if (isEnter(e) && !e.shiftKey) {
                                e.preventDefault()
                                void saveEdit(enteredText(editing.wasNull, editing.text))
                              }
                              if (e.key === "Escape") setEditing(null)
                            }}
                            placeholder={editing.wasNull ? "NULL" : undefined}
                            aria-label={`Edit ${c.name}`}
                            className="max-h-60 min-h-7 min-w-40 py-1 font-mono text-xs"
                          />
                          {!c.not_null && (
                            <Button size="xs" variant="outline" onClick={() => void saveEdit(null)}>
                              NULL
                            </Button>
                          )}
                        </div>
                      ) : value === null || value === undefined ? (
                        <span className="text-muted-foreground italic">NULL</span>
                      ) : (
                        formatValue(value)
                      )}
                    </TableCell>
                  )
                })}
              </TableRow>
            ))}
            {rows.length === 0 && !loading && (
              <TableRow>
                <TableCell
                  colSpan={columns.length + (editable ? 1 : 0)}
                  className="text-muted-foreground py-10 text-center font-sans"
                >
                  No rows.
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </div>

      <div className="text-muted-foreground flex items-center gap-2 border-t px-4 py-2 text-sm">
        {editable && (
          <span>Double-click a cell to edit it. Enter saves, Shift + Enter adds a line.</span>
        )}
        <span className="ml-auto">
          {total === 0 ? "0 rows" : `${offset + 1}–${offset + rows.length} of ${total}`}
        </span>
        <Button
          size="icon-sm"
          variant="outline"
          disabled={offset === 0}
          onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
          aria-label="Previous page"
        >
          <ChevronLeftIcon />
        </Button>
        <Button
          size="icon-sm"
          variant="outline"
          disabled={offset + PAGE_SIZE >= total}
          onClick={() => setOffset(offset + PAGE_SIZE)}
          aria-label="Next page"
        >
          <ChevronRightIcon />
        </Button>
      </div>

      <RowDialog
        table={table}
        open={adding}
        onOpenChange={setAdding}
        onCreated={() => {
          setAdding(false)
          reload()
        }}
      />
      <AlertDialog open={confirmDelete} onOpenChange={setConfirmDelete}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              Delete {selected.size} row{selected.size === 1 ? "" : "s"}?
            </AlertDialogTitle>
            <AlertDialogDescription>
              This permanently deletes the rows from {table.name}. It cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <Button variant="destructive" onClick={() => void deleteSelected()}>
              Delete
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
