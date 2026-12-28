import { useRef, useState } from 'react'
import TripPlannerForm from '../components/TripPlannerForm'
import TripResultsPanel from '../components/TripResultsPanel'
import type { ExplanationState } from '../components/ItineraryPanel'
import { planTrip, requestTripExplanation } from '../services/tripService'
import type { PlaceCategory, TripPlanResponse } from '../types/api'
import type { TripFormData } from '../types/trip'

const allCategoriesVisible: Record<PlaceCategory, boolean> = {
  fuel: true,
  restaurant: true,
  cafe: true,
  viewpoint: true,
  historical_attraction: true,
  natural_attraction: true,
  tourist_attraction: true,
}

interface PlannedTrip {
  details: TripFormData
  response: TripPlanResponse
}

export default function HomePage() {
  const [plannedTrip, setPlannedTrip] = useState<PlannedTrip | null>(null)
  const [requestError, setRequestError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [selectedPlaceId, setSelectedPlaceId] = useState<string | null>(null)
  const [visibleCategories, setVisibleCategories] = useState({ ...allCategoriesVisible })
  const requestInFlight = useRef(false)
  const explanationRequest = useRef<AbortController | null>(null)
  const [explanation, setExplanation] = useState<ExplanationState>('idle')
  const trip = plannedTrip?.response
  const contextId = trip?.explanation_context_id
  const validContext = typeof contextId === 'string' && /^[A-Za-z0-9_-]{43}$/.test(contextId)

  function clearResults() {
    explanationRequest.current?.abort()
    explanationRequest.current = null
    setExplanation('idle')
    setPlannedTrip(null)
    setRequestError(null)
    setSelectedPlaceId(null)
  }

  async function generateExplanation() {
    if (!validContext || explanationRequest.current) return
    const controller = new AbortController()
    explanationRequest.current = controller
    setExplanation('loading')
    try {
      const outcome = await requestTripExplanation({ explanation_context_id: contextId }, controller.signal)
      if (!controller.signal.aborted) setExplanation(outcome)
    } catch {
      if (!controller.signal.aborted) setExplanation('failed')
    } finally {
      if (explanationRequest.current === controller) explanationRequest.current = null
    }
  }

  async function handleSubmit(details: TripFormData) {
    if (requestInFlight.current) return
    requestInFlight.current = true
    setLoading(true)
    clearResults()
    setVisibleCategories({ ...allCategoriesVisible })
    try {
      const response = await planTrip(details)
      setPlannedTrip({ details, response })
    } catch (error) {
      setRequestError(error instanceof Error ? error.message : 'Trip planning failed. Please try again.')
    } finally {
      requestInFlight.current = false
      setLoading(false)
    }
  }

  function selectItineraryStop(stopId: string) {
    const stop = trip?.itinerary.stops.find((candidate) => candidate.stop_id === stopId)
    if (stop && !visibleCategories[stop.category]) {
      setVisibleCategories((current) => ({ ...current, [stop.category]: true }))
    }
    setSelectedPlaceId(stopId)
  }

  return (
    <main className="flex min-h-0 min-w-0 flex-1 flex-col gap-3 px-4 py-3 sm:px-6">
      <h1 className="sr-only">Plan your next drive</h1>
      <div className="shrink-0 rounded-xl border border-[#d9dfd4] bg-white p-3 shadow-sm lg:max-h-[45dvh] lg:overflow-y-auto">
        <TripPlannerForm loading={loading} onEdit={clearResults} onSubmit={handleSubmit} />
        {requestError && <p role="alert" className="mt-2 text-sm wrap-anywhere text-red-700">{requestError}</p>}
      </div>
      <TripResultsPanel
        trip={trip}
        explanation={explanation}
        onGenerateExplanation={validContext ? generateExplanation : undefined}
        loading={loading}
        visibleCategories={visibleCategories}
        onCategoryVisibilityChange={(category, visible) => {
          setVisibleCategories((current) => ({ ...current, [category]: visible }))
        }}
        selectedPlaceId={selectedPlaceId}
        onSelectedPlaceChange={setSelectedPlaceId}
        onSelectStop={selectItineraryStop}
      />
    </main>
  )
}
