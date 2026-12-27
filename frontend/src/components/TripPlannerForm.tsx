import { useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { defaultTripValues, toTripFormData, validateTripForm } from '../forms/tripForm'
import { planTrip } from '../services/tripService'
import ItineraryPanel from './ItineraryPanel'
import TripMap from './TripMap'
import type { PlaceCategory, TripPlanResponse } from '../types/api'
import type { FuelType, TripFormValues } from '../types/trip'

type TextFieldName = Exclude<keyof TripFormValues, 'fuelType'>

const allCategoriesVisible: Record<PlaceCategory, boolean> = {
  fuel: true,
  restaurant: true,
  cafe: true,
  viewpoint: true,
  historical_attraction: true,
  natural_attraction: true,
  tourist_attraction: true,
}

interface FieldProps {
  name: TextFieldName
  label: string
  value: string
  unit?: string
  error?: string
  onChange: (name: TextFieldName, value: string) => void
}

function FormField({ name, label, value, unit, error, onChange }: FieldProps) {
  return (
    <div>
      <label htmlFor={name} className="mb-2 block text-sm font-semibold text-[#193b36]">
        {label}
      </label>
      <div className="relative">
        <input
          id={name}
          name={name}
          type={unit ? 'number' : 'text'}
          min={unit ? 0 : undefined}
          step={unit ? 'any' : undefined}
          value={value}
          onChange={(event) => onChange(name, event.target.value)}
          aria-invalid={Boolean(error)}
          aria-describedby={error ? `${name}-error` : undefined}
          className={`w-full rounded-xl border bg-[#fcfcf8] px-4 py-3 text-[#193b36] outline-none focus:ring-2 focus:ring-[#52715e] ${unit ? 'pr-20' : ''} ${error ? 'border-red-600' : 'border-[#cbd5c9]'}`}
        />
        {unit && <span className="pointer-events-none absolute inset-y-0 right-4 flex items-center text-sm text-[#50655e]">{unit}</span>}
      </div>
      {error && <p id={`${name}-error`} className="mt-1 text-sm text-red-700">{error}</p>}
    </div>
  )
}

export default function TripPlannerForm() {
  const [values, setValues] = useState<TripFormValues>({ ...defaultTripValues })
  const [submitted, setSubmitted] = useState(false)
  const [trip, setTrip] = useState<TripPlanResponse | null>(null)
  const [requestError, setRequestError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [selectedPlaceId, setSelectedPlaceId] = useState<string | null>(null)
  const [visibleCategories, setVisibleCategories] = useState({ ...allCategoriesVisible })
  const requestInFlight = useRef(false)
  const errors = submitted ? validateTripForm(values) : {}
  // The API also includes a general fuel-estimate disclaimer in top-level warnings.
  const fuelWarnings = trip ? [...new Set([
    ...trip.fuel_analysis.warnings,
    ...trip.warnings.filter((warning) =>
      warning !== 'Fuel figures are estimates; actual mileage varies with conditions.' &&
      !(trip.places_discovery_status === 'unavailable' &&
        warning === 'Place discovery is unavailable. Fuel-stop recommendations cannot be established from mapped stations. Verify fuel availability before travelling.'),
    ),
  ])] : []

  function updateField(name: TextFieldName, value: string) {
    setValues((previous) => ({ ...previous, [name]: value }))
    setTrip(null)
    setRequestError(null)
    setSelectedPlaceId(null)
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (requestInFlight.current) return
    setSubmitted(true)
    const validation = validateTripForm(values)
    const firstInvalid = Object.keys(validation)[0]
    if (firstInvalid) {
      const field = event.currentTarget.elements.namedItem(firstInvalid)
      if (field instanceof HTMLElement) field.focus()
      setTrip(null)
      return
    }
    requestInFlight.current = true
    setLoading(true)
    setTrip(null)
    setSelectedPlaceId(null)
    setVisibleCategories({ ...allCategoriesVisible })
    setRequestError(null)
    try {
      setTrip(await planTrip(toTripFormData(values)))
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
    <form noValidate onSubmit={handleSubmit} className="rounded-3xl border border-[#d9dfd4] bg-white p-6 shadow-sm sm:p-9">
      <fieldset disabled={loading}>
        <legend className="text-xl font-bold tracking-tight">Trip details</legend>
        <p className="mt-1 text-sm text-[#50655e]">Enter the start and end of your drive.</p>
        <div className="mt-5 grid gap-5 sm:grid-cols-2">
          <FormField name="origin" label="Origin" value={values.origin} error={errors.origin} onChange={updateField} />
          <FormField name="destination" label="Destination" value={values.destination} error={errors.destination} onChange={updateField} />
        </div>
      </fieldset>

      <fieldset disabled={loading} className="mt-8 border-t border-[#e0e5dc] pt-7">
        <legend className="float-left mb-1 w-full text-xl font-bold tracking-tight">Vehicle details</legend>
        <p className="clear-both text-sm text-[#50655e]">Use your vehicle’s usual mileage and current fuel level.</p>
        <div className="mt-5 grid gap-5 sm:grid-cols-2">
          <div>
            <label htmlFor="fuelType" className="mb-2 block text-sm font-semibold">Fuel type</label>
            <select
              id="fuelType"
              name="fuelType"
              value={values.fuelType}
              onChange={(event) => {
                setValues((previous) => ({ ...previous, fuelType: event.target.value as FuelType }))
                setTrip(null)
                setRequestError(null)
                setSelectedPlaceId(null)
              }}
              className="w-full rounded-xl border border-[#cbd5c9] bg-[#fcfcf8] px-4 py-3 outline-none focus:ring-2 focus:ring-[#52715e]"
            >
              <option value="petrol">Petrol</option>
              <option value="diesel">Diesel</option>
              <option value="cng">CNG</option>
            </select>
          </div>
          <FormField name="mileage" label="Mileage" unit="km/l" value={values.mileage} error={errors.mileage} onChange={updateField} />
          <FormField name="tankCapacity" label="Tank capacity" unit="litres" value={values.tankCapacity} error={errors.tankCapacity} onChange={updateField} />
          <FormField name="currentFuel" label="Current fuel" unit="litres" value={values.currentFuel} error={errors.currentFuel} onChange={updateField} />
        </div>
      </fieldset>

      <div className="mt-8 border-t border-[#e0e5dc] pt-6">
        <button disabled={loading} type="submit" className="w-full rounded-xl bg-[#153c38] px-6 py-3.5 font-semibold text-white transition hover:bg-[#24554c] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] disabled:cursor-wait disabled:opacity-70 sm:w-auto">
          {loading ? 'Planning your trip…' : 'Plan my trip'}
        </button>
        {requestError && <p role="alert" className="mt-4 text-sm text-red-700">{requestError}</p>}
        <div role="status" className="text-sm text-[#50655e]">
          {trip && (
            <section className="mt-5 rounded-xl bg-[#f6f5ef] p-4">
              <h2 className="font-semibold text-[#193b36]">
                {trip.places_discovery_status === 'unavailable'
                  ? 'Route ready'
                  : fuelWarnings.length > 0 ? 'Trip plan has limitations' : 'Trip plan ready'}
              </h2>
              <p className="mt-1">
                {trip.route.distance_km.toFixed(1)} km · {Math.round(trip.route.duration_minutes)} min
                {trip.places_discovery_status === 'available' && (
                  <> · {trip.fuel_analysis.recommended_stops.length} recommended fuel stops</>
                )}
              </p>
              <TripMap
                geometry={trip.route.geometry}
                fuelStops={trip.fuel_analysis.recommended_stops}
                places={trip.places}
                itineraryStops={trip.itinerary.stops}
                visibleCategories={visibleCategories}
                onCategoryVisibilityChange={(category, visible) => {
                  setVisibleCategories((current) => ({ ...current, [category]: visible }))
                }}
                selectedPlaceId={selectedPlaceId}
                onSelectedPlaceChange={setSelectedPlaceId}
              />
              <ItineraryPanel
                itinerary={trip.itinerary}
                aiExplanation={trip.ai_explanation}
                selectedStopId={selectedPlaceId}
                onSelectStop={selectItineraryStop}
              />
              {trip.places_discovery_status === 'available'
                && trip.places.length === 0
                && trip.itinerary.stops.length === 0 && (
                <p className="mt-3 rounded-lg border border-[#d9dfd4] bg-white p-3 text-sm text-[#50655e]">
                  Place discovery completed, but no mapped places were found for this route.
                </p>
              )}
              <p className="mt-2">
                Additional fuel required to complete the journey while retaining reserve:{' '}
                {trip.fuel_analysis.additional_fuel_required_l.toLocaleString(undefined, { maximumFractionDigits: 2 })} L
              </p>
              {trip.places_discovery_status === 'unavailable' && (
                <p role="alert" className="mt-3 rounded-lg border border-amber-300 bg-amber-50 p-3 text-amber-950">
                  Place discovery is unavailable. Fuel-stop recommendations cannot be established from mapped stations.
                  Verify fuel availability before travelling.
                </p>
              )}
              {fuelWarnings.length > 0 && (
                <ul className="mt-3 list-disc space-y-1 rounded-lg border border-amber-300 bg-amber-50 p-3 pl-7 text-amber-950">
                  {fuelWarnings.map((warning) => <li key={warning}>{warning}</li>)}
                </ul>
              )}
            </section>
          )}
        </div>
      </div>
    </form>
  )
}
