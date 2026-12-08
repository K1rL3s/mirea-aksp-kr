# Диаграммы каршеринга «Доеду»

Файлы `.drawio` открываются в draw.io. На стенде симулятор имитирует автомобиль, оператор подтверждает оплату тестовым уведомлением.

| Что посмотреть | Схемы |
| --- | --- |
| Из чего состоит приложение | [Контекст C4](c4-context.drawio), [контейнеры C4](c4-containers.drawio), [компоненты аренды](c4-rental.drawio) |
| В каком порядке идут запросы | [Бронирование](sequence-booking.drawio), [начало и ожидание](sequence-start.drawio), [завершение](sequence-finish.drawio), [оплата](sequence-payment.drawio) |
| Куда идут данные | [Контекст DFD](dfd-context.drawio), [аренда](dfd-rental.drawio), [аналитика и наблюдаемость](dfd-observability.drawio) |
| Как устроены объекты и таблицы | [Модель предметной области аренды](classes-rental.drawio), ER-схемы [доступа](er-auth.drawio), [автопарка](er-fleet.drawio), [аренды](er-rental.drawio) и [аналитики](er-analytics.drawio) |
| Как запускается и поставляется приложение | [Локальный Compose](deployment-local.drawio), [план для VPS](deployment-vps.drawio), [проверки и публикация образов](ci-pipeline.drawio) |

Переходы и расчёт распределены между `RentalWorkflow`, `RentalStore` и доменным модулем. [Контракт REST](../contracts/rest.md) · [Модель данных](../contracts/data.md)
