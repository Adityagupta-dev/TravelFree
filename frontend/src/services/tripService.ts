import type { TripPlanResponse } from '../types/api'
import type { TripFormData } from '../types/trip'
import { toTripPlanRequest } from './tripRequest'

const apiBaseUrl = (import.meta.env.VITE_API_BASE_URL?.trim() || 'http://127.0.0.1:8000').replace(/\/+$/, '')

function errorDetail(body: unknown): string | null {
  if (!body || typeof body !== 'object' || !('detail' in body)) return null
  const detail = body.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    const messages = detail.flatMap((item: unknown) =>
      item && typeof item === 'object' && 'msg' in item && typeof item.msg === 'string'
        ? [item.msg]
        : [],
    )
    return messages.length ? messages.join('; ') : null
  }
  return null
}

export async function planTrip(form: TripFormData): Promise<TripPlanResponse> {
  let response: Response
  try {
    response = await fetch(`${apiBaseUrl}/api/trip/plan`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(toTripPlanRequest(form)),
    })
  } catch {
    throw new Error('Cannot reach the TravelFree backend. Check that it is running and try again.')
  }

  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    const detail = errorDetail(body)
    throw new Error(detail ? `Trip planning failed (${response.status}): ${detail}` : `Trip planning failed (HTTP ${response.status}). Please try again.`)
  }

  try {
    return await response.json() as TripPlanResponse
  } catch {
    throw new Error('The backend returned an unreadable trip response. Please try again.')
  }
}
