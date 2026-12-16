CONFIG ?= baseline
CONCURRENCY ?= 4
CASES ?= eval own

COMPOSE = CONFIG=$(CONFIG) docker compose
TEST = docker compose -p nimbus-test --profile test

.DEFAULT_GOAL := help
.PHONY: help env up health seed test eval load release down clean

help:  ## Показать команды
	@grep -E '^[a-z]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-8s %s\n", $$1, $$2}'

.env:
	@sh tools/make_env.sh

env: .env  ## Создать .env со случайными токенами (существующий не меняется)

up: .env  ## Собрать и запустить стенд; данные сохраняются
	$(COMPOSE) up -d --build --wait

health:  ## Проверить агента и зависимости; LLM показана отдельно
	@$(COMPOSE) exec -T agent python -m app.cli health

seed:  ## Загрузить данные и обновить индекс; повтор не создаёт дублей и не трогает новые обращения
	@$(COMPOSE) exec -T agent python -m app.seed

test: .env  ## Автотесты в отдельном проекте nimbus-test, без ключа LLM
	@$(TEST) run --rm --build tests; status=$$?; $(TEST) down -v --remove-orphans; exit $$status

eval: .env  ## Оценка на настоящей модели: make eval CONFIG=baseline [CASES="dev"] [ATTEMPTS=2]
	$(COMPOSE) --profile eval run --rm --build eval $(CASES)

load: up  ## Нагрузка на стенд, 30 запросов: make load CONFIG=baseline CONCURRENCY=4
	$(COMPOSE) exec -T agent python -m evals.load $(CONCURRENCY)

release: test  ## Проверка перед выпуском: make release CONFIG=candidate; код возврата 0 — можно выпускать
	$(MAKE) eval CASES=release ATTEMPTS=1
	$(COMPOSE) --profile eval run --rm -T --entrypoint python eval -m evals.gate $(CONFIG)

down:  ## Остановить сервисы, данные остаются в томах
	$(COMPOSE) down

clean:  ## Удалить контейнеры и тома этого проекта: диалоги, индекс, обращения
	$(COMPOSE) down -v --remove-orphans
	$(TEST) down -v --remove-orphans
