import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { readSession, request, sessionKey, type Login } from './api'
import { Client } from './Client'
import { ErrorNotice } from './ErrorNotice'

const tabs = [
  ['map', 'Карта'],
  ['history', 'Поездки'],
  ['profile', 'Профиль'],
] as const
export type Page = (typeof tabs)[number][0]

export function App() {
  const [session, setSession] = useState(readSession)
  const [page, setPage] = useState(currentPage)
  const [notice, setNotice] = useState('')
  const mapVisible = session?.user.role === 'client' && page === 'map'

  const expire = useCallback(() => {
    if (!session || readSession()?.token !== session.token) return
    sessionStorage.removeItem(sessionKey)
    setSession(null)
    setNotice('Срок входа истёк. Войдите снова, чтобы продолжить аренду.')
  }, [session])

  useEffect(() => {
    const changed = () => setPage(currentPage())
    window.addEventListener('hashchange', changed)
    return () => window.removeEventListener('hashchange', changed)
  }, [])

  useEffect(() => {
    if (!session) return
    const timer = window.setTimeout(expire, Math.max(0, session.expiresAt - Date.now()))
    return () => window.clearTimeout(timer)
  }, [session, expire])

  return (
    <>
      <a
        className="skip-link"
        href="#content"
        onClick={(event) => {
          event.preventDefault()
          document.getElementById('content')?.focus()
        }}
      >
        К содержанию
      </a>
      <header className={mapVisible ? 'topbar map-topbar' : 'topbar'}>
        <div className="topbar-inner">
          <a href="#map" className="brand">
            <span className="brand-mark" aria-hidden="true" />
            Доеду
          </a>
          {session?.user.role === 'client' && (
            <nav aria-label="Разделы клиента">
              {tabs.map(([id, label]) => (
                <a key={id} href={`#${id}`} aria-current={page === id ? 'page' : undefined}>
                  {label}
                </a>
              ))}
            </nav>
          )}
          {session && (
            <button
              className="logout"
              type="button"
              onClick={() => {
                sessionStorage.removeItem(sessionKey)
                setSession(null)
              }}
            >
              Выйти
            </button>
          )}
        </div>
      </header>
      <main
        id="content"
        className={mapVisible ? 'map-shell' : session ? 'shell' : 'shell auth-shell'}
        tabIndex={-1}
      >
        {!session ? (
          <Credentials
            notice={notice}
            authenticated={(login) => {
              const next = {
                token: login.access_token,
                expiresAt: Date.now() + login.expires_in * 1000,
                user: login.user,
              }
              sessionStorage.setItem(sessionKey, JSON.stringify(next))
              window.location.hash = 'map'
              setNotice('')
              setSession(next)
            }}
          />
        ) : session.user.role === 'operator' ? (
          <section className="panel single">
            <h1>Рабочее место оператора</h1>
            <p>{session.user.email}</p>
            <div className="actions">
              <a className="primary" href="/api-docs/">
                Команды в Swagger UI
              </a>
              <a className="secondary" href="/grafana/">
                Показатели в Grafana
              </a>
            </div>
          </section>
        ) : (
          <Client key={session.token} session={session} page={page} expire={expire} />
        )}
      </main>
    </>
  )
}

function currentPage(): Page {
  const hash = window.location.hash.slice(1)
  return hash === 'history' || hash === 'profile' ? hash : 'map'
}

function Credentials({
  authenticated,
  notice,
}: {
  authenticated: (login: Login) => void
  notice: string
}) {
  const [register, setRegister] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError(null)
    setBusy(true)
    const fields = new FormData(event.currentTarget)
    const options = {
      method: 'POST',
      body: JSON.stringify({ email: fields.get('email'), password: fields.get('password') }),
    }
    try {
      if (register) {
        await request('/auth/register', options)
        setRegister(false)
      }
      authenticated((await request<Login>('/auth/login', options)).data)
    } catch (failure) {
      setError(failure)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="panel signin">
      <h1>{register ? 'Создать аккаунт' : 'Войти в «Доеду»'}</h1>
      {notice && (
        <p className="notice" role="status">
          {notice}
        </p>
      )}
      <ErrorNotice error={error} />
      <form className="form" onSubmit={submit}>
        <label>
          Электронная почта
          <input name="email" type="email" autoComplete="email" required />
        </label>
        <label>
          Пароль
          <input
            name="password"
            type="password"
            autoComplete={register ? 'new-password' : 'current-password'}
            minLength={8}
            maxLength={128}
            required
          />
        </label>
        <button className="primary" disabled={busy} type="submit">
          {register ? 'Зарегистрироваться' : 'Войти'}
        </button>
        <button
          className="text-action"
          disabled={busy}
          type="button"
          onClick={() => {
            setRegister(!register)
            setError(null)
          }}
        >
          {register ? 'У меня уже есть аккаунт' : 'Создать аккаунт'}
        </button>
      </form>
    </section>
  )
}
