import type { Map, Marker, MarkerClusterGroup } from 'leaflet'

export function focusMarker(map: Map, marker: Marker, cluster?: MarkerClusterGroup | null) {
  let cancelled = false
  const alreadyOpen = marker.isPopupOpen()

  function showPopup() {
    if (cancelled || !map.hasLayer(marker)) return
    // A direct marker click may already have opened the popup. Recalculate
    // auto-pan at the final zoom, respecting a manual close during the flight.
    if (marker.isPopupOpen()) marker.getPopup()?.update()
    else if (!alreadyOpen) marker.openPopup()
  }

  function flyToMarker() {
    if (cancelled) return
    map.once('moveend', showPopup)
    map.flyTo(marker.getLatLng(), Math.max(map.getZoom(), 15), { duration: 0.35 })
  }

  map.stop()
  if (cluster) cluster.zoomToShowLayer(marker, flyToMarker)
  else flyToMarker()

  return () => {
    // A cluster may finish expanding after another selection or a filter change.
    cancelled = true
    map.off('moveend', showPopup)
  }
}
