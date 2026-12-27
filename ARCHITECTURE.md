# Архитектура прототипа

## Контекст и границы

Самостоятельный локальный прототип: FastAPI отдаёт одностраничный дашборд (без вкладок) и JSON API, SQLite хранит операции, интерфейс формирует управленческий срез. На десктопе все KPI, аналитика, остатки и таблицы операций помещаются в один экран (`100vh`) без прокрутки всей страницы; длинные таблицы и списки прокручиваются внутри панелей. Расчётные деньги сохраняются в целых копейках, себестоимость строится детерминированным FIFO по хронологии.

## Поток данных

```mermaid
flowchart LR
    O[Ozon API] --> A[Адаптер маркетплейса]
    W[Wildberries API] --> A
    A --> I[Входящие события / идемпотентный импорт]
    I --> P[(Закупки и продажи)]
    P --> F[Пересчёт FIFO]
    F --> L[(Распределения по партиям)]
    P --> R[Агрегированный отчёт]
    L --> R
    E[(Расходы и возвраты)] --> R
    R --> U[FastAPI + экран аналитики]
    U --> M[Будущие модули: финансы, склад, автоматизация, AI]
```

В прототипе реализованы локальные операции и симулированные SKU площадок; реальные вызовы API, журнал импорта и возвраты оставлены следующему этапу. Для новых данных пересчёт проходит в одной SQLite-транзакции: если хронологическая продажа создаёт отрицательный остаток, изменение целиком откатывается. При появлении позднего события пересчитываются все затронутые распределения FIFO.

## Основные сущности и связи

```mermaid
erDiagram
    PRODUCTS ||--o{ MARKETPLACE_SKUS : maps
    PRODUCTS ||--o{ PURCHASES : receives
    PRODUCTS ||--o{ SALES : sells
    SALES ||--o{ SALE_FIFO_ALLOCATIONS : costs
    PURCHASES ||--o{ SALE_FIFO_ALLOCATIONS : supplies
    SALES ||--o{ RETURNS : reverses
    SALES ||--o{ EXPENSES : incurs
    IMPORT_BATCHES ||--o{ EXTERNAL_EVENTS : contains

    PRODUCTS {
        int id PK
        string name
    }
    MARKETPLACE_SKUS {
        int id PK
        int product_id FK
        string marketplace
        string external_sku
    }
    PURCHASES {
        int id PK
        date purchase_date
        int product_id FK
        int qty
        int unit_cost_cents
    }
    SALES {
        int id PK
        date sale_date
        int product_id FK
        string marketplace
        int qty
        int unit_price_cents
    }
    SALE_FIFO_ALLOCATIONS {
        int sale_id FK
        int purchase_id FK
        int qty
        int unit_cost_cents
    }
    EXPENSES {
        int id PK
        int sale_id FK
        string kind
        int amount_cents
    }
    RETURNS {
        int id PK
        int sale_id FK
        date return_date
        int qty
        int refund_cents
    }
    IMPORT_BATCHES {
        int id PK
        string marketplace
        string period
        string status
    }
    EXTERNAL_EVENTS {
        int id PK
        int batch_id FK
        string external_id
        string payload_hash
    }
```

В текущей БД `commission_cents`, `logistics_cents` и `ads_cents` лежат в строке продажи, поскольку расходы тестового задания напрямую относятся к конкретной продаже. При расширении их следует вынести в `expenses`, а возвраты хранить отдельными компенсирующими событиями. `marketplace_skus` уже отделяет внутренний товар от идентификаторов площадок.

## Интеграции и развитие

- Для каждой площадки нужен отдельный адаптер, который переводит внешние статусы и денежные поля в канонический формат системы.
- Внешняя операция идентифицируется уникальной парой `(marketplace, external_id)`; импорт идемпотентен и хранит cursor/период, hash исходной записи и статус обработки.
- Изменения задним числом вносятся как новая версия/корректировка исходной операции; пересчитываются партии FIFO и затронутые отчёты, предыдущие значения остаются доступны в аудите.
- Новые модули используют общий каталог товаров, операции и API-контракт; доменные правила не должны зависеть от UI или конкретного коннектора маркетплейса.
- При росте нагрузки сначала измерить запросы и профилирование; затем добавить агрегаты по дню/товару/площадке и фоновые перерасчёты. При переходе на PostgreSQL сохранить каноническую модель, ключи идемпотентности и миграционный путь.

## Ограничения демонстрации

Возвраты, налоги, скидки, выплаты площадок, аудит, полноценная аутентификация, миграции схемы и live API Ozon/Wildberries здесь не реализованы. При запуске сервер привязан к `127.0.0.1`; прототип не предназначен для публичной сети и не является бухгалтерской системой.
