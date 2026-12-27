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
  const aiSummary = aiExplanation?.summary?.trim()
  const explanations = new Map(
    (aiExplanation?.stop_explanations ?? []).map((item) => [item.stop_id, item.explanation.trim()]),
  )

  return (
    <section
      aria-labelledby="itinerary-heading"
      className="mt-4 rounded-xl border border-[#b9cbbd] bg-[#edf3ed] p-4 sm:p-5"
    >
      <h2 id="itinerary-heading" className="text-lg font-bold text-[#193b36]">
        Suggested itinerary
      </h2>
      <p className="mt-1 text-sm text-[#50655e]">
        {itinerary.summary.trim() || 'No non-fuel itinerary stops are available.'}
      </p>
      {aiSummary && (
        <section aria-label="AI trip summary" className="mt-3 rounded-lg border border-[#cbd5c9] bg-[#f8f7f1] px-3 py-3">
          <h3 className="text-sm font-semibold text-[#193b36]">AI trip summary</h3>
          <p className="mt-1 text-sm text-[#50655e]">{aiSummary}</p>
        </section>
      )}
      <p className="mt-2 text-xs text-[#50655e]">
        Each stop’s detour is measured independently. The combined detour for this multi-stop itinerary has not been evaluated.
      </p>

      {stops.length === 0 ? (
        <p className="mt-4 rounded-lg border border-[#d9dfd4] bg-white px-3 py-3 text-sm text-[#50655e]">
          No non-fuel itinerary stops are available for this route.
        </p>
      ) : (
        <ol className="mt-4 grid gap-3 sm:grid-cols-2">
          {stops.map((stop) => (
            <li key={stop.stop_id}>
              <button
                type="button"
                aria-pressed={selectedStopId === stop.stop_id}
                onClick={() => onSelectStop(stop.stop_id)}
                className={`h-full w-full rounded-lg border px-4 py-3 text-left transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${selectedStopId === stop.stop_id ? 'border-[#153c38] bg-[#dce9dc]' : 'border-[#d9dfd4] bg-white hover:border-[#8ba68e]'}`}
              >
                <span className="flex items-start gap-3">
                  <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[#153c38] text-sm font-bold text-white">
                    {stop.sequence}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-semibold text-[#193b36]">
                      {stop.name?.trim() || 'Unnamed place'}
                    </span>
                    <span className="mt-0.5 block text-sm text-[#50655e]">
                      {placeCategoryLabels[stop.category]}
                    </span>
                  </span>
                </span>
                <span className="mt-3 grid gap-1 border-t border-[#e0e5dc] pt-2 text-sm text-[#193b36]">
                  <span>
                    Individual detour distance:{' '}
                    {stop.detour_distance_km !== null && Number.isFinite(stop.detour_distance_km)
                      ? `${stop.detour_distance_km.toFixed(1)} km`
                      : 'Unavailable'}
                  </span>
                  <span>
                    {stop.detour_duration_seconds !== null && stop.detour_duration_seconds < 0
                      ? 'Driving-time difference: '
                      : 'Additional driving time: '}
                    {stop.detour_duration_seconds !== null && Number.isFinite(stop.detour_duration_seconds)
                      ? formatMinutes(stop.detour_duration_seconds)
                      : 'Unavailable'}
                  </span>
                </span>
                {explanations.get(stop.stop_id) && (
                  <span className="mt-3 block rounded-lg border border-[#d9dfd4] bg-[#f6f5ef] px-3 py-2 text-sm text-[#50655e]">
                    <span className="block font-semibold text-[#193b36]">AI explanation</span>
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
