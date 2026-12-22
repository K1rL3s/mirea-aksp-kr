import 'core-js/actual/json/parse'

export type LicenseStatus = 'missing' | 'pending' | 'verified' | 'expired'

export interface User {
  user_id: string
  email: string
  role: 'client' | 'operator'
  license_status: LicenseStatus
}

export interface Session {
  token: string
  expiresAt: number
  user: User
}

export interface Login {
  access_token: string
  expires_in: number
  user: User
}

export interface Point {
  lat: number
  lon: number
}

export interface Car {
  car_id: string
  model: string
  plate: string
  position: Point
  distance_m: number
  tariff: {
    name: string
    drive_kopecks_per_min: string
    wait_kopecks_per_min: string
  }
}

export interface Zone {
  zone_id: string
  name: string
  polygon: Point[]
}

export interface Booking {
  booking_id: string
  car_id: string
  created_at: string
  expires_at: string
}

export interface Trip {
  trip_id: string
  car_id: string
  status: 'driving' | 'waiting' | 'finished'
  started_at: string
  ended_at: string | null
  total_kopecks: string | null
  payment_status: 'pending' | 'paid' | null
}

export interface ActiveRental {
  booking: Booking | null
  trip: Trip | null
}

export interface Items<T> {
  items: T[]
}

export class ApiError extends Error {
  readonly status: number
  readonly requestId: string | undefined
  readonly code: string | undefined

  constructor(message: string, status: number, requestId?: string, code?: string) {
    super(message)
    this.status = status
    this.requestId = requestId
    this.code = code
  }
}

export async function request<T>(
  path: string,
  options: RequestInit = {},
  token?: string,
): Promise<{ data: T; serverTime: number }> {
  const headers = new Headers(options.headers)
  if (token) headers.set('Authorization', `Bearer ${token}`)
  if (options.body) headers.set('Content-Type', 'application/json')

  const response = await fetch(`/api/v1${path}`, { ...options, headers }).catch(() => {
    throw new ApiError('Нет связи со стендом. Повторите запрос.', 0)
  })
  if (!response.ok) {
    const data = await response.json().catch(() => ({}))
    throw new ApiError(
      data.error?.message ?? 'Сервис временно недоступен. Повторите запрос.',
      response.status,
      data.error?.request_id ?? response.headers.get('X-Request-ID') ?? undefined,
      data.error?.code,
    )
  }
  const data = JSON.parse(await response.text(), (key, value, context?: { source: string }) =>
    (key.endsWith('_kopecks') || key.endsWith('_kopecks_per_min')) && typeof value === 'number'
      ? context!.source
      : value,
  ) as T
  return { data, serverTime: Date.parse(response.headers.get('Date') ?? '') }
}

export const sessionKey = 'carsharing.session'

export function readSession(): Session | null {
  try {
    const session = JSON.parse(sessionStorage.getItem(sessionKey) ?? 'null') as Session | null
    return session &&
      typeof session.token === 'string' &&
      Number.isFinite(session.expiresAt) &&
      typeof session.user?.user_id === 'string' &&
      typeof session.user.email === 'string' &&
      (session.user.role === 'client' || session.user.role === 'operator')
      ? session
      : null
  } catch {
    return null
  }
}

export async function command<T>(
  session: Session,
  path: string,
  data: object = {},
): Promise<{ data: T; serverTime: number }> {
  const body = JSON.stringify(data)
  const storageKey = commandKey(session, path, body)
  const key =
    localStorage.getItem(storageKey) ?? sessionStorage.getItem(storageKey) ?? crypto.randomUUID()
  localStorage.setItem(storageKey, key)
  sessionStorage.removeItem(storageKey)
  const clearKey = () => {
    if (localStorage.getItem(storageKey) === key) localStorage.removeItem(storageKey)
  }
  try {
    const result = await request<T>(
      path,
      {
        method: 'POST',
        body,
        headers: { 'Idempotency-Key': key },
      },
      session.token,
    )
    clearKey()
    return result
  } catch (error) {
    if (
      error instanceof ApiError &&
      error.status >= 400 &&
      error.status < 500 &&
      error.status !== 401 &&
      error.status !== 429
    )
      clearKey()
    throw error
  }
}

export function money(kopecks: string): string {
  const amount = BigInt(kopecks)
  const rubles = (amount / 100n).toLocaleString('ru-RU')
  return `${rubles},${(amount % 100n).toString().padStart(2, '0')} ₽`
}

export function forgetCommand(session: Session, path: string, data: object = {}) {
  const storageKey = commandKey(session, path, JSON.stringify(data))
  localStorage.removeItem(storageKey)
  sessionStorage.removeItem(storageKey)
}

function commandKey(session: Session, path: string, body: string): string {
  return `carsharing.command.${session.user.user_id}.${path}.${body}`
}
