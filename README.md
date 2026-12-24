# Factor Lab — оркестратор и факторный анализ изменения ЭКпрбк

Часть 3 общей задачи. Сервис сам собирает данные из двух других частей и объясняет, почему
изменился экономический капитал под процентный риск (ЭКпрбк) и NPV портфеля:

```text
источник сделок ──► Factor Lab ──► curve-parser (часть 2): кривая MOEX на дату + 6 шоков IRRBB
   (CSV/HTTP)           │      ──► cashflow-rs (часть 1): потоки, PV, NPV по 7 кривым
                        │
                        ├─ ЭКпрбк = min ΔNPV по стресс-сценариям на каждую отчётную дату
                        ├─ точное разложение изменения по Шепли (пересчёт калькулятором)
                        ├─ факторная модель: нелинейность, взаимодействия, устойчивость
                        └─ LLM (Codex SDK) объясняет только посчитанные факты, числа сверяются
```

## Архитектура

```text
backend/src/factor_lab/
  domain/            кривые и смешение участков, ролл-форвард сделок, метрики ЭКпрбк, точный Шепли
  application/       use cases и порты
    ports.py         DealSource, CurveService, Calculator, RunRepository, Explainer
    pipeline.py      оркестрация прогона
    decomposition.py разложение изменения метрики между датами
    analytics/       универсальная факторная модель (схема, профиль, модель, формы, взаимодействия)
    facts.py         факты с id и путём к источнику для LLM
    verification.py  проверка чисел в тексте LLM
    explanation.py   LLM-слой с запасным детерминированным объяснителем
  adapters/          cashflow-rs HTTP, curve-parser HTTP, источник сделок, PostgreSQL, LLM (codex, template)
  api/               FastAPI
  container.py       композиционный корень
```

Зависимости направлены внутрь: `domain` не знает ни HTTP, ни БД; `application` знает только порты;
конкретные реализации собираются в `container.py`. Заменить LLM — значит реализовать `Explainer`
и указать его в контейнере, метод анализа не меняется.

## Метод

1. **Данные.** Сделки забираются из `DEALS_SOURCE` (файл или HTTP-URL в формате `deals.csv`).
   Для каждой отчётной даты сделки сдвигаются по контрактному графику калькулятора: остаток —
   после последнего платежа до даты, погашенные выбывают.
2. **Кривые.** На каждую дату у curve-parser берётся кривая последнего торгового дня (при
   отсутствии — запускается загрузка с MOEX) вместе с шестью шоками IRRBB.
3. **ЭКпрбк.** NPV по базовой и шести стресс-кривым → ΔNPV по сценариям → минимум.
4. **Точное разложение.** Изменение ЭКпрбк и NPV между датами раскладывается на четыре группы:
   течение времени и амортизация, короткий (≤1 г.), средний (1–5 л.) и длинный (>5 л.) участки
   кривой. Для всех 16 коалиций калькулятор пересчитывает портфель; для смешанных кривых шоки
   строит curve-parser (`POST /api/v1/curves/shock`). Вклады Шепли в сумме равны изменению
   метрики; парные индексы взаимодействия показывают совместное действие. Базовый метод для
   сравнения — изолированные эффекты по одному фактору: их несходимость с изменением — мера
   нелинейности (минимум по сценариям, выпуклость) и взаимодействий.
5. **Факторная модель** на панели «сделка × дата» без жёсткого списка факторов: все колонки
   сделки и форма кривой классифицируются автоматически (число, дата → годы до даты наблюдения,
   категория; константы, ключи, колонки с пропусками отбрасываются с причиной). Дальше —
   профилирование, линейная модель против градиентного бустинга на кросс-валидации по сделкам,
   permutation-важность, формы partial dependence (порог, насыщение, U-образность), H-статистика
   Фридмана для пар, условный эффект «A при низком/высоком B», локальные вклады Шепли для
   отдельных наблюдений, устойчивость рангов между фолдами, гиперпараметрами и половинами периода.
6. **Надёжность.** Мало данных, слабая модель или неустойчивое ранжирование дают вердикт
   `insufficient`/`unreliable`/`unstable`, который попадает в факты и в текст LLM.
7. **LLM.** Получает только факты с id, отвечает JSON по схеме, обязана цитировать `[F#]`.
   `verification.py` извлекает каждое число из текста и ищет его среди фактов; несовпадения
   показываются в интерфейсе.

## HTTP API

| Метод | Путь | Что делает |
| --- | --- | --- |
| GET | `/api/v1/health` | состояние БД, калькулятора, кривых, LLM |
| GET | `/api/v1/deals?dataset=` | портфель из источника или синтетический |
| POST | `/api/v1/datasets` | сгенерировать синтетический портфель `{name, params}` → 202 |
| GET | `/api/v1/datasets` | синтетические портфели; `/{id}`, `/{id}/download`, `DELETE /{id}` |
| GET | `/api/v1/generator/defaults` | параметры генератора по умолчанию |
| GET | `/api/v1/evolution/defaults` | параметры эволюции портфеля P1 → P2 по умолчанию |
| POST | `/api/v1/datasets/{id}/evolve` | сгенерировать состояние портфеля P2 на основе P1 (≤1% ротация, досрочка, смена ставок) → 202 |
| GET | `/api/v1/prepayment` | ставки CPR калькулятора |
| GET | `/api/v1/targets` | целевые метрики факторной модели (EBM) |
| POST | `/api/v1/runs` | запуск прогона: таймлайн `{start, end, ...}` или сравнение двух портфелей `{dataset, dataset_after}` / `{dataset, evolve_months, evolution_params, split_curve}` → 202 |
| GET | `/api/v1/runs` | история |
| GET | `/api/v1/runs/{id}` | статус, прогресс, результат, объяснения |
| GET | `/api/v1/runs/{id}/deal-diff` | прямое сравнение сделка-к-сделке (`deal_id`) между P1 и P2 |
| POST | `/api/v1/runs/{id}/explanations` | объяснение или ответ на вопрос `{question}` |
| GET | `/api/v1/runs/{id}/export.csv` | отчёт |

## Конфигурация

| Переменная | По умолчанию |
| --- | --- |
| `DATABASE_URL` | `postgresql://app:app@localhost:5433/factor_lab` |
| `CALCULATOR_URL` | `http://localhost:8002` |
| `CURVES_URL` | `http://localhost:8001` |
| `DEALS_SOURCE` | `data/deals.csv` (путь или `http(s)://…`) |
| `INDICATORS_CSV` | `data/indicators.csv` — история ключевой ставки для FLOAT-сделок |
| `LLM_PROVIDER` | `template` (`openai` — Qwen/DeepSeek/OpenAI API, `codex` — Codex SDK, `template` — без модели) |
| `LLM_BASE_URL` | базовый URL OpenAI-compatible API (например `https://api.deepseek.com/v1`) |
| `LLM_API_KEY` | API-ключ для `LLM_PROVIDER=openai` |
| `LLM_MODEL` | имя модели (`deepseek-chat`, `qwen-plus`, и т.д.) |
| `LLM_LANGUAGE` | язык объяснений (`en` или `ru`) |
| `LLM_EFFORT` | усилие рассуждений для `codex` |
| `CODEX_HOME` | каталог с `auth.json` для Codex SDK |
| `DATASETS_DIR` | `data/datasets` — где лежат CSV синтетических портфелей |

## Генератор синтетических сделок

`factor_lab/application/generator.py` строит портфель по распределениям: остаточные сроки
(интервалы с долями), типы погашения (`ANN`, `RGM`, `SIMPLE`), фиксированная или плавающая
ставка (CBKEY1M + спред), периодичность платежей, суммы (лог-равномерно), диапазоны ставок,
доля субсидируемых кредитов и спред субсидии, доли моделей досрочного погашения, валюта.
Доли нормируются, неизвестные значения и неверные интервалы отклоняются с пояснением. Сделки
проходят валидацию калькулятора; одинаковые параметры и seed дают тот же файл при любом числе
процессов. Портфель строится в фоне и выбирается в прогоне полем `dataset`.

## Запуск для команды (воспроизведение стенда Prism)

Весь стенд поднимается через Docker Compose поверх `ecocapi/common`. Секреты в репозиторий не коммитятся — ключ LLM каждый участник вставляет в свой локальный `.env`.

```bash
# 1. Склонировать общий стенд и сервисы
git clone git@github.com:ecocapi/common.git prism && cd prism
git clone -b feat/integration git@github.com:ecocapi/cashflow-rs.git
git clone -b feat/integration git@github.com:ecocapi/curve-parser.git
git clone -b feat/integration git@github.com:larkovandrey2-dev/emae-npv.git
git clone git@github.com:ecocapi/prism-frontend.git ec-frontend

# 2. Создать .env (вставьте свой API-ключ для LLM; для офлайн-режима поставьте LLM_PROVIDER=template)
cat <<'EOF' > .env
LLM_PROVIDER=openai
LLM_BASE_URL=https://api-ai.mai.ru/v1
LLM_API_KEY=<ВСТАВЬТЕ_ВАШ_КЛЮЧ>
LLM_MODEL=deepseek-v4.1-flash
LLM_LANGUAGE=en
EOF

# 3. Создать docker-compose.override.yml (проброс LLM-переменных + сертификат Минцифры для MOEX + миграция без ghcr.io)
cat <<'EOF' > docker-compose.override.yml
services:
  curve-migrate:
    image: postgres:16-alpine
    entrypoint: ["/bin/sh", "-ec"]
    command:
      - |
        psql "$$DATABASE_URL" -v ON_ERROR_STOP=1 -c "create table if not exists schema_migrations (version varchar(128) primary key);"
        for f in /db/migrations/postgres/*.sql; do
          v=$$(basename "$$f" | cut -d_ -f1)
          exists=$$(psql "$$DATABASE_URL" -tAc "select 1 from schema_migrations where version='$$v'")
          if [ "$$exists" != "1" ]; then
            sed '/^-- migrate:down/q' "$$f" | grep -v '^-- migrate:' | psql "$$DATABASE_URL" -v ON_ERROR_STOP=1
            psql "$$DATABASE_URL" -v ON_ERROR_STOP=1 -c "insert into schema_migrations(version) values ('$$v');"
          fi
        done
  curve-parser:
    environment:
      SSL_CERT_FILE: /etc/ssl/russian_trusted_root_ca.pem
    volumes:
      - ./emae-npv/backend/src/factor_lab/adapters/llm/russian_trusted_root_ca.pem:/etc/ssl/russian_trusted_root_ca.pem:ro
  analytics:
    environment:
      LLM_PROVIDER: ${LLM_PROVIDER:-openai}
      LLM_BASE_URL: ${LLM_BASE_URL:-https://api-ai.mai.ru/v1}
      LLM_API_KEY: ${LLM_API_KEY:-}
      LLM_MODEL: ${LLM_MODEL:-deepseek-v4.1-flash}
      LLM_LANGUAGE: ${LLM_LANGUAGE:-en}
EOF

# 4. Собрать и запустить стенд
docker compose up -d --build
```

Интерфейс откроется на `http://localhost:8080`, Swagger аналитики — на `http://localhost:8000/docs`.

## Локальный запуск и тесты (без Docker)

```bash
cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
PYTHONPATH=src .venv/bin/uvicorn factor_lab.api.app:app --port 8000
```

Тесты проверяют:
- эволюцию портфеля `P1 → P2` (ротация ≤ 1%, плановая амортизация, досрочное погашение, смена ставок, реструктуризация сроков);
- точное 8-факторное разложение Шепли с нулевым остатком и сравнение сделка-к-сделке (`deal_diff`);
- модель **EBM (`ExplainableBoostingRegressor`)**: обнаружение порогов, насыщения, U-образных форм, взаимодействий (FAST), отбрасывание коллинеарных дубликатов и детекцию нехватки данных;
- калиброванную уверенность (`decomposition` vs `factor_model`) и факт-чекер чисел LLM (`verification.py`).

## Ограничения

- Портфель двигается без новых выдач; досрочные погашения — постоянный CPR по модели сделки,
  одинаковый во всех сценариях.
- Глобальная важность и формы — оценки суррогатной модели, а не калькулятора.
- `data/indicators.csv` дополняет историю ключевой ставки решениями Банка России до 27.10.2025;
  для более поздних дат используется последнее известное значение.
