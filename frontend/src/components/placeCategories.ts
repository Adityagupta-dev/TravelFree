import type { PlaceCategory } from '../types/api'

export const placeCategoryOrder: PlaceCategory[] = [
  'fuel', 'restaurant', 'cafe', 'viewpoint', 'historical_attraction',
  'natural_attraction', 'tourist_attraction',
]

export const placeCategoryLabels: Record<PlaceCategory, string> = {
  fuel: 'Fuel',
  restaurant: 'Restaurants',
  cafe: 'Cafes',
  viewpoint: 'Viewpoints',
  historical_attraction: 'Historical attractions',
  natural_attraction: 'Natural attractions',
  tourist_attraction: 'Tourist attractions',
}
