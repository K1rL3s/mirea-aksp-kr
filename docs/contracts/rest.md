# Контракт REST v1

## Граница API

nginx проксирует `/api/v1/*` в `auth-gw` с сохранением пути. Для доступа к `/grafana/` нужно войти в Grafana. Шлюз назначает запросу UUID и передаёт его в заголовке `X-Request-ID`. Этот же идентификатор попадает в ответ, журналы и внутренние вызовы. Внешние `X-Request-ID`, `X-User-ID`, `X-User-Role` и `X-Driver-License-Status` удаляются. Порты сервисов, хранилища, `/internal/v1/*`, `/health` и `/metrics` доступны внутри Compose. `GET /health` возвращает `200 {"status":"ok"}` при готовности и `503` при недоступности обязательной зависимости.

Публичные операции требуют JWT в `Authorization: Bearer <token>`, кроме регистрации и входа. Шлюз проверяет подпись, `exp`, `iss=auth-gw`, `aud=carsharing-api`, `sub` (UUID пользователя) и `role` (`client` или `operator`). JWT действует 30 минут. После истечения клиент входит заново и запрашивает активную аренду. Шлюз пропускает только маршруты из таблиц для разрешённых ролей. В сервис идут путь без `/api/v1`, `X-User-ID` и `X-User-Role`. Для новой брони шлюз читает статус удостоверения в `auth` и передаёт `X-Driver-License-Status`. `rental` проверяет владельца брони или поездки и роль оператора для платёжной заглушки.

Для вызова от шлюза или сервиса используется `Authorization: Bearer <service-token>` с отдельным секретом на пару отправитель-получатель. Получатель проверяет токен и разрешение на путь. Заголовки пользователя принимает только от `auth-gw`. У повторного запроса с прежним `Idempotency-Key` будет новый `X-Request-ID`. По нему можно найти в журналах все вызовы одной попытки.

## Типы и ошибки

Идентификаторы ресурсов, запросов, команд, событий и ключи идемпотентности имеют формат UUID. JSON использует `snake_case`. Даты со временем передаются в UTC по RFC 3339 с суффиксом `Z`. Суммы и ставки задаются целыми копейками от 0 до 9 223 372 036 854 775 807, валюта стенда - RUB. Координата `Point` имеет вид `{"lat":55.732,"lon":37.511}` в градусах WGS 84. Допустимы конечные `lat` от -90 до 90 и `lon` от -180 до 180. Многоугольник `polygon` задаётся массивом таких точек с замкнутым внешним кольцом, минимум 4 точки вместе с повтором первой. Расстояния выражены в метрах.

Ошибка возвращается как `{"error":{"code":"outside_finish_zone","message":"Точка вне зоны завершения","request_id":"<uuid>"}}`. Машинный код определяет реакцию клиента, текст предназначен человеку. Общие ошибки перечислены в таблице.

| HTTP | `error.code` | Условие |
| --- | --- | --- |
| 401 | `unauthorized` | Недействительные учётные данные или токен |
| 403 | `forbidden` | Недопустимая роль |
| 404 | `not_found` | Ресурс отсутствует, в том числе при попытке клиента обратиться к чужому заказу |
| 409 | `idempotency_conflict` | Ключ уже связан с другим телом запроса |
| 409 | `operation_in_progress` | Над тем же объектом ещё выполняется несовместимая команда |
| 422 | `validation_error` | Ошибка структуры, типа, диапазона, координат или геометрии |
| 429 | `rate_limited` | Превышен лимит запросов на nginx |
| 503 | `dependency_unavailable` | Владелец операции или его необходимая зависимость недоступны |
| 504 | `vehicle_timeout` | Подтверждение команды автомобиля не получено в срок |

`X-Request-ID` выставляет шлюз и для своих ошибок. Если nginx отклоняет запрос до шлюза, он сам присваивает UUID и возвращает его в заголовке и теле ошибки. Все коды для бизнес-условий указаны рядом с операциями.

## Операции клиента

Пути в таблицах указаны после общего префикса `/api/v1`. В графе «Ответ» имена типов соответствуют описаниям после таблиц.

| Метод и путь | Владелец | Запрос | Ответ | Особые ошибки |
| --- | --- | --- | --- | --- |
| `POST /auth/register` | `auth-gw` | `email`, `password` | `201 User`, роль `client` | `409 email_exists` |
| `POST /auth/login` | `auth-gw` | `email`, `password` | `200`, `access_token`, `token_type: "bearer"`, `expires_in: 1800` (с), `user: User` | `401 unauthorized` |
| `GET /auth/me` | `auth-gw` | JWT клиента или оператора | `200 User` | |
| `PUT /auth/me/license` | `auth-gw` | `number` (строка из 10 цифр), `expires_on` (дата ISO) | `200 License` | `409 license_in_use` |
| `GET /cars/nearby` | `fleet` | `lat`, `lon`, `radius_m` (целое 1-10000) | `200 {"items":[Car, ...]}`, у каждой машины `distance_m` (число), сортировка по расстоянию, затем по `car_id` | |
| `GET /zones` | `fleet` | Без параметров | `200 {"items":[Zone, ...]}`, только действующие зоны | |
| `GET /rentals/active` | `rental` | Без параметров | `200`, `booking: Booking` или `trip: Trip` с пустым вторым полем, оба `null` при отсутствии аренды | |
| `POST /bookings` | `rental` | `car_id` | `201 Booking` | `403 license_unverified`, `409 car_unavailable`, `409 client_busy` |
| `GET /bookings/{booking_id}` | `rental` | Без тела | `200 Booking` | |
| `POST /bookings/{booking_id}/cancel` | `rental` | `{}` | `200 Booking` | `409 booking_inactive` |
| `POST /bookings/{booking_id}/start` | `rental` | `{}` | `201 Trip` | `409 booking_inactive`, `409 vehicle_rejected`, `504 vehicle_timeout` |
| `GET /trips/{trip_id}` | `rental` | Без тела | `200 Trip` | |
| `POST /trips/{trip_id}/wait` | `rental` | `{}` | `200 Trip` | `409 invalid_trip_state` |
| `POST /trips/{trip_id}/resume` | `rental` | `{}` | `200 Trip` | `409 invalid_trip_state` |
| `POST /trips/{trip_id}/finish` | `rental` | `{}` | `200 Trip` | `409 invalid_trip_state`, `409 outside_finish_zone`, `409 fare_overflow`, `409 telemetry_unavailable`, `409 vehicle_rejected`, `504 vehicle_timeout` |
| `GET /trips` | `rental` | Без параметров | `200 {"items":[Trip, ...]}`, завершённые поездки клиента от новых к старым по `ended_at`, затем по `trip_id` | |

Регистрация и вход доступны без JWT. Шлюз выдаёт JWT и клиенту, и оператору. Для `GET /auth/me` нужен JWT клиента или оператора, для остальных защищённых операций в таблице нужна роль `client`. `auth-gw` нормализует email (обрезает крайние пробелы и приводит к нижнему регистру). Длина пароля - 8-128 символов. Сервис хранит только хеш пароля. `User` содержит `user_id`, `email`, `role`, `license_status`. `License` содержит `status` и `expires_on`. Статусы удостоверения в API - `missing`, `pending`, `verified`, `expired`. `missing` означает отсутствие записи, `expired` вычисляется по дате UTC (`expires_on` включительно). Ввод нового номера или срока переводит удостоверение в `pending`. Повтор `PUT` с прежними данными сохраняет текущий статус.

`Car` содержит `car_id`, `plate`, `model`, `position: Point`, `tariff: Tariff`. `Tariff` включает `tariff_id`, `name`, `drive_kopecks_per_min`, `wait_kopecks_per_min`. `Zone` включает `zone_id`, `name`, `district`, `polygon` и `enabled`. `district` хранится как непустая строка района. `enabled` имеет тип boolean.

`Booking` включает `booking_id`, `car_id`, `status` (`active`, `cancelled`, `expired`, `used`), `created_at`, `expires_at`. `Trip` включает `trip_id`, `booking_id`, `car_id`, `status` (`driving`, `waiting`, `finished`), `started_at`, `ended_at`, `total_kopecks` и `payment_status` (`pending`, `paid`). До завершения три последних поля равны `null`.

Для каждого POST, изменяющего бронь или поездку, нужен `Idempotency-Key`. Ключ действует в пределах одного пользователя, метода и пути с конкретными идентификаторами. Повтор с тем же нормализованным телом возвращает сохранённые HTTP-статус и JSON успешной операции либо код окончательного отказа устройства. Идентификатор HTTP-запроса в заголовке и теле ошибки относится к текущему вызову. Запрос с другим телом возвращает `409 idempotency_conflict`. Неуспешные проверки до записи можно повторить. При тайм-ауте сервис сохраняет попытку. Повтор с тем же ключом продолжает её с прежним `command_id`. Несовместимый переход или попытка выполнить ту же незавершённую команду с другим ключом получает `409 operation_in_progress`. Успешная отмена или истечение брони исключают её использование, даже если открытие было подтверждено. Порядок хранения попыток описан в [модели данных](data.md).

## Операции оператора

| Метод и путь | Владелец | Запрос | Ответ | Особые ошибки |
| --- | --- | --- | --- | --- |
| `PUT /operator/users/{user_id}/license/verification` | `auth-gw` | `status: "verified"`, проверенные `number` и `expires_on` | `200 License` | `409 license_unavailable`, если сведений нет или срок истёк, `409 license_changed`, если данные изменились |
| `GET /operator/cars` | `fleet` | Без параметров | `200 {"items":[ManagedCar, ...]}` | |
| `PUT /operator/cars/{car_id}` | `fleet` | `plate`, `model`, `tariff_id`, `enabled`, `position: Point` | `201` при создании, `200` при замене, тело `ManagedCar` | `404 not_found` при отсутствии тарифа, `409 plate_exists` |
| `GET /operator/cars/{car_id}/telemetry` | `iot` | Без тела | `200 Telemetry` | `404 telemetry_unavailable` |
| `GET /operator/tariffs` | `fleet` | Без параметров | `200 {"items":[Tariff, ...]}` | |
| `PUT /operator/tariffs/{tariff_id}` | `fleet` | `name`, `drive_kopecks_per_min`, `wait_kopecks_per_min` | `201` при создании, `200` при замене, тело `Tariff` | |
| `GET /operator/zones` | `fleet` | Без параметров | `200 {"items":[Zone, ...]}` | |
| `PUT /operator/zones/{zone_id}` | `fleet` | `name`, `district`, `polygon`, `enabled` | `201` при создании, `200` при замене, тело `Zone` | |
| `POST /payments/webhook` | `rental` | `event_id`, `trip_id`, `amount_kopecks`, `status: "succeeded"` | `200 {"status":"ok"}` | `409 payment_event_conflict`, `409 payment_not_pending`, `409 payment_amount_mismatch` |

Для подтверждения удостоверения оператор указывает номер и срок из тестовых сведений. `auth-gw` сверяет их с текущей записью и меняет статус одной транзакцией под блокировкой удостоверения. Учётную запись оператора создаёт стенд при начальном заполнении.

`ManagedCar` содержит все поля `Car` и дополнительно `enabled`, `occupied`. Оператор задаёт исходное положение при создании и может менять его до первой телеметрии. После первой телеметрии изменение `position` через этот PUT не перекрывает координаты симулятора. Повтор PUT с тем же телом оставляет запись в том же состоянии. Ставки целые и неотрицательные. Отключённые машины и зоны хранятся для операторских запросов. Действие тарифа фиксируется в брони, поэтому изменение ставки не пересчитывает ранее созданные брони и поездки.

Платёжная заглушка доступна только оператору через шлюз. Нативный маршрут сервиса `rental` - `POST /payments/webhook`. Поддерживается статус `succeeded`. Другие значения дают `422 validation_error`. Ключ повтора - `event_id` из тела. Совпадение сохранённых `trip_id` и `amount_kopecks` даёт прежний `ok`. Совпадение ID при отличии поездки или суммы даёт `409 payment_event_conflict` до проверки состояния поездки. Новый ID для уже оплаченной или незавершённой поездки даёт `409 payment_not_pending`. При первой успешной обработке сумма должна точно совпасть с рассчитанной стоимостью. Заглушка не принимает уведомления от внешних провайдеров.

## Межсервисные операции

Адреса указаны в полном виде для внутреннего вызова. Отправитель в каждой строке задан явно. Все запросы ниже можно повторить, они читают текущее состояние.

| Метод и путь | Отправитель и владелец | Запрос | Ответ |
| --- | --- | --- | --- |
| `GET /internal/v1/cars/{car_id}/rental-terms` | `rental` → `fleet` | `car_id` | `200`, `enabled`, `tariff: Tariff`, `pickup_district` (строка или `null`). При отсутствии машины `404 not_found` |
| `POST /internal/v1/zones/finish-check` | `rental` → `fleet` | `{"position": Point}` | `200`, `allowed` (boolean), `zone_id` (UUID или `null`) |
| `GET /internal/v1/cars/{car_id}/telemetry` | `rental` → `iot` | `car_id` | `200 Telemetry` при возрасте замера до 15 с включительно, иначе `404 telemetry_unavailable` |

`fleet` берёт `pickup_district` из действующей зоны, покрывающей последние координаты машины. При пересечении зон для выдачи района или `zone_id` выбирается зона с наименьшим UUID. `rental` использует собственную запись занятости и срок брони. Вызов `rental-terms` проверяет административную доступность автомобиля и возвращает тариф независимо от задержки проекции занятости.

`Telemetry` содержит `car_id`, `observed_at`, `position: Point`, `fuel_pct` (число от 0 до 100), `doors_locked` и `ignition_on` (boolean). Оператор может запрашивать последнее принятое значение с любым возрастом замера, поскольку `observed_at` передаётся в ответе. Граница зоны включается через `ST_Covers` [по документации PostGIS](https://postgis.net/docs/ST_Covers.html).

## Примеры

[Примеры запросов и ответов](rest-examples.json) используют вымышленные данные локального стенда. Координаты и UUID машины для поиска и бронирования взяты из начального заполнения. UUID пользователя, брони и поездки берите из ответов API. Откройте Swagger UI на `/api-docs/` или скачайте схему по `/api-docs/openapi.json`.

| Запрос к локальному стенду | Ответ |
| --- | --- |
| `GET /auth/me` без JWT | `401 unauthorized` |
| `GET /auth/me` с JWT тестового клиента | `200 User`, роль `client` |
| `GET /cars/nearby` с JWT клиента, `lat=55.7558`, `lon=37.6173`, `radius_m=1` или `10000` | `200`, поле `items` содержит машины в пределах радиуса |
| Тот же поиск с `radius_m` меньше 1 или больше 10000 | `422 validation_error` |

В таблице пути даны без `/api/v1`. Команды запуска, входа через Swagger UI и доступа к схемам каждого сервиса приведены в [инструкции](../../README.md).
