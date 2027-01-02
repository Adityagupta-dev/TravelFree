import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

// Render the actual result components without loading Leaflet or requesting tiles.
const server = await createServer({
  configFile: false,
  ssr: { noExternal: ['react-leaflet', 'react-leaflet-cluster', 'leaflet'] },
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
  plugins: [{
    name: 'stub-leaflet-bindings',
    enforce: 'pre',
    resolveId(id) {
      if (['react-leaflet', 'react-leaflet-cluster', 'leaflet'].includes(id)) return '\0' + id
    },
    load(id) {
      if (id === '\0leaflet') return 'export const divIcon = () => null'
      if (id === '\0react-leaflet-cluster') return 'export default ({ children }) => children'
      if (id === '\0react-leaflet') return `
        export const MapContainer = ({ children }) => children
        export const Marker = MapContainer, Popup = MapContainer
        export const Polyline = ({ positions }) => JSON.stringify(positions)
        export const TileLayer = () => null, useMap = TileLayer
      `
    },
  }],
})
after(() => server.close())
const { default: Results } = await server.ssrLoadModule('/src/components/TripResultsPanel.tsx')
const { default: Fuel } = await server.ssrLoadModule('/src/components/FuelPanel.tsx')
const { focusMarker } = await server.ssrLoadModule('/src/components/focusMarker.ts')

function focusFixture() {
  const events = []
  const map = Object.assign(new EventEmitter(), {
    stop() {}, hasLayer: () => true, getZoom: () => 7,
    flyTo: (point, zoom) => events.push(['fly', point, zoom]),
  })
  const marker = {
    getLatLng: () => [18, 73], isPopupOpen: () => false,
    openPopup: () => events.push('open'),
    getPopup: () => ({ update: () => events.push('update') }),
  }
  return { map, marker, events }
}

test('popup opens once after the flight, before any auto-pan moveend', () => {
  const { map, marker, events } = focusFixture()
  focusMarker(map, marker)
  assert.deepEqual(events, [['fly', [18, 73], 15]])
  map.emit('moveend')
  map.emit('moveend')
  assert.deepEqual(events.slice(1), ['open'])
})

test('cluster reveal precedes flight and stale selections cannot reclaim focus', () => {
  const { map, marker, events } = focusFixture()
  let reveal
  const cluster = { zoomToShowLayer: (target, done) => {
    assert.equal(target, marker)
    reveal = done
  } }
  const cancel = focusMarker(map, marker, cluster)
  cancel()
  reveal()
  assert.deepEqual(events, [])
  const deselect = focusMarker(map, marker, cluster)
  map.emit('moveend')
  assert.deepEqual(events, [])
  reveal()
  deselect()
  assert.equal(map.listenerCount('moveend'), 0)
  map.emit('moveend')
  assert.deepEqual(events, [['fly', [18, 73], 15]])
})

test('direct click adjusts an open popup and respects closing or filtering during flight', () => {
  for (const action of ['adjust', 'close', 'filter']) {
    const { map, marker, events } = focusFixture()
    marker.isPopupOpen = () => true
    focusMarker(map, marker)
    if (action === 'close') marker.isPopupOpen = () => false
    if (action === 'filter') map.hasLayer = () => false
    map.emit('moveend')
    assert.deepEqual(events.slice(1), action === 'adjust' ? ['update'] : [])
  }
})
const analysis = { recommended_stops: [], additional_fuel_required_l: 5, warnings: [] }
const fuelLabels = {
  complete: 'Fuel-only route verified', partial: 'Partial fuel plan', unavailable: 'Fuel plan unavailable',
  unsupported: 'Unsupported fuel type', not_required: 'Base route needs no refill',
}
const itineraryLabels = {
  selected: 'Stops selected', no_candidates: 'No candidates',
  no_eligible_stops: 'No eligible stops', unavailable: 'Itinerary unavailable',
}

for (const [fuel, label] of Object.entries(fuelLabels)) {
  test('renders typed outcomes for ' + fuel, () => {
    const tab = renderToStaticMarkup(createElement(Fuel, { analysis, status: fuel }))
    assert.equal(tab.includes('of additional fuel'), fuel !== 'unsupported')
    for (const [itinerary, stops] of Object.entries(itineraryLabels)) {
      for (const validation of ['valid', 'invalid', 'repaired']) {
        const trip = {
          route: { distance_km: 10, duration_minutes: 12, geometry: baseLine }, places: [], itinerary: { summary: '', stops: [] },
          fuel_analysis: analysis, warnings: ['Independent warning'], places_discovery_status: 'available',
          fuel_plan_status: fuel, itinerary_status: itinerary, validation_status: validation,
          combined_route_status: 'not_assessed', combined_route: null,
        }
        const html = renderToStaticMarkup(createElement(Results, {
          trip, visibleCategories: {}, explanation: 'idle', selectedPlaceId: null,
        }))
        assert.ok(html.includes(label) && html.includes(stops))
        assert.ok(html.includes('Independent warning') && html.includes('has not been assessed'))
        assert.ok(!html.includes('Reserve verified') && !html.includes('Fuel assumptions'))
        assert.ok(html.includes('[[19,72],[16,74]]'))
        assert.equal(html.includes('Recommendations corrected'), validation === 'repaired')
        assert.equal(html.includes('Plan verification incomplete'), validation === 'invalid')
      }
    }
  })
}

const baseLine = { type: 'LineString', coordinates: [[72, 19], [74, 16]] }
const combinedLine = { type: 'LineString', coordinates: [[72, 19], [73, 17], [74, 16]] }

function renderCombined(status, details) {
  const trip = {
    route: { distance_km: 541.1576, duration_minutes: 416, geometry: baseLine }, places: [], itinerary: { summary: '', stops: [] },
    fuel_analysis: analysis, warnings: [], places_discovery_status: 'available',
    fuel_plan_status: 'complete', itinerary_status: 'selected', validation_status: 'valid',
    combined_route_status: status,
    combined_route: {
      fuel_assumptions: {
        mileage_kmpl: 14.7, tank_capacity_l: 40, initial_fuel_l: 20, reserve_fraction: 0.15,
        reserve_l: 6, refill_policy: 'full_at_required_stops', optional_refills_included: false,
      },
      verified_geometry: combinedLine, verified_duration_minutes: 472.94,
      recovery_attempts: 0, removed_stops: [], ...details,
    },
  }
  if (details.removed_stops?.length) trip.validation_status = 'repaired'
  return renderToStaticMarkup(createElement(Results, {
    trip, visibleCategories: {}, explanation: 'idle', selectedPlaceId: null,
  }))
}

test('distinguishes verified mileage from base route and reports the actual assumptions', () => {
  const html = renderCombined('verified', { verified_distance_km: 573.1162 })
  for (const label of ['Base route · 541.2 km · 416 min', 'With stops · 573.1 km · 473 min driving · Reserve verified',
    '[[19,72],[17,73],[16,74]]', 'Driving time excludes time spent at stops',
    'Starting fuel 20 L', 'Tank 40 L', '14.7 km/L', '15% (6 L)', 'full refill', 'Optional refills excluded']) {
    assert.ok(html.includes(label), label)
  }
  assert.ok(!html.includes('route adjustment'))
})

test('recovery displays only the verified distance and escaped removed names', () => {
  const html = renderCombined('verified', {
    verified_distance_km: 567.1671, verified_duration_minutes: 452, recovery_attempts: 1,
    verified_geometry: { type: 'LineString', coordinates: [[72, 19], [73, 18], [74, 16]] },
    removed_stops: [{ stop_id: 'node/7', name: '<Cafe>' }],
  })
  assert.match(html, /567\.2 km · 452 min driving · Reserve verified/)
  assert.ok(html.includes('[[19,72],[18,73],[16,74]]'))
  assert.match(html, /1 route adjustment tried/)
  assert.match(html, /Removed &lt;Cafe&gt;\./)
})

test('unsuccessful recovery never shows a verified distance or a successful fuel headline', () => {
  const html = renderCombined('incomplete', { verified_distance_km: null, recovery_attempts: 2 })
  assert.match(html, /Below fuel reserve/)
  assert.match(html, /2 route adjustments tried\. Original stops retained/)
  assert.doesNotMatch(html, /Reserve verified|Fuel legs verified|Removed |473 min/)
  assert.ok(html.includes('[[19,72],[16,74]]'))
})

test('missing or malformed combined fields fall back to the complete base route', () => {
  for (const fields of [
    { verified_geometry: null }, { verified_duration_minutes: undefined }, { verified_duration_minutes: -1 },
    { verified_duration_minutes: 0 },
    { verified_geometry: { type: 'LineString', coordinates: [[72, 19], [73, 91], [74, 16]] } },
  ]) {
    const html = renderCombined('verified', { verified_distance_km: 573, ...fields })
    assert.ok(html.includes('[[19,72],[16,74]]'))
    assert.ok(html.includes('Base route (on map) · 541.2 km · 416 min'))
    assert.doesNotMatch(html, /473 min|Below fuel reserve/)
  }
})

test('a subsequent unassessed trip uses only its base drive and retains its visit', () => {
  const visit = {
    stop_id: 'node/81', name: 'Route Cafe', category: 'cafe', latitude: 17, longitude: 73,
    sequence: 1, route_progress_km: 290, detour_distance_km: 1, detour_duration_seconds: 90,
  }
  const trip = {
    route: { distance_km: 541.1576, duration_minutes: 416, geometry: baseLine },
    places: [visit], itinerary: { summary: '', stops: [visit] },
    fuel_analysis: { safe_range_km: 765, estimated_fuel_required_l: 27.06,
      additional_fuel_required_l: 0, recommended_stops: [], warnings: [] },
    warnings: [], places_discovery_status: 'available', fuel_plan_status: 'not_required',
    itinerary_status: 'selected', validation_status: 'valid', ai_explanation: null, explanation_context_id: null,
    combined_route_status: 'verified',
    combined_route: {
      verified_distance_km: 542.1576, verified_duration_minutes: 417.5, verified_geometry: combinedLine,
      recovery_attempts: 0, removed_stops: [],
      fuel_assumptions: { mileage_kmpl: 20, tank_capacity_l: 45, initial_fuel_l: 45, reserve_fraction: 0.15,
        reserve_l: 6.75, refill_policy: 'full_at_required_stops', optional_refills_included: false },
    },
  }
  const render = value => renderToStaticMarkup(createElement(Results, {
    trip: value, visibleCategories: { cafe: true }, explanation: 'idle', selectedPlaceId: null,
  }))
  const verified = render(trip)
  assert.ok(verified.includes('[[19,72],[17,73],[16,74]]'))
  assert.match(verified, /418 min driving · Reserve verified/)
  const fallback = render({ ...trip, combined_route_status: 'not_assessed', combined_route: null })
  assert.ok(fallback.includes('[[19,72],[16,74]]'))
  assert.ok(fallback.includes('Base route (on map) · 541.2 km · 416 min'))
  assert.match(fallback, /Route Cafe/)
  assert.doesNotMatch(fallback, /418 min|Reserve verified|With stops ·/)
})

async function renderStation(arrival_basis, fuel_on_arrival_l, stop_kind = 'required') {
  const { default: TripMap } = await server.ssrLoadModule('/src/components/TripMap.tsx')
  const stop = {
    station: { stop_id: 'node/7', name: 'Pump', latitude: 18, longitude: 73 },
    stop_kind, arrival_basis, fuel_on_arrival_l, detour_distance_km: 1, route_progress_km: 10,
  }
  const map = renderToStaticMarkup(createElement(TripMap, {
    geometry: { type: 'LineString', coordinates: [[72, 19], [74, 17]] },
    mappedFuelStops: [stop], mappedPlaces: [], visibleCategories: { fuel: true }, selectedPlaceId: null,
  }))
  const tab = renderToStaticMarkup(createElement(Fuel, {
    analysis: { ...analysis, recommended_stops: [stop] }, status: 'complete',
  }))
  return [map, tab]
}

test('map popup and Fuel tab qualify fuel-only station arrival estimates', async () => {
  for (const html of await renderStation('fuel_only', 19.4)) {
    assert.match(html, /Estimated arrival fuel/)
    assert.match(html, /19\.4 L/)
    assert.match(html, /excludes? sightseeing detours/i)
    assert.doesNotMatch(html, /With planned stops/)
  }
})

test('map popup and Fuel tab show the verified pre-refill amount', async () => {
  for (const html of await renderStation('combined_route', 7.75)) {
    assert.match(html, /7\.8 L/)
    assert.match(html, /With planned stops/)
    assert.doesNotMatch(html, /excludes? sightseeing detours/i)
  }
  for (const html of await renderStation('fuel_only', 8, 'optional')) {
    assert.match(html, /8\.0 L/)
    assert.match(html, /Excludes sightseeing detours/)
  }
})
