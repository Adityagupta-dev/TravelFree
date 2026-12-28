import type { Itinerary, TripExplanationResult } from '../types/api'
import { placeCategoryLabels } from './placeCategories'

interface ItineraryPanelProps {
  itinerary: Itinerary
  aiExplanation?: TripExplanationResult | null
  selectedStopId: string | null
  onSelectStop: (stopId: string) => void
}

function formatMinutes(seconds: number): string {
  const minutes = seconds / 60
  const formatted = Math.abs(minutes).toFixed(1)
  return minutes < 0 ? `−${formatted} min` : `${formatted} min`
}

export default function ItineraryPanel({
  itinerary,
  aiExplanation,
  selectedStopId,
  onSelectStop,
}: ItineraryPanelProps) {
  const stops = [...itinerary.stops].sort(
    (first, second) => first.sequence - second.sequence || first.stop_id.localeCompare(second.stop_id),
  )
  const summary = itinerary.summary.trim() || (stops.length
    ? 'Detours are measured per stop. The combined detour has not been evaluated.'
    : 'No non-fuel itinerary stops are available for this route.')
  const aiSummary = aiExplanation?.summary?.trim()
  const explanations = new Map(
    (aiExplanation?.stop_explanations ?? []).map((item) => [item.stop_id, item.explanation.trim()]),
  )

  return (
    <section aria-labelledby="itinerary-heading">
      <h2 id="itinerary-heading" className="text-base font-bold text-[#193b36]">
        Suggested itinerary
      </h2>
      <p className="mt-1 text-sm text-[#50655e]">
        {summary}
      </p>
      {aiSummary && (
        <section aria-label="AI trip summary" className="mt-3 rounded-lg bg-[#edf3ed] px-3 py-2.5">
          <h3 className="text-xs font-semibold text-[#285d49]">AI trip summary</h3>
          <p className="mt-1 text-sm text-[#50655e]">{aiSummary}</p>
        </section>
      )}
      {stops.length > 0 && (
        <ol className="mt-3 grid grid-cols-1 gap-3">
          {stops.map((stop) => (
            <li key={stop.stop_id}>
              <button
                type="button"
                aria-pressed={selectedStopId === stop.stop_id}
                onClick={() => onSelectStop(stop.stop_id)}
                className={`w-full rounded-xl border p-3 text-left transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${selectedStopId === stop.stop_id ? 'border-[#153c38] bg-[#dce9dc]' : 'border-[#d9dfd4] bg-white hover:border-[#8ba68e]'}`}
              >
                <span className="flex items-center gap-3">
                  <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[#153c38] text-sm font-bold text-white">
                    {stop.sequence}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block text-base leading-5 font-semibold text-[#193b36]">
                      {stop.name?.trim() || 'Unnamed place'}
                    </span>
                    <span className="mt-0.5 block text-xs text-[#50655e]">
                      {placeCategoryLabels[stop.category]}
                    </span>
                  </span>
                </span>
                <span className="mt-3 grid grid-cols-2 gap-3 border-t border-[#e0e5dc] pt-2 text-xs">
                  <span>
                    Detour
                    <span className="block text-sm font-semibold text-[#193b36] tabular-nums">
                      {stop.detour_distance_km !== null && Number.isFinite(stop.detour_distance_km)
                        ? `${stop.detour_distance_km.toFixed(1)} km`
                        : 'Unavailable'}
                    </span>
                  </span>
                  <span>
                    {stop.detour_duration_seconds !== null && stop.detour_duration_seconds < 0
                      ? 'Driving time change'
                      : 'Extra driving time'}
                    <span className="block text-sm font-semibold text-[#193b36] tabular-nums">
                      {stop.detour_duration_seconds !== null && Number.isFinite(stop.detour_duration_seconds)
                        ? formatMinutes(stop.detour_duration_seconds)
                        : 'Unavailable'}
                    </span>
                  </span>
                </span>
                {explanations.get(stop.stop_id) && (
                  <span className="mt-3 block border-l-2 border-[#8ba68e] pl-3 text-sm text-[#50655e]">
                    <span className="block text-xs font-semibold text-[#285d49]">AI explanation</span>
                    <span className="mt-1 block">{explanations.get(stop.stop_id)}</span>
                  </span>
                )}
              </button>
            </li>
          ))}
        </ol>
      )}
    </section>
  )
}
