# Диаграммы каршеринга «Доеду»

Откройте файлы `.drawio` в draw.io. На локальном стенде на команды открытия и закрытия отвечает симулятор. Оператор подтверждает оплату тестовым уведомлением.

Чтобы проследить путь оплаты до отчёта, начните со схемы [аренды](dfd-rental.drawio). Сервис сохраняет событие вместе с платежом. Публикатор читает его из таблицы исходящих событий (Transactional Outbox) и отправляет в JetStream. Дальше [сервис аналитики](dfd-observability.drawio) записывает платёж в витрину для Grafana.

На схемах развёртывания каждый блок `container` обозначает отдельный контейнер. Шлюз и Grafana подключены к обеим сетям Compose.

| Что посмотреть | Схемы |
| --- | --- |
| Из чего состоит приложение | [Контекст C4](c4-context.drawio), [контейнеры C4](c4-containers.drawio), [компоненты аренды](c4-rental.drawio) |
| В каком порядке идут запросы | [Бронирование](sequence-booking.drawio), [начало и ожидание](sequence-start.drawio), [завершение](sequence-finish.drawio), [оплата](sequence-payment.drawio) |
| Куда идут данные | [Контекст DFD](dfd-context.drawio), [аренда](dfd-rental.drawio), [аналитика и наблюдаемость](dfd-observability.drawio) |
| Как устроены объекты и таблицы | [Модель предметной области аренды](classes-rental.drawio), ER-схемы [доступа](er-auth.drawio), [автопарка](er-fleet.drawio), [аренды](er-rental.drawio) и [аналитики](er-analytics.drawio) |
| Как запускается и поставляется приложение | [Локальный Compose](deployment-local.drawio), [развёртывание на VPS](deployment-vps.drawio), [проверки и публикация образов](ci-pipeline.drawio) |

`RentalWorkflow` задаёт порядок действий, `RentalStore` записывает изменения в базу. Стоимость поездки рассчитывает доменный модуль. [Контракт REST](../contracts/rest.md) · [Модель данных](../contracts/data.md)
