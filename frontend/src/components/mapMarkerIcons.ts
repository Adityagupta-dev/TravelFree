import { divIcon } from 'leaflet'
import type { FuelStopResult, ItineraryCategory } from '../types/api'

const placeColors: Record<ItineraryCategory, string> = {
  restaurant: '#dc2626',
  cafe: '#7c3aed',
  viewpoint: '#0f766e',
  historical_attraction: '#b45309',
  natural_attraction: '#15803d',
  tourist_attraction: '#2563eb',
}

// Leaflet inserts this HTML directly. Keep place names in the marker title and React popup.
function markerIcon(size: number, color: string, content: string, selected: boolean, square = false) {
  const shadow = selected
    ? '0 0 0 3px #153c38, 0 0 0 6px #d7edaa, 0 2px 8px 6px #153c3855'
    : '0 1px 4px #153c3870'
  return divIcon({
    className: 'trip-marker',
    html: `<span aria-hidden="true"
      class="grid size-full place-items-center border-2 border-white text-sm font-bold leading-none text-white ${square ? 'rounded-lg' : 'rounded-full'}"
      style="background:${color};box-shadow:${shadow}">${content}</span>`,
    iconSize: [size, size],
    iconAnchor: [size / 2, size / 2],
    popupAnchor: [0, -size / 2 - 6],
  })
}

const pump = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
  <path d="M3 21h12M5 21V5a2 2 0 0 1 2-2h5a2 2 0 0 1 2 2v16M5 10h9"/>
  <path d="M14 13h1a2 2 0 0 1 2 2v2a2 2 0 0 0 4 0V9l-4-4M18 6v3h3"/>
</svg>`

export function fuelStopIcon(kind: FuelStopResult['stop_kind'], selected: boolean) {
  const required = kind === 'required'
  return markerIcon(28, required ? '#a94809' : '#1d4ed8', pump, selected, required)
}

export function placeIcon(category: ItineraryCategory, sequence: number | undefined, selected: boolean) {
  if (sequence !== undefined && Number.isSafeInteger(sequence) && sequence > 0) {
    return markerIcon(28, '#153c38', String(sequence), selected)
  }
  return markerIcon(selected ? 18 : 14, placeColors[category], '', selected)
}

export const startIcon = markerIcon(28, '#167047',
  '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor"><path d="M4 1.5 15 8 4 14.5Z"/></svg>', false)

export const destinationIcon = markerIcon(28, '#b42335',
  `<svg width="18" height="18" viewBox="0 0 18 18" fill="currentColor">
    <path d="M2 2h2v15H2zM4 2h12v9H4z"/>
    <path fill="#b42335" d="M4 2h3v3H4zM10 2h3v3h-3zM7 5h3v3H7zM13 5h3v3h-3zM4 8h3v3H4zM10 8h3v3h-3z"/>
  </svg>`, false)
