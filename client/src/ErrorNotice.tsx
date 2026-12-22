import { ApiError } from './api'

export function ErrorNotice({ error }: { error: unknown }) {
  if (!error) return null
  return (
    <div className="notice error" role="alert">
      {error instanceof ApiError ? error.message : 'Запрос не выполнен. Повторите попытку.'}
      {error instanceof ApiError && error.code === 'outside_finish_zone' && (
        <p>Верните автомобиль в зону завершения и повторите попытку.</p>
      )}
      {error instanceof ApiError && error.requestId && (
        <small>
          ID запроса <code>{error.requestId}</code>
        </small>
      )}
    </div>
  )
}
