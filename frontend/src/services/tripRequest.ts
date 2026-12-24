import type { TripPlanRequest } from '../types/api'
import type { TripFormData } from '../types/trip'

export function toTripPlanRequest(form: TripFormData): TripPlanRequest {
  return {
    origin: form.origin,
    destination: form.destination,
    vehicle: {
      type: 'car',
      fuel_type: form.fuelType,
      mileage_kmpl: form.mileage,
      tank_capacity_l: form.tankCapacity,
      current_fuel_l: form.currentFuel,
    },
  }
}