export type FuelType = 'petrol' | 'diesel' | 'cng'

// Keep numeric inputs as strings while editing so an empty field stays empty.
export interface TripFormValues {
  origin: string
  destination: string
  fuelType: FuelType
  mileage: string
  tankCapacity: string
  currentFuel: string
}

export interface TripFormData {
  origin: string
  destination: string
  fuelType: FuelType
  mileage: number
  tankCapacity: number
  currentFuel: number
}

export type TripFormErrors = Partial<Record<keyof TripFormValues, string>>