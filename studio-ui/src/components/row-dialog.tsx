import { useState } from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Textarea } from "@/components/ui/textarea"
import { api, newRow, type TableInfo } from "@/lib/api"
import { isEnter } from "@/lib/utils"

type Props = {
  table: TableInfo
  open: boolean
  onOpenChange: (open: boolean) => void
  onCreated: () => void
}

export function RowDialog({ table, open, onOpenChange, onCreated }: Props) {
  // A Map: a plain object read values["__proto__"] as its prototype (F44).
  const [values, setValues] = useState(new Map<string, string>())
  const [saving, setSaving] = useState(false)
  const columns = Object.values(table.columns).filter((column) => !column.generated)

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    // A second Enter, also while the dialog closes, must not add another row.
    if (saving || !open) return
    setSaving(true)
    try {
      await api.insert(table, newRow(columns, values))
      toast.success("Row added")
      setValues(new Map())
      onCreated()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <form onSubmit={(e) => void submit(e)}>
          <DialogHeader>
            <DialogTitle>Add row to {table.name}</DialogTitle>
            <DialogDescription>
              Leave a field empty to use its default. Arrays and JSON take JSON text. Shift + Enter
              adds a line.
            </DialogDescription>
          </DialogHeader>
          <div className="my-4 grid max-h-[60vh] gap-3 overflow-y-auto pr-1">
            {columns.map((column) => (
              <label key={column.name} className="grid gap-1 text-sm">
                <span className="flex items-baseline gap-2">
                  <span className="font-medium">{column.name}</span>
                  <span className="text-muted-foreground font-mono text-xs">{column.type}</span>
                  {column.not_null &&
                    column.default === null &&
                    !column.auto_id &&
                    !column.identity &&
                    !column.type.endsWith("serial") && (
                      <span className="text-destructive text-xs">required</span>
                    )}
                </span>
                <Textarea
                  rows={1}
                  value={values.get(column.name) ?? ""}
                  onChange={(e) => setValues(new Map(values).set(column.name, e.target.value))}
                  onKeyDown={(e) => {
                    if (!isEnter(e) || e.shiftKey) return
                    e.preventDefault()
                    e.currentTarget.form?.requestSubmit()
                  }}
                  placeholder={
                    column.auto_id || column.identity
                      ? "Assigned automatically"
                      : column.default
                        ? `default: ${column.default}`
                        : ""
                  }
                  className="max-h-60 min-h-8 py-1.5 font-mono text-xs"
                />
              </label>
            ))}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={saving}>
              {saving ? "Saving…" : "Add row"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
