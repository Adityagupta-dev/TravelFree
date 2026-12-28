import { useState } from 'react'
import type { FormEvent } from 'react'
import { defaultTripValues, toTripFormData, validateTripForm } from '../forms/tripForm'
import type { FuelType, TripFormData, TripFormValues } from '../types/trip'

type TextFieldName = Exclude<keyof TripFormValues, 'fuelType'>

interface TripPlannerFormProps {
  loading: boolean
  onEdit: () => void
  onSubmit: (details: TripFormData) => void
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
      <label htmlFor={name} className="mb-1 block text-sm font-semibold text-[#193b36]">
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
          className={`w-full rounded-xl border bg-[#fcfcf8] px-3 py-2 text-[#193b36] outline-none focus:ring-2 focus:ring-[#52715e] ${unit ? 'pr-14' : ''} ${error ? 'border-red-600' : 'border-[#cbd5c9]'}`}
        />
        {unit && <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-xs text-[#50655e]">{unit}</span>}
      </div>
      {error && <p id={`${name}-error`} className="mt-1 text-sm text-red-700">{error}</p>}
    </div>
  )
}

export default function TripPlannerForm({ loading, onEdit, onSubmit }: TripPlannerFormProps) {
  const [values, setValues] = useState<TripFormValues>({ ...defaultTripValues })
  const [submitted, setSubmitted] = useState(false)
  const errors = submitted ? validateTripForm(values) : {}

  function updateField(name: TextFieldName, value: string) {
    setValues((previous) => ({ ...previous, [name]: value }))
    onEdit()
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (loading) return
    setSubmitted(true)
    const validation = validateTripForm(values)
    const firstInvalid = Object.keys(validation)[0]
    if (firstInvalid) {
      const field = event.currentTarget.elements.namedItem(firstInvalid)
      if (field instanceof HTMLElement) field.focus()
      onEdit()
      return
    }
    onSubmit(toTripFormData(values))
  }

  return (
    <form noValidate onSubmit={handleSubmit} className="grid gap-3 lg:grid-cols-[minmax(0,2.5fr)_minmax(0,4fr)_auto]">
      <fieldset disabled={loading} className="min-w-0">
        <legend className="sr-only">Trip details</legend>
        <div className="grid gap-3 sm:grid-cols-2">
          <FormField name="origin" label="Origin" value={values.origin} error={errors.origin} onChange={updateField} />
          <FormField name="destination" label="Destination" value={values.destination} error={errors.destination} onChange={updateField} />
        </div>
      </fieldset>

      <fieldset disabled={loading} className="min-w-0">
        <legend className="sr-only">Vehicle details</legend>
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div>
            <label htmlFor="fuelType" className="mb-1 block text-sm font-semibold">Fuel type</label>
            <select
              id="fuelType"
              name="fuelType"
              value={values.fuelType}
              onChange={(event) => {
                setValues((previous) => ({ ...previous, fuelType: event.target.value as FuelType }))
                onEdit()
              }}
              className="w-full rounded-xl border border-[#cbd5c9] bg-[#fcfcf8] px-3 py-2 outline-none focus:ring-2 focus:ring-[#52715e]"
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

      <div className="lg:pt-6">
        <button disabled={loading} type="submit" className="w-full rounded-xl bg-[#153c38] min-h-[2.625rem] px-4 py-2 text-sm font-semibold text-white transition hover:bg-[#24554c] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] disabled:cursor-wait disabled:opacity-70 sm:w-auto">
          {loading ? 'Planning your trip…' : 'Plan my trip'}
        </button>
      </div>
    </form>
  )
}
