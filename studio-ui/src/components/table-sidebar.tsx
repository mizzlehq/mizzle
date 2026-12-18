import { cn } from "cn"
import {
  DatabaseIcon,
  GitForkIcon,
  PlusIcon,
  RefreshCwIcon,
  SearchIcon,
  TableIcon,
  TerminalIcon,
} from "lucide-react"
import { useMemo, useState } from "react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { ScrollArea } from "@/components/ui/scroll-area"
import { type TableInfo, tableKey } from "@/lib/api"

export type View = "table" | "sql" | "diagram"

type Props = {
  tables: TableInfo[]
  selected: string | null
  view: View
  readOnly: boolean
  onSelect: (key: string) => void
  onOpenSql: () => void
  onOpenDiagram: () => void
  onRefresh: () => void
  onCreateTable: () => void
}

export function TableSidebar({
  tables,
  selected,
  view,
  readOnly,
  onSelect,
  onOpenSql,
  onOpenDiagram,
  onRefresh,
  onCreateTable,
}: Props) {
  const [search, setSearch] = useState("")
  const groups = useMemo(() => {
    const needle = search.trim().toLowerCase()
    const bySchema = new Map<string, TableInfo[]>()
    for (const table of tables) {
      if (needle && !table.name.toLowerCase().includes(needle)) continue
      bySchema.set(table.schema, [...(bySchema.get(table.schema) ?? []), table])
    }
    return [...bySchema.entries()].sort(([a], [b]) => a.localeCompare(b))
  }, [tables, search])

  return (
    <aside className="bg-sidebar text-sidebar-foreground flex w-64 shrink-0 flex-col border-r">
      <div className="flex items-center gap-2 px-4 py-3">
        <DatabaseIcon className="text-muted-foreground size-4" />
        <span className="font-heading font-semibold">mizzle studio</span>
        {readOnly && (
          <Badge variant="secondary" className="ml-auto">
            read-only
          </Badge>
        )}
      </div>
      <div className="flex gap-1 px-3 pb-2">
        <div className="relative flex-1">
          <SearchIcon className="text-muted-foreground pointer-events-none absolute top-1/2 left-2 size-3.5 -translate-y-1/2" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search tables"
            aria-label="Search tables"
            className="pl-7"
          />
        </div>
        <Button variant="ghost" size="icon" onClick={onRefresh} aria-label="Reload tables">
          <RefreshCwIcon />
        </Button>
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <nav className="px-2 pb-2">
          {groups.map(([schema, items]) => (
            <div key={schema} className="mb-2">
              <div className="text-muted-foreground px-2 py-1 text-xs font-medium tracking-wide uppercase">
                {schema}
              </div>
              {items.map((table) => {
                const key = tableKey(table)
                const active = view === "table" && key === selected
                return (
                  <button
                    key={key}
                    type="button"
                    onClick={() => onSelect(key)}
                    aria-current={active ? "page" : undefined}
                    className={cn(
                      "hover:bg-sidebar-accent flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-sm",
                      active && "bg-sidebar-accent text-sidebar-accent-foreground font-medium"
                    )}
                  >
                    <TableIcon className="text-muted-foreground size-3.5 shrink-0" />
                    <span className="truncate">{table.name}</span>
                  </button>
                )
              })}
            </div>
          ))}
          {groups.length === 0 && (
            <p className="text-muted-foreground px-2 py-4 text-sm">No tables found.</p>
          )}
        </nav>
      </ScrollArea>
      <div className="border-t p-2">
        <Button
          variant="ghost"
          className="w-full justify-start"
          onClick={onCreateTable}
          disabled={readOnly}
        >
          <PlusIcon />
          New table
        </Button>
        <Button
          variant={view === "diagram" ? "secondary" : "ghost"}
          className="w-full justify-start"
          onClick={onOpenDiagram}
        >
          <GitForkIcon />
          Schema diagram
        </Button>
        <Button
          variant={view === "sql" ? "secondary" : "ghost"}
          className="w-full justify-start"
          onClick={onOpenSql}
        >
          <TerminalIcon />
          SQL console
        </Button>
      </div>
    </aside>
  )
}
