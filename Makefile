.PHONY: run db-up up down logs build requirements format lint test check

# Локальный запуск FastAPI (вне Docker)
run:
	uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Поднять только БД и Redis для локальной разработки
db-up:
	docker compose up -d db redis

# Собрать и поднять весь стек (API + БД + Redis + Celery Worker + Beat)
up:
	docker compose up -d --build

# Остановить весь стек
down:
	docker compose down

# Логи всех сервисов
logs:
	docker compose logs -f

# Сборка Docker-образа
build:
	docker build -t aibot-fastapi:latest .

# Экспорт зависимостей в requirements.txt
requirements:
	uv export --no-dev --no-hashes -o requirements.txt

# Автоисправление форматирования, импортов и пустых строк через ruff
format:
	uv run ruff check --fix app tests
	uv run ruff format app tests

# Проверка стиля кода и docstrings через flake8
lint:
	uv run flake8 app tests

# Запуск тестов через pytest
test:
	uv run pytest -v

# Полная проверка перед коммитом: форматирование + линтер + тесты
check: format lint test

# Замер покрытия кода тестами с выводом непокрытых строк
cov:
	uv run pytest --cov=app --cov-report=term-missing --cov-report=html
