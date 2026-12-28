import type { ItineraryCategory, PlaceCategory, PlaceResult, TripPlanResponse } from '../types/api'
import type { ExplorerEntry } from './PlacesExplorer'
import { placeCategoryOrder } from './placeCategories'

export type MapPlace = PlaceResult & { category: ItineraryCategory; sequence?: number }

const placeCategories = placeCategoryOrder.filter(
  (category): category is ItineraryCategory => category !== 'fuel',
)

export function isValidLatLon(latitude: number, longitude: number) {
  return Number.isFinite(latitude) && latitude >= -90 && latitude <= 90
    && Number.isFinite(longitude) && longitude >= -180 && longitude <= 180
}

export function prepareTripMapData(trip: TripPlanResponse) {
  const sequences = new Map(trip.itinerary.stops.map((stop) => [stop.stop_id, stop.sequence]))
  const mappedPlaces: MapPlace[] = []
  const seenPlaceIds = new Set<string>()
  for (const place of [...trip.places, ...trip.itinerary.stops]) {
    const { stop_id, name, category, latitude, longitude } = place
    if (category === 'fuel' || !placeCategories.includes(category)
      || !isValidLatLon(latitude, longitude) || seenPlaceIds.has(stop_id)) continue
    seenPlaceIds.add(stop_id)
    mappedPlaces.push({ stop_id, name, category, latitude, longitude, sequence: sequences.get(stop_id) })
  }

  const seenFuelIds = new Set<string>()
  const mappedFuelStops = trip.fuel_analysis.recommended_stops.filter(({ station }) => {
    const { stop_id, latitude, longitude } = station
    if (!isValidLatLon(latitude, longitude) || seenFuelIds.has(stop_id)) return false
    seenFuelIds.add(stop_id)
    return true
  })

  const explorerEntries: ExplorerEntry[] = [
    ...mappedPlaces.map((place) => ({
      stopId: place.stop_id,
      name: place.name,
      category: place.category,
    })),
    ...mappedFuelStops.map((stop) => ({
      stopId: stop.station.stop_id,
      name: stop.station.name,
      category: 'fuel' as const,
      stopKind: stop.stop_kind,
      routeProgressKm: stop.route_progress_km,
      detourDistanceKm: stop.detour_distance_km,
    })),
  ]

  const placeCounts: Record<PlaceCategory, number> = {
    fuel: mappedFuelStops.length,
    restaurant: 0,
    cafe: 0,
    viewpoint: 0,
    historical_attraction: 0,
    natural_attraction: 0,
    tourist_attraction: 0,
  }
  for (const place of mappedPlaces) placeCounts[place.category] += 1

  return { mappedPlaces, mappedFuelStops, explorerEntries, placeCounts }
}
