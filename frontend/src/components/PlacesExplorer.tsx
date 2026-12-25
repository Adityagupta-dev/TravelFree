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
      className="max-h-[25rem] overflow-y-auto rounded-xl border border-[#d9dfd4] bg-[#f8f7f1] p-3 sm:max-h-[28rem] lg:max-h-[36rem]"
    >
      <h2 className="px-2 pb-2 text-lg font-bold text-[#193b36]">Places Explorer</h2>
      {placeCategoryOrder.map((category) => {
        const categoryEntries = entries.filter((entry) => entry.category === category)
        return (
          <section key={category} className="border-t border-[#e0e5dc] py-2">
            <h3 className="flex items-center justify-between px-2 py-1 text-sm font-semibold text-[#193b36]">
              <span>{placeCategoryLabels[category]}</span>
              <span className="rounded-full bg-white px-2 py-0.5 text-xs text-[#50655e]">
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
                  className={`mb-1 block w-full rounded-lg border px-3 py-2 text-left transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${selected ? 'border-[#153c38] bg-[#e6eee6]' : 'border-transparent bg-white hover:border-[#cbd5c9]'} ${hiddenOnMap ? 'text-[#738078]' : 'text-[#193b36]'}`}
                >
                  <span className="block truncate text-sm font-semibold">
                    {entry.name?.trim() || 'Unnamed place'}
                  </span>
                  <span className="mt-0.5 block text-xs text-[#50655e]">
                    {placeCategoryLabels[entry.category]}
                    {entry.stopKind && ` · ${entry.stopKind === 'required' ? 'Required' : 'Optional'}`}
                    {hiddenOnMap && ' · Select to show on map'}
                  </span>
                  {(Number.isFinite(entry.routeProgressKm) || Number.isFinite(entry.detourDistanceKm)) && (
                    <span className="mt-1 block text-xs text-[#50655e]">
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
