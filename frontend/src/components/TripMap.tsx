import { useEffect, useMemo, useRef } from 'react'
import type { RefObject } from 'react'
// Load the type augmentation only. react-leaflet-cluster initializes Leaflet before the plugin.
import type {} from 'leaflet.markercluster'
import type { LatLngBoundsExpression, LatLngExpression, Marker as LeafletMarker,
  MarkerClusterGroup as LeafletMarkerClusterGroup } from 'leaflet'
import MarkerClusterGroup from 'react-leaflet-cluster'
import { MapContainer, Marker, Polyline, Popup, TileLayer, useMap } from 'react-leaflet'
import type { FuelStopResult, GeoJSONLineString, PlaceCategory } from '../types/api'
import { destinationIcon, fuelStopIcon, placeIcon, startIcon } from './mapMarkerIcons'
import { placeCategoryLabels } from './placeCategories'
import { isValidLatLon } from './tripMapData'
import type { MapPlace } from './tripMapData'

interface TripMapProps {
  geometry?: GeoJSONLineString
  mappedFuelStops: FuelStopResult[]
  mappedPlaces: MapPlace[]
  visibleCategories: Record<PlaceCategory, boolean>
  selectedPlaceId: string | null
  onSelectedPlaceChange: (stopId: string | null) => void
}

const fallbackCenter: LatLngExpression = [17.5, 73.5]

function isValidCoordinatePair(value: unknown): value is [number, number] {
  if (!Array.isArray(value) || value.length !== 2) return false
  const [longitude, latitude] = value
  return typeof longitude === 'number' && typeof latitude === 'number'
    && isValidLatLon(latitude, longitude)
}

function MapResizeHandler() {
  const map = useMap()

  useEffect(() => {
    const observer = new ResizeObserver(() => {
      map.invalidateSize({ animate: false, debounceMoveend: true })
    })
    observer.observe(map.getContainer())
    return () => observer.disconnect()
  }, [map])

  return null
}

function FitRouteBounds({ positions }: { positions: LatLngExpression[] }) {
  const map = useMap()

  useEffect(() => {
    if (positions.length > 0) {
      // The category filters can appear in the same render as the new route.
      map.invalidateSize({ animate: false })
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
  mappedFuelStops,
  mappedPlaces,
  visibleCategories,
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

  return (
    <div className="isolate h-[clamp(16rem,45dvh,28rem)] min-h-0 w-full min-w-0 overflow-hidden rounded-xl border border-[#d9dfd4] lg:h-auto lg:flex-1">
      <MapContainer
        center={hasRoute ? positions[0] : fallbackCenter}
        zoom={hasRoute ? 7 : 5}
        scrollWheelZoom
        className="h-full w-full"
      >
        <MapResizeHandler />
        <TileLayer
          attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
          url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
        />
        {hasRoute && <>
          <Polyline positions={positions} pathOptions={{ color: '#153c38', weight: 5, opacity: 0.9 }} />
          <Marker position={positions[0]} icon={startIcon} zIndexOffset={500} title="Start" alt="Start">
            <Popup>Start</Popup>
          </Marker>
          <Marker position={positions[positions.length - 1]} icon={destinationIcon} zIndexOffset={500} title="Destination" alt="Destination">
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
              const selected = place.stop_id === selectedPlaceId
              const prefix = place.sequence === undefined ? '' : `Stop ${place.sequence} · `
              const label = `${prefix}${place.name?.trim() || 'Unnamed place'} · ${placeCategoryLabels[place.category]}`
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
                  icon={placeIcon(place.category, place.sequence, selected)}
                  zIndexOffset={selected ? 1000 : place.sequence === undefined ? 0 : 250}
                  title={label}
                  alt={label}
                  eventHandlers={{ click: () => onSelectedPlaceChange(place.stop_id) }}
                >
                  <Popup>
                    <strong>{prefix}{place.name ?? 'Unnamed place'}</strong>
                    <br />
                    {placeCategoryLabels[place.category]}
                  </Popup>
                </Marker>
              )
            })}
          </MarkerClusterGroup>
          {visibleCategories.fuel && mappedFuelStops.map((stop) => {
            const { station } = stop
            const selected = station.stop_id === selectedPlaceId
            const kind = stop.stop_kind === 'required' ? 'Required' : 'Optional'
            const label = `${kind} fuel stop · ${station.name?.trim() || 'Unnamed fuel station'}`
            return (
              <Marker
                key={station.stop_id}
                ref={(marker) => {
                  if (marker) markerRefs.current.set(station.stop_id, marker)
                  else markerRefs.current.delete(station.stop_id)
                }}
                position={[station.latitude, station.longitude]}
                icon={fuelStopIcon(stop.stop_kind, selected)}
                zIndexOffset={selected ? 1000 : 300}
                title={label}
                alt={label}
                eventHandlers={{ click: () => onSelectedPlaceChange(station.stop_id) }}
              >
                <Popup>
                  <strong>{station.name ?? 'Fuel stop'}</strong>
                  <br />
                  {kind}
                  <br />
                  Detour: {Number.isFinite(stop.detour_distance_km)
                    ? `${stop.detour_distance_km.toFixed(1)} km` : 'Unavailable'}
                  {Number.isFinite(stop.fuel_on_arrival_l)
                    && <><br />Estimated arrival fuel: {stop.fuel_on_arrival_l.toFixed(1)} L
                      <br />Excludes sightseeing detours.</>}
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
  )
}
