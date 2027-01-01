import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

// Render the actual result components without loading Leaflet or requesting tiles.
const server = await createServer({
  configFile: false,
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
  plugins: [{
    name: 'skip-browser-map',
    enforce: 'pre',
    load(id) {
      if (id.endsWith('/TripMap.tsx')) return 'export default function TripMap() { return null }'
    },
  }],
})
after(() => server.close())
const { default: Results } = await server.ssrLoadModule('/src/components/TripResultsPanel.tsx')
const { default: Fuel } = await server.ssrLoadModule('/src/components/FuelPanel.tsx')
const analysis = { recommended_stops: [], additional_fuel_required_l: 5, warnings: [] }
const fuelLabels = {
  complete: 'Fuel legs verified', partial: 'Partial fuel plan', unavailable: 'Fuel plan unavailable',
  unsupported: 'Unsupported fuel type', not_required: 'No refill needed',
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
          combined_route_status: 'not_assessed',
        }
        const html = renderToStaticMarkup(createElement(Results, {
          trip, visibleCategories: {}, explanation: 'idle', selectedPlaceId: null,
        }))
        assert.ok(html.includes(label) && html.includes(stops))
        assert.ok(html.includes('Independent warning') && html.includes('has not been assessed'))
        assert.equal(html.includes('Recommendations corrected'), validation === 'repaired')
        assert.equal(html.includes('Plan verification incomplete'), validation === 'invalid')
      }
    }
  })
}
