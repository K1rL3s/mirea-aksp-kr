## АННОТАЦИЯ

Ключевые слова: каршеринг, микросервисы, геопоиск, бронирование, телеметрия, событийный обмен.

Цель работы - разработать архитектуру клиент-серверной системы каршеринга и реализовать её прототип. По результатам анализа предметной области сформулированы требования и обоснован выбор технологий. Прототип на Docker Compose позволяет пройти сценарий от поиска автомобиля до учёта оплаты с помощью симулятора и тестового вебхука. На локальном стенде 95-й процентиль времени геопоиска составил 116,57 мс, покрытие строк серверного кода - 94,71 %. Для проверки целевой доступности необходимо длительное наблюдение на сервере.

Keywords: car sharing, microservices, geospatial search, booking, telemetry, event-driven communication.

The aim of the coursework is to design a client-server architecture for a car-sharing system and implement its prototype. The domain analysis informs the requirements and the choice of technologies. The Docker Compose prototype supports the full workflow from finding a car to recording payment using a vehicle simulator and a test webhook. On the local testbed, geospatial search took 116.57 ms at the 95th percentile and server-side line coverage reached 94.71%. Verifying the availability target requires long-term monitoring on a server.
