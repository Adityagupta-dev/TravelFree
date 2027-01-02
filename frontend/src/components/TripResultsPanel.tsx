import { useMemo, useState } from 'react'
import type { PlaceCategory, RouteResult, TripPlanResponse } from '../types/api'
import FuelPanel from './FuelPanel'
import ItineraryPanel, { type ExplanationState } from './ItineraryPanel'
import PlacesExplorer from './PlacesExplorer'
import type { ExplorerEntry } from './PlacesExplorer'
import { placeCategoryLabels, placeCategoryOrder } from './placeCategories'
import { prepareTripMapData } from './tripMapData'
import TripMap from './TripMap'

const views = ['Itinerary', 'Fuel', 'Places'] as const
type View = typeof views[number]

interface TripResultsPanelProps {
  trip?: TripPlanResponse
  explanation: ExplanationState
  onGenerateExplanation?: () => void
  loading: boolean
  visibleCategories: Record<PlaceCategory, boolean>
  onCategoryVisibilityChange: (category: PlaceCategory, visible: boolean) => void
  selectedPlaceId: string | null
  onSelectedPlaceChange: (stopId: string | null) => void
  onSelectStop: (stopId: string) => void
}

export default function TripResultsPanel({
  trip,
  explanation,
  onGenerateExplanation,
  loading,
  visibleCategories,
  onCategoryVisibilityChange,
  selectedPlaceId,
  onSelectedPlaceChange,
  onSelectStop,
}: TripResultsPanelProps) {
  const data = useMemo(() => trip && prepareTripMapData(trip), [trip])

  const [activeView, setActiveView] = useState<View>('Itinerary')
  // HomePage clears the previous trip on edits and before each request.
  if (!trip && activeView !== 'Itinerary') setActiveView('Itinerary')

  function selectMarker(stopId: string | null) {
    if (stopId !== null && trip) {
      if (data?.mappedFuelStops.some(({ station }) => station.stop_id === stopId)) {
        setActiveView('Fuel')
      } else if (trip.itinerary.stops.some((stop) => stop.stop_id === stopId)) {
        setActiveView('Itinerary')
      } else {
        setActiveView('Places')
      }
    }
    onSelectedPlaceChange(stopId)
  }

  function selectExplorerEntry(entry: ExplorerEntry) {
    if (!visibleCategories[entry.category]) {
      onCategoryVisibilityChange(entry.category, true)
    }
    onSelectedPlaceChange(entry.stopId)
  }

  function toggleCategory(category: PlaceCategory) {
    const becomingVisible = !visibleCategories[category]
    onCategoryVisibilityChange(category, becomingVisible)
    if (!becomingVisible && data?.explorerEntries.some((entry) =>
      entry.stopId === selectedPlaceId && entry.category === category)) {
      onSelectedPlaceChange(null)
    }
  }

  return (
    <div className="grid min-h-0 min-w-0 flex-1 grid-cols-1 gap-4 text-sm text-[#50655e] lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)] lg:grid-rows-1">
      <div className="flex min-h-0 min-w-0 flex-col">
        {data && (
          <div
            role="group"
            aria-label="Place category filters"
            className="mb-2 flex w-full min-w-0 shrink-0 flex-nowrap gap-1.5 overflow-x-auto overscroll-x-contain scroll-px-1 p-1 [scrollbar-color:#8ba68e_transparent] [scrollbar-width:thin]"
          >
            {placeCategoryOrder.map((category) => {
              const isActive = visibleCategories[category]
              return (
                <button
                  key={category}
                  type="button"
                  aria-pressed={isActive}
                  onClick={() => toggleCategory(category)}
                  className={`min-h-10 shrink-0 rounded-full border px-2.5 py-1 text-sm font-medium whitespace-nowrap transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] lg:min-h-8 ${isActive ? 'border-[#153c38] bg-[#153c38] text-white' : 'border-[#cbd5c9] bg-white text-[#50655e]'}`}
                >
                  {placeCategoryLabels[category]}{' '}
                  <span className={isActive ? 'text-[#d7edaa]' : 'text-[#193b36]'}>
                    ({data.placeCounts[category]})
                  </span>
                </button>
              )
            })}
          </div>
        )}
        <TripMap
          geometry={data?.drive?.geometry ?? trip?.route.geometry}
          mappedFuelStops={data?.mappedFuelStops ?? []}
          mappedPlaces={data?.mappedPlaces ?? []}
          visibleCategories={visibleCategories}
          selectedPlaceId={selectedPlaceId}
          onSelectedPlaceChange={selectMarker}
        />
      </div>
      <section
        aria-label="Trip results"
        className="flex min-h-0 min-w-0 flex-col rounded-xl border border-[#d9dfd4] bg-white p-4 wrap-anywhere"
      >
        <div role="status" className="shrink-0 lg:max-h-[45%] lg:overflow-y-auto">
          {trip ? (
            <RouteOverview trip={trip} drive={data?.drive ?? null} />
          ) : (
            <p>{loading ? 'Planning your trip…' : 'Plan a trip to see your route, fuel stops and itinerary.'}</p>
          )}
        </div>
        {trip && data && (
          <>
            <ResultTabs activeView={activeView} onChange={setActiveView} />
            <div
              key={activeView}
              role="tabpanel"
              id="trip-view"
              aria-labelledby={`trip-tab-${activeView}`}
              tabIndex={0}
              className="mt-4 min-h-0 min-w-0 px-1 pb-1 lg:overflow-y-auto"
            >
              {activeView === 'Itinerary' && (
                <ItineraryPanel
                  itinerary={trip.itinerary}
                  explanation={explanation}
                  onGenerateExplanation={onGenerateExplanation}
                  selectedStopId={selectedPlaceId}
                  onSelectStop={onSelectStop}
                />
              )}
              {activeView === 'Fuel' && (
                <FuelPanel
                  status={trip.fuel_plan_status}
                  analysis={trip.fuel_analysis}
                  selectedPlaceId={selectedPlaceId}
                  onSelect={(stopId) => {
                    if (!visibleCategories.fuel) onCategoryVisibilityChange('fuel', true)
                    onSelectedPlaceChange(stopId)
                  }}
                />
              )}
              {activeView === 'Places' && (
                <PlacesExplorer
                  entries={data.explorerEntries}
                  visibleCategories={visibleCategories}
                  selectedPlaceId={selectedPlaceId}
                  onSelect={selectExplorerEntry}
                />
              )}
            </div>
          </>
        )}
      </section>
    </div>
  )
}

function ResultTabs({ activeView, onChange }: { activeView: View; onChange: (view: View) => void }) {
  return (
    <div role="tablist" aria-label="Trip views" className="mt-3 grid shrink-0 grid-cols-3 rounded-xl bg-[#edf3ed] p-1">
      {views.map((view, index) => (
        <button
          key={view}
          type="button"
          role="tab"
          id={`trip-tab-${view}`}
          aria-selected={activeView === view}
          aria-controls="trip-view"
          tabIndex={activeView === view ? 0 : -1}
          onClick={() => onChange(view)}
          onKeyDown={(event) => {
            let next: number
            switch (event.key) {
              case 'ArrowLeft': next = (index + views.length - 1) % views.length; break
              case 'ArrowRight': next = (index + 1) % views.length; break
              case 'Home': next = 0; break
              case 'End': next = views.length - 1; break
              default: return
            }
            event.preventDefault()
            onChange(views[next])
            document.getElementById(`trip-tab-${views[next]}`)?.focus()
          }}
          className={`rounded-lg py-2 font-semibold focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${activeView === view ? 'bg-[#153c38] text-white' : 'text-[#193b36] hover:bg-[#dce9dc]'}`}
        >
          {view}
        </button>
      ))}
    </div>
  )
}

type OverviewProps = { trip: TripPlanResponse; drive: RouteResult | null }

function CombinedRoute({ trip, drive }: OverviewProps) {
  const details = trip.combined_route
  if (!details || trip.combined_route_status === 'not_assessed') return null
  const { fuel_assumptions: fuel, recovery_attempts: attempts, removed_stops: removed } = details
  const verified = trip.combined_route_status === 'verified'
  const reserve = fuel.reserve_fraction.toLocaleString(undefined, { style: 'percent', maximumFractionDigits: 2 })

  return (
    <details className="mt-2 rounded-lg bg-[#edf3ed] px-3 py-2 text-sm text-[#193b36]">
      <summary className="cursor-pointer font-semibold focus-visible:outline-2">
        {drive ? `On map · With stops · ${drive.distance_km.toFixed(1)} km · ${Math.round(drive.duration_minutes)} min driving · Reserve verified`
          : verified ? 'Combined map and driving time unavailable' : 'With stops · Below fuel reserve'}
        <span className="ml-2 text-xs font-medium underline">Fuel assumptions{attempts > 0 && ' and changes'}</span>
      </summary>
      {attempts > 0 && (
        <p className="mt-2">
          {attempts} route adjustment{attempts === 1 ? '' : 's'} tried.{' '}
          {verified && removed.length > 0
            ? <>Removed {removed.map(stop => stop.name?.trim() || 'Unnamed stop').join(', ')}.</>
            : 'Original stops retained.'}
        </p>
      )}
      <p className="mt-2 tabular-nums">
        Starting fuel {fuel.initial_fuel_l} L · Tank {fuel.tank_capacity_l} L · {fuel.mileage_kmpl} km/L
        {' '}· Reserve {reserve} ({fuel.reserve_l.toLocaleString(undefined, { maximumFractionDigits: 3 })} L)
      </p>
      <p className="mt-1">
        Assumes a full refill at each required fuel stop.{' '}
        {fuel.optional_refills_included ? 'Optional refills included.' : 'Optional refills excluded.'}
        {' '}Check fuel availability before travelling.
      </p>
      <p className="mt-1">Driving time excludes time spent at stops. Optional refills are outside the combined route.</p>
    </details>
  )
}

function RouteOverview({ trip, drive }: OverviewProps) {
  const fuelWarnings = [...new Set([...trip.fuel_analysis.warnings, ...trip.warnings])]
  const fuel = {
    complete: trip.combined_route_status === 'not_assessed' ? 'Fuel-only route verified' : 'Fuel legs verified',
    not_required: trip.combined_route_status === 'not_assessed' ? 'Base route needs no refill' : 'No refill needed',
    partial: 'Partial fuel plan',
    unavailable: 'Fuel plan unavailable', unsupported: 'Unsupported fuel type',
  }[trip.fuel_plan_status]
  const visits = {
    selected: 'Stops selected', no_candidates: 'No candidates', no_eligible_stops: 'No eligible stops',
    unavailable: 'Itinerary unavailable',
  }[trip.itinerary_status]

  return (
    <>
      <h2 className="text-base font-bold text-[#193b36]">
        {trip.combined_route_status === 'incomplete' ? 'Review fuel plan' : fuel} &middot; {visits}
      </h2>
      <p className="text-sm">
        {trip.validation_status === 'repaired' && !trip.combined_route?.removed_stops.length && 'Recommendations corrected. '}
        {trip.validation_status === 'invalid' && 'Plan verification incomplete. '}
        {trip.combined_route_status === 'not_assessed' && 'Fuel range with sightseeing detours has not been assessed.'}
        {trip.combined_route_status === 'incomplete' && !trip.combined_route && 'Combined route incomplete.'}
      </p>
      <p className="mt-1 tabular-nums">
        Base route{!drive && ' (on map)'} · {trip.route.distance_km.toFixed(1)} km · {Math.round(trip.route.duration_minutes)} min
        {trip.places_discovery_status === 'available' && (
          <> · {trip.fuel_analysis.recommended_stops.length} recommended fuel stop{trip.fuel_analysis.recommended_stops.length !== 1 && 's'}</>
        )}
      </p>
      <CombinedRoute trip={trip} drive={drive} />
      {trip.places_discovery_status === 'available'
        && trip.places.length === 0
        && trip.itinerary.stops.length === 0 && (
        <p className="mt-2 text-sm text-[#50655e]">
          Place discovery completed, but no mapped places were found for this route.
        </p>
      )}
      {fuelWarnings.length > 0 && (
        <ul className="mt-2 list-disc space-y-1 rounded-md border-l-4 border-amber-500 bg-amber-50 py-2 pr-3 pl-6 text-[13px] leading-5 text-amber-950 marker:text-amber-700">
          {fuelWarnings.map((warning) => <li key={warning}>{warning}</li>)}
        </ul>
      )}
    </>
  )
}
