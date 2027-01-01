import type { Itinerary, TripExplanationResponse } from '../types/api'
import { placeCategoryLabels } from './placeCategories'

export type ExplanationState = 'idle' | 'loading' | 'failed' | TripExplanationResponse

interface ItineraryPanelProps {
  itinerary: Itinerary
  explanation: ExplanationState
  onGenerateExplanation?: () => void
  selectedStopId: string | null
  onSelectStop: (stopId: string) => void
}

function explanationMessage(state: ExplanationState) {
  if (state === 'failed') return 'Could not load the AI explanation. Please try again.'
  if (typeof state === 'string') return null
  if (state.reason === 'invalid_model_output') return 'The AI explanation could not be validated. Please try again.'
  if (state.status === 'invalid') return 'This trip reference is invalid or expired. Plan the trip again to get an explanation.'
  if (state.status === 'rate_limited') {
    return state.reason === 'daily_budget_exhausted'
      ? 'TravelFree has reached its daily AI limit. The limit resets at midnight UTC.'
      : 'The AI provider is limiting requests. Please try again later.'
  }
  if (state.status === 'unavailable') {
    if (state.reason === 'invalid_model' || state.reason === 'provider_authentication') {
      return 'The AI provider configuration needs attention. Your trip plan is still available.'
    }
    if (state.reason === 'disabled') return 'AI explanations are disabled for this installation. Your trip plan is still available.'
    if (state.reason === 'provider_not_configured') return 'The AI provider has not been configured. Your trip plan is still available.'
    if (state.reason === 'generation_in_progress') return 'An explanation is already in progress. Try again shortly.'
    if (state.reason === 'provider_timeout') return 'The AI request timed out. Please try again.'
    return 'AI explanations are currently unavailable. Please try again later.'
  }
  return null
}

function formatMinutes(seconds: number): string {
  const minutes = seconds / 60
  const formatted = Math.abs(minutes).toFixed(1)
  return minutes < 0 ? `−${formatted} min` : `${formatted} min`
}

export default function ItineraryPanel({
  itinerary,
  explanation,
  onGenerateExplanation,
  selectedStopId,
  onSelectStop,
}: ItineraryPanelProps) {
  const stops = [...itinerary.stops].sort(
    (first, second) => first.sequence - second.sequence || first.stop_id.localeCompare(second.stop_id),
  )
  const summary = itinerary.summary.trim() || (stops.length
    ? 'Detours are measured per stop. The combined detour has not been evaluated.'
    : 'No non-fuel itinerary stops are available for this route.')
  const outcome = typeof explanation === 'object' ? explanation : null
  const aiExplanation = outcome?.status === 'generated' || outcome?.status === 'cached'
    ? outcome.ai_explanation : null
  const aiSummary = aiExplanation?.summary.trim()
  const generating = explanation === 'loading'
  const needsNewPlan = outcome?.reason === 'context_invalid' || outcome?.reason === 'context_unavailable'
  const message = onGenerateExplanation
    ? explanationMessage(explanation)
    : 'No explanation reference is available for this trip. Plan the trip again to request one.'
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
      <div className="mt-3" aria-live="polite">
        {aiSummary ? (
          <section aria-label="AI trip summary" className="rounded-lg bg-[#edf3ed] px-3 py-2.5">
            <h3 className="text-xs font-semibold text-[#285d49]">AI trip summary</h3>
            <p className="mt-1 text-sm text-[#50655e]">{aiSummary}</p>
          </section>
        ) : (
          <>
            <button
              type="button"
              disabled={!onGenerateExplanation || generating || needsNewPlan}
              onClick={onGenerateExplanation}
              aria-describedby={message ? 'explanation-message' : undefined}
              className="min-h-10 rounded-lg bg-[#153c38] px-3 py-2 text-sm font-semibold text-white hover:bg-[#285d49] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] disabled:cursor-not-allowed disabled:bg-[#edf3ed] disabled:text-[#50655e]"
            >
              {generating ? 'Generating AI explanation…' : 'Generate AI explanation'}
            </button>
            {message && <p id="explanation-message" className="mt-2 text-sm text-[#50655e]">{message}</p>}
          </>
        )}
      </div>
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
