import type { FuelAnalysis, TripPlanResponse } from '../types/api'

interface FuelPanelProps {
  status: TripPlanResponse['fuel_plan_status']
  analysis: FuelAnalysis
  selectedPlaceId: string | null
  onSelect: (stopId: string) => void
}

export default function FuelPanel({ status, analysis, selectedPlaceId, onSelect }: FuelPanelProps) {
  return (
    <section aria-labelledby="fuel-heading">
      <h2 id="fuel-heading" className="text-base font-bold text-[#193b36]">Fuel stops</h2>
      <p className="mt-1 font-medium">{{
        complete: 'The measured fuel legs reach the destination assuming full refills.',
        not_required: 'The direct route needs no refill.',
        partial: 'Only the listed legs were verified. Further refuelling may be necessary.',
        unavailable: 'No complete fuel plan could be established.',
        unsupported: 'Litre-based estimates are unavailable for this fuel type.',
      }[status]}</p>
      {status !== 'unsupported' && <p className="mt-1">
        The base route requires{' '}
        <strong className="font-semibold text-[#193b36] tabular-nums">
          {analysis.additional_fuel_required_l.toLocaleString(undefined, { maximumFractionDigits: 2 })} L
        </strong>{' '}
        of additional fuel to finish with the required reserve.
      </p>}
      {analysis.recommended_stops.length > 0 && (
        <p className="mt-1 text-sm">Station arrival estimates exclude sightseeing detours.</p>
      )}
      {analysis.recommended_stops.length === 0 ? (
        <p className="mt-3">No fuel stop recommendations are available for this trip.</p>
      ) : (
        <>
          <p className="mt-2 text-xs">Verify that each station offers your fuel type before relying on it.</p>
          <ol className="mt-3 grid grid-cols-1 gap-3">
            {analysis.recommended_stops.map((stop) => {
              const selected = selectedPlaceId === stop.station.stop_id
              return (
                <li key={stop.station.stop_id}>
                  <button
                    type="button"
                    aria-pressed={selected}
                    onClick={() => onSelect(stop.station.stop_id)}
                    className={`w-full rounded-xl border p-3 text-left transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${selected ? 'border-[#153c38] bg-[#dce9dc]' : 'border-[#d9dfd4] bg-white hover:border-[#8ba68e]'}`}
                  >
                    <span className="flex items-start justify-between gap-2 font-semibold text-[#193b36]">
                      <span className="text-base leading-5">{stop.station.name?.trim() || 'Unnamed fuel station'}</span>
                      <span className="shrink-0 rounded-full bg-[#edf3ed] px-2 py-1 text-xs">
                        {stop.stop_kind === 'required' ? 'Required' : 'Optional'}
                      </span>
                    </span>
                    <span className="mt-3 grid grid-cols-2 gap-3 border-t border-[#e0e5dc] pt-2 text-xs">
                      <span>
                        Route progress
                        <span className="block text-sm font-semibold text-[#193b36] tabular-nums">{stop.route_progress_km.toFixed(1)} km</span>
                      </span>
                      <span>
                        Estimated arrival fuel
                        <span className="block text-sm font-semibold text-[#193b36] tabular-nums">{stop.fuel_on_arrival_l.toFixed(1)} L</span>
                      </span>
                      <span>
                        Detour
                        <span className="block text-sm font-semibold text-[#193b36] tabular-nums">{stop.detour_distance_km.toFixed(1)} km</span>
                      </span>
                      <span>
                        Extra driving time
                        <span className="block text-sm font-semibold text-[#193b36] tabular-nums">{(stop.detour_duration_seconds / 60).toFixed(1)} min</span>
                      </span>
                    </span>
                    {stop.refill_assumption && <span className="mt-3 block text-xs">{stop.refill_assumption}</span>}
                    {stop.reason && <span className="mt-2 block border-t border-[#e0e5dc] pt-2">{stop.reason}</span>}
                  </button>
                </li>
              )
            })}
          </ol>
        </>
      )}
    </section>
  )
}
