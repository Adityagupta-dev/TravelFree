import type { FuelStopResult, PlaceCategory } from '../types/api'
import { placeCategoryLabels, placeCategoryOrder } from './placeCategories'

export interface ExplorerEntry {
  stopId: string
  name: string | null
  category: PlaceCategory
  stopKind?: FuelStopResult['stop_kind']
  routeProgressKm?: number
  detourDistanceKm?: number
}

interface PlacesExplorerProps {
  entries: ExplorerEntry[]
  visibleCategories: Record<PlaceCategory, boolean>
  selectedPlaceId: string | null
  onSelect: (entry: ExplorerEntry) => void
}

export default function PlacesExplorer({
  entries,
  visibleCategories,
  selectedPlaceId,
  onSelect,
}: PlacesExplorerProps) {
  return (
    <aside
      aria-label="Places Explorer"
      className="min-w-0"
    >
      <h2 className="pb-3 text-base font-bold text-[#193b36]">Places Explorer</h2>
      {placeCategoryOrder.map((category) => {
        const categoryEntries = entries.filter((entry) => entry.category === category)
        return (
          <section key={category} className="grid grid-cols-1 gap-2 border-t border-[#e0e5dc] py-3">
            <h3 className="flex items-center justify-between text-sm font-semibold text-[#193b36]">
              <span>{placeCategoryLabels[category]}</span>
              <span className="rounded-full bg-[#edf3ed] px-2 py-0.5 text-xs text-[#50655e]">
                {categoryEntries.length}
              </span>
            </h3>
            {categoryEntries.map((entry) => {
              const selected = selectedPlaceId === entry.stopId
              const hiddenOnMap = !visibleCategories[category]
              return (
                <button
                  key={entry.stopId}
                  type="button"
                  aria-pressed={selected}
                  onClick={() => onSelect(entry)}
                  className={`block w-full rounded-xl border px-3 py-2.5 text-left transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${selected ? 'border-[#153c38] bg-[#dce9dc]' : 'border-[#d9dfd4] bg-white hover:border-[#8ba68e]'} ${hiddenOnMap ? 'text-[#50655e]' : 'text-[#193b36]'}`}
                >
                  <span className="block text-sm font-semibold">
                    {entry.name?.trim() || 'Unnamed place'}
                  </span>
                  <span className="mt-0.5 block text-xs text-[#50655e]">
                    {placeCategoryLabels[entry.category]}
                    {entry.stopKind && ` · ${entry.stopKind === 'required' ? 'Required' : 'Optional'}`}
                    {hiddenOnMap && ' · Select to show on map'}
                  </span>
                  {(Number.isFinite(entry.routeProgressKm) || Number.isFinite(entry.detourDistanceKm)) && (
                    <span className="mt-1 block text-xs text-[#50655e] tabular-nums">
                      {Number.isFinite(entry.routeProgressKm)
                        && `Route progress: ${entry.routeProgressKm?.toFixed(1)} km`}
                      {Number.isFinite(entry.routeProgressKm) && Number.isFinite(entry.detourDistanceKm) && ' · '}
                      {Number.isFinite(entry.detourDistanceKm)
                        && `Detour: ${entry.detourDistanceKm?.toFixed(1)} km`}
                    </span>
                  )}
                </button>
              )
            })}
          </section>
        )
      })}
    </aside>
  )
}
