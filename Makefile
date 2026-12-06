.PHONY: run db-up db-down db-logs requirements

# Запуск FastAPI в режиме разработки
run:
	uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Поднятие PostgreSQL и Redis в Docker
db-up:
	docker run -d --name aibot-postgres -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=aibot -p 5432:5432 postgres:16-alpine
	docker run -d --name aibot-redis -p 6379:6379 redis:7-alpine

# Остановка и удаление контейнеров БД и Redis
db-down:
	docker stop aibot-postgres aibot-redis || true
	docker rm aibot-postgres aibot-redis || true

# Просмотр логов контейнеров
db-logs:
	docker logs -f aibot-postgres

# Экспорт зависимостей из uv в requirements.txt (требуется по структуре ТЗ)
requirements:
	uv export --no-hashes -o requirements.txt
