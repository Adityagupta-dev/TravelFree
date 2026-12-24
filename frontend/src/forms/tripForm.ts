import type { TripFormData, TripFormErrors, TripFormValues } from '../types/trip'

export const defaultTripValues: TripFormValues = {
  origin: 'Mumbai',
  destination: 'Panaji',
  fuelType: 'petrol',
  mileage: '15',
  tankCapacity: '45',
  currentFuel: '20',
}

function readNumber(value: string): number | null {
  if (!value.trim()) return null
  const number = Number(value)
  return Number.isFinite(number) ? number : null
}

export function validateTripForm(values: TripFormValues): TripFormErrors {
  const errors: TripFormErrors = {}
  if (!values.origin.trim()) errors.origin = 'Enter an origin.'
  if (!values.destination.trim()) errors.destination = 'Enter a destination.'

  const mileage = readNumber(values.mileage)
  const capacity = readNumber(values.tankCapacity)
  const fuel = readNumber(values.currentFuel)

  if (mileage === null || mileage <= 0) errors.mileage = 'Enter a mileage greater than 0.'
  if (capacity === null || capacity <= 0) errors.tankCapacity = 'Enter a tank capacity greater than 0.'
  if (fuel === null || fuel < 0) {
    errors.currentFuel = 'Enter a fuel amount of 0 litres or more.'
  } else if (capacity !== null && capacity > 0 && fuel > capacity) {
    errors.currentFuel = 'Current fuel cannot exceed tank capacity.'
  }
  return errors
}

// Call only after validation succeeds.
export function toTripFormData(values: TripFormValues): TripFormData {
  return {
    origin: values.origin.trim(),
    destination: values.destination.trim(),
    fuelType: values.fuelType,
    mileage: Number(values.mileage),
    tankCapacity: Number(values.tankCapacity),
    currentFuel: Number(values.currentFuel),
  }
}