import type { FuelType } from './trip'

export type { FuelType } from './trip'
export type StopKind = 'required' | 'optional'
export type PlacesDiscoveryStatus = 'available' | 'unavailable'
export type PlaceCategory =
  | 'fuel'
  | 'restaurant'
  | 'cafe'
  | 'viewpoint'
  | 'historical_attraction'
  | 'natural_attraction'
  | 'tourist_attraction'

export interface VehicleInput {
  type?: string
  fuel_type?: FuelType
  mileage_kmpl: number
  tank_capacity_l: number
  current_fuel_l: number
}

export interface PreferencesInput {
  reserve_fraction?: number
  max_detour_minutes?: number
  interests?: string[]
}

export interface TripPlanRequest {
  origin: string
  destination: string
  departure_time?: string | null
  vehicle: VehicleInput
  preferences?: PreferencesInput
}

export interface RouteResult {
  distance_km: number
  duration_minutes: number
  geometry: GeoJSONLineString
}

export interface GeoJSONLineString {
  type: 'LineString'
  coordinates: [longitude: number, latitude: number][]
}

export interface PlaceResult {
  stop_id: string
  name: string | null
  category: PlaceCategory
  latitude: number
  longitude: number
}

export interface FuelStopResult {
  station: PlaceResult
  stop_kind: StopKind
  route_progress_km: number
  detour_distance_km: number
  detour_duration_seconds: number
  fuel_on_arrival_l: number
  arrival_basis: 'fuel_only' | 'combined_route'
  refill_assumption: string
  reason: string
}

export interface FuelAnalysis {
  safe_range_km: number
  estimated_fuel_required_l: number
  additional_fuel_required_l: number
  recommended_stops: FuelStopResult[]
  warnings: string[]
}

export type ItineraryCategory = Exclude<PlaceCategory, 'fuel'>

export interface ItineraryStop {
  stop_id: string
  name: string | null
  category: ItineraryCategory
  latitude: number
  longitude: number
  sequence: number
  route_progress_km: number
  detour_distance_km: number | null
  detour_duration_seconds: number | null
}

export interface Itinerary {
  summary: string
  stops: ItineraryStop[]
}

export interface StopExplanation {
  stop_id: string
  explanation: string
}

export interface TripExplanationResult {
  summary: string
  stop_explanations: StopExplanation[]
  referenced_stop_ids: string[]
}

export interface TripExplanationRequest {
  explanation_context_id: string
}

export type TripExplanationResponse =
  | {
      status: 'cached' | 'generated'
      ai_explanation: TripExplanationResult
      reason: null
      retry_after_seconds: null
    }
  | {
      status: 'rate_limited'
      reason: 'daily_budget_exhausted' | 'provider_rate_limited'
      ai_explanation: null
      retry_after_seconds: number | null
    }
  | {
      status: 'unavailable'
      reason: 'generation_in_progress'
      ai_explanation: null
      retry_after_seconds: number | null
    }
  | {
      status: 'unavailable'
      reason: 'disabled' | 'provider_not_configured' | 'provider_timeout' | 'provider_error'
        | 'provider_authentication' | 'invalid_model' | 'invalid_provider_response'
        | 'storage_unavailable' | 'generation_lease_lost' | 'invalid_model_output'
      ai_explanation: null
      retry_after_seconds: null
    }
  | {
      status: 'invalid'
      reason: 'context_unavailable' | 'context_invalid' | 'invalid_model_output'
      ai_explanation: null
      retry_after_seconds: null
    }

export interface CombinedRouteDetails {
  verified_distance_km: number | null
  verified_duration_minutes: number | null
  verified_geometry: GeoJSONLineString | null
  recovery_attempts: number
  removed_stops: { stop_id: string; name: string | null }[]
  fuel_assumptions: {
    mileage_kmpl: number
    tank_capacity_l: number
    initial_fuel_l: number
    reserve_fraction: number
    reserve_l: number
    refill_policy: 'full_at_required_stops'
    optional_refills_included: boolean
  }
}

export interface TripPlanResponse {
  fuel_plan_status: 'not_required' | 'complete' | 'partial' | 'unavailable' | 'unsupported'
  itinerary_status: 'selected' | 'no_candidates' | 'no_eligible_stops' | 'unavailable'
  validation_status: 'valid' | 'repaired' | 'invalid'
  combined_route_status: 'not_assessed' | 'verified' | 'incomplete'
  combined_route: CombinedRouteDetails | null
  places_discovery_status: PlacesDiscoveryStatus
  route: RouteResult
  fuel_analysis: FuelAnalysis
  places: PlaceResult[]
  itinerary: Itinerary
  ai_explanation: TripExplanationResult | null
  explanation_context_id: string | null
  warnings: string[]
}
