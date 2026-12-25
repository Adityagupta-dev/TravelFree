import { useEffect, useMemo, useRef } from 'react'
import type { RefObject } from 'react'
import { divIcon } from 'leaflet'
import 'leaflet.markercluster'
import type { LatLngBoundsExpression, LatLngExpression, Marker as LeafletMarker,
  MarkerClusterGroup as LeafletMarkerClusterGroup } from 'leaflet'
import MarkerClusterGroup from 'react-leaflet-cluster'
import { MapContainer, Marker, Polyline, Popup, TileLayer, useMap } from 'react-leaflet'
import type {
  FuelStopResult,
  GeoJSONLineString,
  ItineraryStop,
  PlaceCategory,
  PlaceResult,
} from '../types/api'
import PlacesExplorer from './PlacesExplorer'
import type { ExplorerEntry } from './PlacesExplorer'
import { placeCategoryLabels, placeCategoryOrder } from './placeCategories'

interface TripMapProps {
  geometry: GeoJSONLineString
  fuelStops: FuelStopResult[]
  places: PlaceResult[]
  itineraryStops: ItineraryStop[]
  visibleCategories: Record<PlaceCategory, boolean>
  onCategoryVisibilityChange: (category: PlaceCategory, visible: boolean) => void
  selectedPlaceId: string | null
  onSelectedPlaceChange: (stopId: string | null) => void
}

type MapPlace = PlaceResult & { category: Exclude<PlaceCategory, 'fuel'> }

const fallbackCenter: LatLngExpression = [17.5, 73.5]
const placeCategories = placeCategoryOrder.filter(
  (category): category is Exclude<PlaceCategory, 'fuel'> => category !== 'fuel',
)

function fuelStopIcon(stopKind: FuelStopResult['stop_kind']) {
  const color = stopKind === 'required' ? '#b45309' : '#2563eb'
  return divIcon({
    className: '',
    html: `<span style="display:block;width:16px;height:16px;border:2px solid white;border-radius:50%;background:${color};box-shadow:0 1px 4px #333"></span>`,
    iconSize: [16, 16],
    iconAnchor: [8, 8],
  })
}

function placeIcon(category: Exclude<PlaceCategory, 'fuel'>) {
  const colors: Record<Exclude<PlaceCategory, 'fuel'>, string> = {
    restaurant: '#dc2626',
    cafe: '#7c3aed',
    viewpoint: '#0f766e',
    historical_attraction: '#b45309',
    natural_attraction: '#15803d',
    tourist_attraction: '#2563eb',
  }
  return divIcon({
    className: '',
    html: `<span style="display:block;width:14px;height:14px;border:2px solid white;border-radius:50%;background:${colors[category]};box-shadow:0 1px 4px #333"></span>`,
    iconSize: [14, 14],
    iconAnchor: [7, 7],
  })
}

function isValidLatLon(latitude: number, longitude: number) {
  return Number.isFinite(latitude) && latitude >= -90 && latitude <= 90
    && Number.isFinite(longitude) && longitude >= -180 && longitude <= 180
}

function isValidCoordinatePair(value: unknown): value is [number, number] {
  if (!Array.isArray(value) || value.length !== 2) return false
  const [longitude, latitude] = value
  return typeof longitude === 'number' && typeof latitude === 'number'
    && isValidLatLon(latitude, longitude)
}

function FitRouteBounds({ positions }: { positions: LatLngExpression[] }) {
  const map = useMap()

  useEffect(() => {
    if (positions.length > 0) {
      map.fitBounds(positions as LatLngBoundsExpression, { padding: [24, 24] })
    }
  }, [map, positions])

  return null
}

function FocusSelectedMarker({
  selectedPlaceId,
  markerRefs,
  clusterRef,
  clusteredIds,
  visibleCategories,
}: {
  selectedPlaceId: string | null
  markerRefs: RefObject<Map<string, LeafletMarker>>
  clusterRef: RefObject<LeafletMarkerClusterGroup | null>
  clusteredIds: RefObject<Set<string>>
  visibleCategories: Record<PlaceCategory, boolean>
}) {
  const map = useMap()

  useEffect(() => {
    if (!selectedPlaceId) return
    const marker = markerRefs.current.get(selectedPlaceId)
    if (!marker) return

    const focusAndOpen = () => {
      map.flyTo(marker.getLatLng(), Math.max(map.getZoom(), 15), { duration: 0.35 })
      marker.openPopup()
    }
    if (clusteredIds.current.has(selectedPlaceId) && clusterRef.current) {
      clusterRef.current.zoomToShowLayer(marker, focusAndOpen)
    } else {
      focusAndOpen()
    }
  }, [clusterRef, clusteredIds, map, markerRefs, selectedPlaceId, visibleCategories])

  return null
}

export default function TripMap({
  geometry,
  fuelStops,
  places,
  itineraryStops,
  visibleCategories,
  onCategoryVisibilityChange,
  selectedPlaceId,
  onSelectedPlaceChange,
}: TripMapProps) {
  const markerRefs = useRef(new Map<string, LeafletMarker>())
  const clusterRef = useRef<LeafletMarkerClusterGroup>(null)
  const clusteredIds = useRef(new Set<string>())

  const positions = useMemo<LatLngExpression[]>(() => {
    const coordinates: unknown = geometry?.type === 'LineString' ? geometry.coordinates : []
    return Array.isArray(coordinates)
      ? coordinates.filter(isValidCoordinatePair).map(([longitude, latitude]) => [latitude, longitude])
      : []
  }, [geometry])
  const hasRoute = positions.length >= 2

  const mappedPlaces = useMemo<MapPlace[]>(() => {
    const seenPlaceIds = new Set<string>()
    const result: MapPlace[] = []
    const candidates: PlaceResult[] = [
      ...places,
      ...itineraryStops.map((stop) => ({
        stop_id: stop.stop_id,
        name: stop.name,
        category: stop.category,
        latitude: stop.latitude,
        longitude: stop.longitude,
      })),
    ]
    for (const place of candidates) {
      if (place.category === 'fuel') continue
      const category: Exclude<PlaceCategory, 'fuel'> = place.category
      if (!placeCategories.includes(category) || !isValidLatLon(place.latitude, place.longitude)
        || seenPlaceIds.has(place.stop_id)) continue
      seenPlaceIds.add(place.stop_id)
      result.push({ ...place, category })
    }
    return result
  }, [itineraryStops, places])

  const mappedFuelStops = useMemo(() => {
    const seenPlaceIds = new Set<string>()
    return fuelStops.filter((stop) => {
      const { latitude, longitude } = stop.station
      if (!isValidLatLon(latitude, longitude) || seenPlaceIds.has(stop.station.stop_id)) return false
      seenPlaceIds.add(stop.station.stop_id)
      return true
    })
  }, [fuelStops])

  const explorerEntries = useMemo<ExplorerEntry[]>(() => [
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
  ], [mappedFuelStops, mappedPlaces])

  const placeCounts = useMemo(() => {
    const counts: Record<PlaceCategory, number> = {
      fuel: mappedFuelStops.length,
      restaurant: 0,
      cafe: 0,
      viewpoint: 0,
      historical_attraction: 0,
      natural_attraction: 0,
      tourist_attraction: 0,
    }
    for (const place of mappedPlaces) counts[place.category] += 1
    return counts
  }, [mappedFuelStops.length, mappedPlaces])

  function selectExplorerEntry(entry: ExplorerEntry) {
    if (!visibleCategories[entry.category]) {
      onCategoryVisibilityChange(entry.category, true)
    }
    onSelectedPlaceChange(entry.stopId)
  }

  function toggleCategory(category: PlaceCategory) {
    const becomingVisible = !visibleCategories[category]
    onCategoryVisibilityChange(category, becomingVisible)
    if (!becomingVisible && explorerEntries.some((entry) =>
      entry.stopId === selectedPlaceId && entry.category === category)) {
      onSelectedPlaceChange(null)
    }
  }

  return (
    <div className="mt-4 w-full">
      <div className="mb-3 flex flex-wrap gap-2" aria-label="Place category filters">
        {placeCategoryOrder.map((category) => {
          const isActive = visibleCategories[category]
          return (
            <button
              key={category}
              type="button"
              aria-pressed={isActive}
              onClick={() => toggleCategory(category)}
              className={`rounded-full border px-3 py-1.5 text-sm font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#153c38] ${isActive ? 'border-[#153c38] bg-[#153c38] text-white' : 'border-[#cbd5c9] bg-white text-[#50655e]'}`}
            >
              {placeCategoryLabels[category]}{' '}
              <span className={isActive ? 'text-[#d7edaa]' : 'text-[#193b36]'}>
                ({placeCounts[category]})
              </span>
            </button>
          )
        })}
      </div>

      <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_19rem]">
        <div className="h-[22rem] w-full overflow-hidden rounded-xl border border-[#d9dfd4] sm:h-[28rem] lg:h-[36rem]">
          <MapContainer
            center={hasRoute ? positions[0] : fallbackCenter}
            zoom={hasRoute ? 7 : 5}
            scrollWheelZoom
            className="h-full w-full"
          >
            <TileLayer
              attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
              url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
            />
            {hasRoute && <>
              <Polyline positions={positions} pathOptions={{ color: '#153c38', weight: 5, opacity: 0.9 }} />
              <Marker position={positions[0]} title="Start" alt="Start">
                <Popup>Start</Popup>
              </Marker>
              <Marker position={positions[positions.length - 1]} title="Destination" alt="Destination">
                <Popup>Destination</Popup>
              </Marker>
              <MarkerClusterGroup
                ref={clusterRef}
                chunkedLoading
                maxClusterRadius={55}
                spiderfyOnMaxZoom
              >
                {mappedPlaces.map((place) => {
                  if (!visibleCategories[place.category]) return null
                  return (
                    <Marker
                      key={place.stop_id}
                      ref={(marker) => {
                        if (marker) {
                          markerRefs.current.set(place.stop_id, marker)
                          clusteredIds.current.add(place.stop_id)
                        } else {
                          markerRefs.current.delete(place.stop_id)
                          clusteredIds.current.delete(place.stop_id)
                        }
                      }}
                      position={[place.latitude, place.longitude]}
                      icon={placeIcon(place.category)}
                      title={place.name ?? `Unnamed ${place.category}`}
                      alt={`${placeCategoryLabels[place.category]} place`}
                      eventHandlers={{ click: () => onSelectedPlaceChange(place.stop_id) }}
                    >
                      <Popup>
                        <strong>{place.name ?? 'Unnamed place'}</strong>
                        <br />
                        {placeCategoryLabels[place.category]}
                      </Popup>
                    </Marker>
                  )
                })}
              </MarkerClusterGroup>
              {visibleCategories.fuel && mappedFuelStops.map((stop) => {
                const { station } = stop
                return (
                  <Marker
                    key={station.stop_id}
                    ref={(marker) => {
                      if (marker) markerRefs.current.set(station.stop_id, marker)
                      else markerRefs.current.delete(station.stop_id)
                    }}
                    position={[station.latitude, station.longitude]}
                    icon={fuelStopIcon(stop.stop_kind)}
                    title={station.name ?? 'Fuel stop'}
                    alt={`${stop.stop_kind === 'required' ? 'Required' : 'Optional'} fuel stop`}
                    eventHandlers={{ click: () => onSelectedPlaceChange(station.stop_id) }}
                  >
                    <Popup>
                      <strong>{station.name ?? 'Fuel stop'}</strong>
                      <br />
                      {stop.stop_kind === 'required' ? 'Required' : 'Optional'}
                      <br />
                      Detour: {Number.isFinite(stop.detour_distance_km)
                        ? `${stop.detour_distance_km.toFixed(1)} km` : 'Unavailable'}
                      {Number.isFinite(stop.fuel_on_arrival_l)
                        && <><br />Fuel on arrival: {stop.fuel_on_arrival_l.toFixed(1)} L</>}
                      {stop.refill_assumption && <><br />Refill: {stop.refill_assumption}</>}
                      {stop.reason && <><br />{stop.reason}</>}
                    </Popup>
                  </Marker>
                )
              })}
              <FocusSelectedMarker
                selectedPlaceId={selectedPlaceId}
                markerRefs={markerRefs}
                clusterRef={clusterRef}
                clusteredIds={clusteredIds}
                visibleCategories={visibleCategories}
              />
              <FitRouteBounds positions={positions} />
            </>}
          </MapContainer>
        </div>

        <PlacesExplorer
          entries={explorerEntries}
          visibleCategories={visibleCategories}
          selectedPlaceId={selectedPlaceId}
          onSelect={selectExplorerEntry}
        />
      </div>
    </div>
  )
}
