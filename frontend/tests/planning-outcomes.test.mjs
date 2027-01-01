import assert from 'node:assert/strict'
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
        export const Polyline = () => null, TileLayer = Polyline, useMap = Polyline
      `
    },
  }],
})
after(() => server.close())
const { default: Results } = await server.ssrLoadModule('/src/components/TripResultsPanel.tsx')
const { default: Fuel } = await server.ssrLoadModule('/src/components/FuelPanel.tsx')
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
          route: { distance_km: 10, duration_minutes: 12 }, places: [], itinerary: { summary: '', stops: [] },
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
        assert.equal(html.includes('Recommendations corrected'), validation === 'repaired')
        assert.equal(html.includes('Plan verification incomplete'), validation === 'invalid')
      }
    }
  })
}

function renderCombined(status, details) {
  const trip = {
    route: { distance_km: 541.1576, duration_minutes: 416 }, places: [], itinerary: { summary: '', stops: [] },
    fuel_analysis: analysis, warnings: [], places_discovery_status: 'available',
    fuel_plan_status: 'complete', itinerary_status: 'selected', validation_status: 'valid',
    combined_route_status: status,
    combined_route: {
      fuel_assumptions: {
        mileage_kmpl: 14.7, tank_capacity_l: 40, initial_fuel_l: 20, reserve_fraction: 0.15,
        reserve_l: 6, refill_policy: 'full_at_required_stops', optional_refills_included: false,
      },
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
  for (const label of ['Base route · 541.2 km · 416 min', 'With stops · 573.1 km · Reserve verified',
    'Starting fuel 20 L', 'Tank 40 L', '14.7 km/L', '15% (6 L)', 'full refill', 'Optional refills excluded']) {
    assert.ok(html.includes(label), label)
  }
  assert.ok(!html.includes('route adjustment'))
})

test('recovery displays only the verified distance and escaped removed names', () => {
  const html = renderCombined('verified', {
    verified_distance_km: 567.1671, recovery_attempts: 1,
    removed_stops: [{ stop_id: 'node/7', name: '<Cafe>' }],
  })
  assert.match(html, /567\.2 km · Reserve verified/)
  assert.match(html, /1 route adjustment tried/)
  assert.match(html, /Removed &lt;Cafe&gt;\./)
})

test('unsuccessful recovery never shows a verified distance or a successful fuel headline', () => {
  const html = renderCombined('incomplete', { verified_distance_km: null, recovery_attempts: 2 })
  assert.match(html, /Below fuel reserve/)
  assert.match(html, /2 route adjustments tried\. Original stops retained/)
  assert.doesNotMatch(html, /Reserve verified|Fuel legs verified|Removed /)
})

test('map popup and Fuel tab qualify fuel-only station arrival estimates', async () => {
  const { default: TripMap } = await server.ssrLoadModule('/src/components/TripMap.tsx')
  const stop = {
    station: { stop_id: 'node/7', name: 'Pump', latitude: 18, longitude: 73 },
    stop_kind: 'required', fuel_on_arrival_l: 19.4, detour_distance_km: 1, route_progress_km: 10,
  }
  const map = renderToStaticMarkup(createElement(TripMap, {
    geometry: { type: 'LineString', coordinates: [[72, 19], [74, 17]] },
    mappedFuelStops: [stop], mappedPlaces: [], visibleCategories: { fuel: true }, selectedPlaceId: null,
  }))
  const tab = renderToStaticMarkup(createElement(Fuel, {
    analysis: { ...analysis, recommended_stops: [stop] }, status: 'complete',
  }))
  for (const html of [map, tab]) {
    assert.match(html, /Estimated arrival fuel/)
    assert.match(html, /19\.4 L/)
    assert.match(html, /excludes? sightseeing detours/i)
  }
})
