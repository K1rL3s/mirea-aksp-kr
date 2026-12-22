import { lazy, Suspense, useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import type { Page } from './App'
import {
  ApiError,
  command,
  forgetCommand,
  money,
  request,
  type ActiveRental,
  type Booking,
  type Car,
  type Items,
  type Point,
  type Session,
  type Trip,
  type User,
  type Zone,
} from './api'
import { ErrorNotice } from './ErrorNotice'

const licenseLabels = {
  missing: 'Не указано',
  pending: 'На проверке',
  verified: 'Подтверждено',
  expired: 'Срок истёк',
}
const tripDate = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'medium', timeStyle: 'short' })
const tripTime = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' })
const emptyCars: Car[] = []
const center: Point = { lat: 55.7558, lon: 37.6173 }
const RentalMap = lazy(() => import('./Map'))

type CarIdentity = Pick<Car, 'car_id' | 'model' | 'plate'>

type TimedBooking = Booking & { deadline: number }

type RentalState = Omit<ActiveRental, 'booking'> & { booking: TimedBooking | null }

interface Props {
  session: Session
  page: Page
  expire: () => void
}

export function Client({ session, page, expire }: Props) {
  const [user, setUser] = useState(session.user)
  const [active, setActive] = useState<RentalState | null>(null)
  const [cars, setCars] = useState<Car[]>([])
  const [zones, setZones] = useState<Zone[]>([])
  const mapKey = `carsharing.map.${session.user.user_id}`
  const [around, setAround] = useState<Point>(
    () => JSON.parse(sessionStorage.getItem(`${mapKey}.origin`) ?? 'null') ?? center,
  )
  const initialAround = useRef(around)
  const rentalPanel = useRef<HTMLElement>(null)
  const revision = useRef(0)
  const [selected, setSelected] = useState(() => sessionStorage.getItem(`${mapKey}.car`) ?? '')
  const lastCarKey = `${mapKey}.rented-car`
  const [lastCar, setLastCar] = useState(() => readCarIdentity(lastCarKey))
  const [busy, setBusy] = useState(true)
  const [notice, setNotice] = useState('')
  const [overviewUnavailable, setOverviewUnavailable] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const car = cars.find((result) => result.car_id === selected) ?? cars[0]
  const { booking, trip } = active ?? {}
  const occupied = booking?.car_id ?? trip?.car_id
  const rentedCar =
    cars.find((result) => result.car_id === occupied) ??
    (lastCar?.car_id === occupied ? lastCar : null)
  const licenseStatus = user.license_status
  const canBook = licenseStatus === 'verified'

  const call = useCallback(
    async <T,>(path: string, options?: RequestInit): Promise<T> => {
      try {
        return (await request<T>(path, options, session.token)).data
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 401) expire()
        throw failure
      }
    },
    [session, expire],
  )

  const perform = useCallback(
    async (action: () => Promise<void>) => {
      const current = ++revision.current
      setBusy(true)
      setError(null)
      setNotice('')
      try {
        await action()
      } catch (failure) {
        if (current !== revision.current) return
        if (failure instanceof ApiError && failure.status === 401) expire()
        else setError(failure)
      } finally {
        if (current === revision.current) setBusy(false)
      }
    },
    [expire],
  )

  const loadAccount = useCallback(async () => {
    const current = revision.current
    const account = await call<User>('/auth/me')
    if (current === revision.current) setUser(account)
  }, [call])
  const loadActive = useCallback(async () => {
    const current = revision.current
    const { data, serverTime } = await request<ActiveRental>('/rentals/active', {}, session.token)
    if (current !== revision.current) return
    const { booking, trip } = data
    const carId = booking?.car_id ?? trip?.car_id
    if (carId) forgetCommand(session, '/bookings', { car_id: carId })
    if (trip && trip.status !== 'finished') {
      const applied = trip.status === 'waiting' ? 'wait' : 'resume'
      forgetCommand(session, `/trips/${trip.trip_id}/${applied}`)
    }
    setActive({ trip, booking: booking && timedBooking(booking, serverTime) })
  }, [session])
  const loadMap = useCallback(
    async (point: Point) => {
      const current = revision.current
      const query = new URLSearchParams({
        lat: String(point.lat),
        lon: String(point.lon),
        radius_m: '10000',
      })
      const [nearby, enabled] = await Promise.all([
        call<Items<Car>>(`/cars/nearby?${query}`),
        call<Items<Zone>>('/zones'),
      ])
      if (current !== revision.current) return
      setAround(point)
      sessionStorage.setItem(`${mapKey}.origin`, JSON.stringify(point))
      setCars(nearby.items)
      setZones(enabled.items)
    },
    [call, mapKey],
  )

  const loadOverview = useCallback(
    async (point: Point) => {
      const current = revision.current
      const results = await Promise.allSettled([loadAccount(), loadActive(), loadMap(point)])
      if (current !== revision.current) return
      const failure = results.find((result) => result.status === 'rejected')
      setOverviewUnavailable(Boolean(failure))
      if (failure) throw failure.reason
    },
    [loadAccount, loadActive, loadMap],
  )

  useEffect(() => {
    void perform(() => loadOverview(initialAround.current))
  }, [loadOverview, perform])

  useEffect(() => {
    if (!booking || busy) return
    const timer = window.setTimeout(
      () => {
        void perform(async () => {
          setActive({ booking: null, trip: null })
          setNotice('Срок брони истёк.')
          await loadOverview(around)
        })
      },
      Math.max(0, booking.deadline - performance.now()),
    )
    return () => window.clearTimeout(timer)
  }, [around, booking, busy, loadOverview, perform])

  function go(pageId: Page) {
    setNotice('')
    setError(null)
    window.location.hash = pageId
  }

  function submitLicense(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = new FormData(form)
    void perform(async () => {
      await call('/auth/me/license', {
        method: 'PUT',
        body: JSON.stringify(Object.fromEntries(data)),
      })
      await loadAccount()
      form.reset()
    })
  }

  function book(car: Car) {
    void perform(async () => {
      const identity = { car_id: car.car_id, model: car.model, plate: car.plate }
      setLastCar(identity)
      rememberCar(lastCarKey, identity)
      const { data, serverTime } = await command<Booking>(session, '/bookings', {
        car_id: car.car_id,
      })
      setActive({ booking: timedBooking(data, serverTime), trip: null })
      await loadActive()
    })
  }

  function handleBooking(booking: Booking, action: 'start' | 'cancel') {
    void perform(async () => {
      const path = `/bookings/${booking.booking_id}/${action}`
      if (action === 'start') {
        const { data: trip } = await command<Trip>(session, path)
        setActive({ booking: null, trip })
        await loadActive()
      } else {
        await command<Booking>(session, path)
        setActive({ booking: null, trip: null })
        setNotice('Бронь отменена.')
        await loadOverview(around)
      }
    })
  }

  function handleTrip(trip: Trip, action: 'wait' | 'resume' | 'finish') {
    void perform(async () => {
      const { data: updated } = await command<Trip>(session, `/trips/${trip.trip_id}/${action}`)
      if (action === 'finish') {
        setActive({ booking: null, trip: null })
        go('history')
      } else {
        setActive({ booking: null, trip: updated })
      }
    })
  }

  if (page === 'profile') {
    const licenseForm = (
      <form className="form license-form" onSubmit={submitLicense}>
        <label>
          Номер удостоверения
          <input
            name="number"
            type="text"
            inputMode="numeric"
            pattern="[0-9]{10}"
            minLength={10}
            maxLength={10}
            required
          />
        </label>
        <label>
          Действует до
          <input name="expires_on" type="date" required />
        </label>
        <button className="primary" type="submit" disabled={busy}>
          Отправить на проверку
        </button>
      </form>
    )

    return (
      <section className="panel single" aria-busy={busy}>
        <h1>Профиль</h1>
        <ErrorNotice error={error} />
        <div className="license-status">
          <h2>Водительское удостоверение</h2>
          <p className={canBook ? 'paid' : 'muted'} role="status">
            {licenseLabels[licenseStatus]}
          </p>
        </div>
        {licenseStatus === 'pending' && (
          <button
            className="secondary"
            type="button"
            disabled={busy}
            onClick={() => void perform(loadAccount)}
          >
            Обновить статус
          </button>
        )}
        {licenseStatus === 'missing' || licenseStatus === 'expired' ? (
          licenseForm
        ) : (
          <details className="license-edit" key={licenseStatus}>
            <summary>Заменить удостоверение</summary>
            {licenseForm}
          </details>
        )}
        <dl className="facts account-details">
          <div>
            <dt>Электронная почта</dt>
            <dd>{user.email}</dd>
          </div>
          <div>
            <dt>ID клиента</dt>
            <dd>
              <code>{user.user_id}</code>
            </dd>
          </div>
        </dl>
      </section>
    )
  }

  if (page === 'history') return <History load={call} />

  const renting = Boolean(booking || trip)
  const chooseCar = (id: string) => {
    setSelected(id)
    sessionStorage.setItem(`${mapKey}.car`, id)
  }

  return (
    <div className="workspace">
      <Suspense
        fallback={
          <div className="map-panel">
            <p className="map-fallback" role="status">
              Загружаем карту…
            </p>
          </div>
        }
      >
        <RentalMap
          cars={renting ? emptyCars : cars}
          zones={zones}
          around={around}
          selected={car?.car_id}
          select={chooseCar}
          busy={busy}
          rentalPanel={rentalPanel}
          search={renting ? undefined : (point) => void perform(() => loadOverview(point))}
        />
      </Suspense>
      <section
        className="panel rental"
        ref={rentalPanel}
        aria-label="Управление арендой"
        aria-busy={busy}
      >
        <ErrorNotice error={error} />
        {(overviewUnavailable || (!busy && !renting && !car)) && (
          <button
            className="secondary"
            type="button"
            disabled={busy}
            onClick={() => void perform(() => loadOverview(around))}
          >
            {overviewUnavailable ? 'Повторить загрузку' : 'Обновить список'}
          </button>
        )}
        {notice && (
          <p className="notice" role="status">
            {notice}
          </p>
        )}
        {booking ? (
          <BookingPanel
            booking={booking}
            car={rentedCar}
            busy={busy}
            act={(action) => handleBooking(booking, action)}
          />
        ) : trip ? (
          <TripPanel
            trip={trip}
            car={rentedCar}
            busy={busy}
            act={(action) => handleTrip(trip, action)}
          />
        ) : car ? (
          <>
            <div className="car-card">
              <div className="car-heading">
                <h1>{car.model}</h1>
                <span className="plate">{car.plate}</span>
              </div>
              <p className="muted">
                {car.tariff.name} · {distanceFromSearchCenter(car.distance_m)}
              </p>
              <dl className="rates">
                <div>
                  <dt>Движение</dt>
                  <dd>
                    <strong>{money(car.tariff.drive_kopecks_per_min)}</strong> <span>/ мин</span>
                  </dd>
                </div>
                <div>
                  <dt>Ожидание</dt>
                  <dd>
                    <strong>{money(car.tariff.wait_kopecks_per_min)}</strong> <span>/ мин</span>
                  </dd>
                </div>
              </dl>
            </div>
            {canBook ? (
              <button
                className="primary"
                type="button"
                disabled={busy || !active}
                onClick={() => book(car)}
              >
                Забронировать
              </button>
            ) : (
              <div className="license-gate">
                <p className="muted">
                  {licenseStatus === 'pending'
                    ? 'Бронь доступна после проверки удостоверения.'
                    : 'Для брони нужно подтверждённое удостоверение.'}
                </p>
                <a className="primary" href="#profile" onClick={() => go('profile')}>
                  {licenseStatus === 'pending' ? 'Проверить статус' : 'Указать удостоверение'}
                </a>
              </div>
            )}
            <label className="car-picker">
              <span>
                Свободные автомобили{' '}
                <span className="car-count" aria-hidden="true">
                  {cars.length}
                </span>
              </span>
              <select value={car.car_id} onChange={(event) => chooseCar(event.target.value)}>
                {cars.map((result) => (
                  <option key={result.car_id} value={result.car_id}>
                    {result.model} · {result.plate}
                  </option>
                ))}
              </select>
            </label>
          </>
        ) : (
          <>
            <h1>Автомобили</h1>
            <p className="muted" role="status">
              {busy
                ? 'Ищем автомобили…'
                : error
                  ? 'Попробуйте загрузить данные ещё раз.'
                  : 'В этой области нет свободных автомобилей.'}
            </p>
          </>
        )}
      </section>
    </div>
  )
}

function BookingPanel({
  booking,
  car,
  busy,
  act,
}: {
  booking: TimedBooking
  car: CarIdentity | null
  busy: boolean
  act: (action: 'start' | 'cancel') => void
}) {
  const [now, setNow] = useState(() => performance.now())
  const seconds = Math.max(0, Math.ceil((booking.deadline - now) / 1000))
  useEffect(() => {
    const tick = window.setInterval(() => setNow(performance.now()), 1000)
    return () => window.clearInterval(tick)
  }, [])

  return (
    <>
      <h1>Автомобиль забронирован</h1>
      <RentalIdentity car={car} id={booking.car_id} />
      <div className="countdown">
        <span>До конца брони</span>
        <strong role="timer">
          {Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, '0')}
        </strong>
      </div>
      <div className="actions">
        <button
          className="primary"
          type="button"
          disabled={busy || !seconds}
          onClick={() => act('start')}
        >
          Открыть и начать поездку
        </button>
        <button
          className="secondary"
          type="button"
          disabled={busy || !seconds}
          onClick={() => act('cancel')}
        >
          Отменить бронь
        </button>
      </div>
    </>
  )
}

function RentalIdentity({ car, id }: { car: CarIdentity | null; id: string }) {
  return car ? (
    <p className="rental-identity">
      <strong>{car.model}</strong>
      <span className="plate">{car.plate}</span>
    </p>
  ) : (
    <details className="rental-identity">
      <summary>Данные автомобиля</summary>
      <code>{id}</code>
    </details>
  )
}

function History({ load }: { load: <T>(path: string, options?: RequestInit) => Promise<T> }) {
  const [rows, setRows] = useState<Trip[] | null>(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const pending = rows?.some((item) => item.payment_status === 'pending') ?? false

  const [revision, setRevision] = useState(0)
  const refresh = useCallback(() => {
    setBusy(true)
    setRevision((value) => value + 1)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    void load<Items<Trip>>('/trips', { signal: controller.signal }).then(
      ({ items }) => {
        if (controller.signal.aborted) return
        setRows(items)
        setError(null)
        setBusy(false)
      },
      (failure: unknown) => {
        if (controller.signal.aborted) return
        setError(failure)
        setBusy(false)
      },
    )
    return () => controller.abort()
  }, [load, revision])
  useEffect(() => {
    if (!pending || busy) return
    const timer = window.setTimeout(refresh, 5000)
    return () => window.clearTimeout(timer)
  }, [busy, pending, refresh])

  return (
    <section className="panel single" aria-busy={busy}>
      <div className="section-title">
        <h1>История поездок</h1>
        <button className="secondary" type="button" disabled={busy} onClick={refresh}>
          Обновить
        </button>
      </div>
      <ErrorNotice error={error} />
      {rows?.length === 0 && <p className="muted">Завершённых поездок пока нет.</p>}
      {!rows && busy && (
        <p className="muted" role="status">
          Загружаем поездки…
        </p>
      )}
      {rows && (
        <ul className="history">
          {rows.map((item) => (
            <li key={item.trip_id}>
              <div className="trip-summary">
                <div>
                  <strong>{tripDate.format(new Date(item.started_at))}</strong>
                  <p className="muted">Поездка завершена</p>
                </div>
                <div className="trip-total">
                  <strong>{item.total_kopecks !== null && money(item.total_kopecks)}</strong>
                  <span className={item.payment_status === 'paid' ? 'paid' : 'muted'}>
                    {item.payment_status === 'paid' ? 'Оплачено' : 'Ожидает оплаты'}
                  </span>
                </div>
              </div>
              <details>
                <summary>Данные поездки</summary>
                <dl className="facts">
                  <div>
                    <dt>ID поездки</dt>
                    <dd>
                      <code>{item.trip_id}</code>
                    </dd>
                  </div>
                  <div>
                    <dt>Сумма в копейках</dt>
                    <dd>
                      <code>{item.total_kopecks}</code>
                    </dd>
                  </div>
                </dl>
              </details>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

function TripPanel({
  trip,
  car,
  busy,
  act,
}: {
  trip: Trip
  car: CarIdentity | null
  busy: boolean
  act: (action: 'wait' | 'resume' | 'finish') => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const waiting = trip.status === 'waiting'

  return (
    <>
      <h1 aria-live="polite">{waiting ? 'Режим ожидания' : 'Поездка началась'}</h1>
      <RentalIdentity car={car} id={trip.car_id} />
      <p className="muted">Начало поездки в {tripTime.format(new Date(trip.started_at))}</p>
      <div className="actions">
        <button
          className="primary"
          type="button"
          disabled={busy}
          onClick={() => act(waiting ? 'resume' : 'wait')}
        >
          {waiting ? 'Продолжить поездку' : 'Перейти в ожидание'}
        </button>
        <button
          className="secondary"
          type="button"
          disabled={busy}
          onClick={() => dialog.current?.showModal()}
        >
          Завершить поездку
        </button>
      </div>
      <dialog ref={dialog} aria-labelledby="finish-heading">
        <h2 id="finish-heading">Завершить поездку?</h2>
        <p className="muted">
          Оставьте автомобиль в отмеченной на карте зоне. После завершения появится сумма к оплате.
        </p>
        <div className="actions">
          <button
            className="secondary"
            type="button"
            autoFocus
            onClick={() => dialog.current?.close()}
          >
            Вернуться к поездке
          </button>
          <button
            className="primary"
            type="button"
            disabled={busy}
            onClick={() => {
              dialog.current?.close()
              act('finish')
            }}
          >
            Завершить
          </button>
        </div>
      </dialog>
    </>
  )
}

function timedBooking(booking: Booking, serverTime: number): TimedBooking {
  const now = Math.max(Date.parse(booking.created_at), serverTime || Date.now())
  return { ...booking, deadline: performance.now() + Date.parse(booking.expires_at) - now }
}

function readCarIdentity(key: string): CarIdentity | null {
  try {
    const car = JSON.parse(sessionStorage.getItem(key) ?? 'null') as CarIdentity | null
    return car &&
      typeof car.car_id === 'string' &&
      typeof car.model === 'string' &&
      typeof car.plate === 'string'
      ? car
      : null
  } catch {
    return null
  }
}

function distanceFromSearchCenter(distance: number): string {
  if (distance < 50) return 'у центра поиска'
  const formatted = new Intl.NumberFormat('ru-RU', {
    style: 'unit',
    unitDisplay: 'short',
    unit: distance < 1000 ? 'meter' : 'kilometer',
    maximumFractionDigits: distance < 1000 ? 0 : 1,
  }).format(distance < 1000 ? distance : distance / 1000)
  return `${formatted} от центра поиска`
}

function rememberCar(lastCarKey: string, identity: CarIdentity) {
  try {
    sessionStorage.setItem(lastCarKey, JSON.stringify(identity))
  } catch {
    return
  }
}
