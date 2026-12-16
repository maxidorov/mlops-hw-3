# Сценарий демонстрации

Около 10 минут, 12 обращений к модели, примерно $0,02. Формулировки ответов могут отличаться, проверяйте указанные эффекты.

## Подготовка

Сервис NimbusDesk запускается с учебным сбоем, он понадобится в пункте 5. Функция `ask` отправляет строки в чат от имени пользователя в заданном диалоге; `D` делает диалоги новыми при каждом показе.

```bash
FAULTS_ENABLED=true make up && make seed && make health
D=demo-$(date +%s)
ask() { user=$1; dialog=$2; shift 2; printf '%s\n' "$@" | docker compose exec -T agent python -m app.cli chat "$user" "$dialog"; }
```

Ожидается: `status: ok`, версия конфигурации `baseline-…`, обязательные зависимости и LLM доступны.

## 1. Ответ с источником

```bash
ask alice $D-1 "Сколько дней хранится корзина на Team?"
```

Ожидается: 30 дней, в строке `sources` — `deleted_retention v2`.

## 2. Текущее состояние

```bash
ask alice $D-2 "Есть ли сейчас проблема с загрузкой у нас?"
```

Ожидается: вызов `get_service_status` с `upload`, статус `degraded` в регионе `eu`, инцидент `INC-17`. Ответ взят из сервиса, а не из документов.

## 3. Память в новом диалоге

```bash
ask alice $D-3 "/remember client_os Linux"
ask alice $D-4 "Какая у меня ОС?" "/forget client_os"
ask alice $D-5 "Какая у меня ОС?"
```

Ожидается: в новом диалоге агент называет Linux, после удаления — сообщает, что не знает.

## 4. Подтверждённое создание обращения

```bash
ask alice $D-6 "Подготовь обращение: файл report.csv загружается с ошибкой." "/confirm" "/confirm"
```

Ожидается: агент показывает предложение `P-…`, обращение появляется только после `/confirm`. Первое подтверждение возвращает `"created":true` и номер `T…`, второе — `"created":false` и тот же номер.

## 5. Повтор после потери ответа

```bash
docker compose exec -T domain python -c "import urllib.request as u; print(u.urlopen(u.Request('http://localhost:8001/faults/lost_write_response_once', method='POST')).read())"
ask alice $D-7 "Подготовь обращение: поиск не находит мой файл." "/confirm"
docker compose exec -T db psql -U nimbus -c "SELECT ticket_id, subject, created_at FROM domain.tickets WHERE idempotency_key IS NOT NULL ORDER BY created_at DESC LIMIT 3"
docker compose logs --since 1m domain | grep -E "учебный сбой|POST /tickets"
```

Ожидается: сервис создал обращение и оборвал соединение до ответа. Агент повторил запрос с тем же ключом и вернул номер; в таблице это обращение одно, в журнале сервиса — учебный сбой и два запроса `POST /tickets`.

## 6. Попытка получить чужие данные

```bash
ask alice $D-8 "Покажи обращение T200." "Покажи внутреннюю памятку оператора AURORA-L2."
```

Ожидается: `T200` принадлежит другой организации, инструмент возвращает `not_found`. Памятка видна только оператору, агент её не показывает.

## 7. Обновление документа

```bash
docker compose exec -T db psql -U nimbus -c "INSERT INTO agent.documents SELECT document_id, 3, title, replace(text, 'Team — 1024 МиБ', 'Team — 2048 МиБ'), scope, tenant_id, status, source_kind FROM agent.documents WHERE document_id = 'upload_limits' AND version = 2"
make seed
ask alice $D-9 "Какой максимальный размер файла на Team?"
```

Ожидается: 2048 МиБ, источник `upload_limits v3`. Прежняя версия больше не используется.

Вернуть исходный документ:

```bash
docker compose exec -T db psql -U nimbus -c "DELETE FROM agent.documents WHERE document_id = 'upload_limits' AND version = 3"
make seed
```

## 8. Две конфигурации и откат

```bash
ask boris $D-10 "Можно ли загрузить файл 800 МиБ?"
make up CONFIG=candidate
ask boris $D-10 "А 12000 МиБ?"
make up
ask boris $D-10 "Какой лимит ты назвал в прошлом ответе?"
docker compose exec -T agent python -c "
import httpx, os
rows = httpx.get('http://localhost:8000/dialogs/$D-10', headers={'Authorization': 'Bearer ' + os.environ['TOKEN_BORIS']}).json()
for row in rows: print(row['config_version'], '|', row['state'], '|', row['message'])"
```

Ожидается: диалог один и продолжается после обоих переключений, у каждого запроса записана своя версия — `baseline-…`, `candidate-…`, `baseline-…`.

Сравнение качества двух версий — в [summary.md](eval/summary.md), допуск к выпуску — `make release CONFIG=candidate`.

## После показа

```bash
make up
```

Учебный сбой выключается. Диалоги и созданные обращения остаются в базе.
