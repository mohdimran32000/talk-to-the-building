import type { Building } from '@/lib/api'

interface BuildingPickerProps {
  buildings: Building[]
  selected: string[]
  // true once the chat has a message: the set is fixed for the life of the chat
  locked: boolean
  // true while the chat's choice is being saved or the chat created: the boxes wait, briefly
  busy?: boolean
  onChange: (selected: string[]) => void
}

/** One tick box per building. Disabled once the chat has a message, and while a choice is saving. */
export default function BuildingPicker({ buildings, selected, locked, busy = false, onChange }: BuildingPickerProps) {
  const toggle = (id: string, checked: boolean) => {
    // keep the list's own order so the set reads the same however it was ticked
    const next = buildings.map((b) => b.id).filter((x) => (x === id ? checked : selected.includes(x)))
    onChange(next)
  }

  return (
    <div
      className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border/60 px-3 py-1.5 text-xs"
      data-testid="building-picker"
      role="group"
      aria-label="Buildings"
    >
      <span className="text-muted-foreground">Buildings</span>
      {buildings.length === 0 && <span className="text-muted-foreground">none available</span>}
      {buildings.map((b) => (
        <label
          key={b.id}
          className={`flex items-center gap-1.5 ${locked || busy ? 'cursor-not-allowed text-muted-foreground' : 'cursor-pointer'}`}
        >
          <input
            type="checkbox"
            checked={selected.includes(b.id)}
            disabled={locked || busy}
            onChange={(e) => toggle(b.id, e.target.checked)}
          />
          {b.name}
        </label>
      ))}
      {locked && buildings.length > 0 && (
        <span className="ml-auto text-[10px] text-muted-foreground">
          fixed once a chat has a message - open a new chat to change
        </span>
      )}
    </div>
  )
}
