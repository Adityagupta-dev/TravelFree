import type { TripExplanationRequest, TripExplanationResponse, TripPlanResponse } from '../types/api'
import type { TripFormData } from '../types/trip'
import { toTripPlanRequest } from './tripRequest'

const apiBaseUrl = (import.meta.env.VITE_API_BASE_URL?.trim() || 'http://127.0.0.1:8000').replace(/\/+$/, '')

export async function requestTripExplanation(
  request: TripExplanationRequest,
  signal: AbortSignal,
): Promise<TripExplanationResponse> {
  const response = await fetch(`${apiBaseUrl}/api/trip/explanation`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ explanation_context_id: request.explanation_context_id }),
    signal,
  })
  // The API also returns typed outcomes on 404, 422, 429 and 503.
  const body = await response.json() as TripExplanationResponse
  const retry = body.retry_after_seconds
  if (retry !== null && (!Number.isInteger(retry) || retry < 0
    || (body.status !== 'rate_limited' && body.reason !== 'generation_in_progress'))) {
    throw new Error('Unexpected explanation retry interval.')
  }
  if (body.status === 'generated' || body.status === 'cached') {
    const result = body.ai_explanation
    if (response.ok && typeof result?.summary === 'string' && result.summary.trim()
      && Array.isArray(result.stop_explanations)
      && result.stop_explanations.every((stop) =>
        typeof stop?.stop_id === 'string' && typeof stop.explanation === 'string')) return body
  } else if (body.status === 'invalid' || body.status === 'rate_limited' || body.status === 'unavailable') {
    return body
  }
  throw new Error('Unexpected explanation response.')
}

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
