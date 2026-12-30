# Контекст проекта: Telegram Channel Guides & Shop Bot

## 1. Общее описание и статус
Публичный Telegram-бот и магазин ИИ-подписок/цифровых товаров: каталог по категориям ИИ-сервисов с кастомными иконками, баннерами и поиском, бесплатные гайды за подписку, реферальная и бонусная система, оплата (Telegram Stars, CryptoBot, Binance/USDT, баланс, СБП/карта по чеку) и 4 типа платных товаров (`keys`, `accounts`, `links`, `digital`). При нулевом складе покупатель оформляет заказ как обычно и видит нейтральный статус «в обработке», а админ получает уведомление на пополнение с автовыдачей.

* **Бот в Telegram:** `@neuro_admin_store_bot`
* **Локальная папка проекта:** `C:\Users\User\.gemini\antigravity\scratch\tg_channel_bot`
* **Локальное окружение Python:** `.venv` (`Python 3.12`, `Aiogram 3.31+`, `asyncpg`)
* **Локальные секреты:** `C:\Users\User\.gemini\antigravity\scratch\tg_channel_bot\.env` (в `.gitignore`)
* **GitHub репозиторий (приватный):** `https://github.com/forskybel-max/tg-channel-bot` (ветка `main`, включен `autoDeploy` на Render)
* **База данных (Supabase PostgreSQL):**
  * Project Name: `tg-channel-bot`
  * Project Ref / ID: `lbbaaazvopewqxkmwapf` (`us-west-1`)
  * Подключение через IPv4 Supavisor Pooler (`aws-0-us-west-1.pooler.supabase.com:6543`, роль `bot_backend`, `statement_cache_size=0`, включен RLS на всех таблицах).
* **Хостинг (Render Free Tier, Docker, Frankfurt):**
  * Dashboard: `https://dashboard.render.com/web/srv-dcidetrncjis73aroisg`
  * Service ID: `srv-dcidetrncjis73aroisg`
  * Public Healthcheck URL: `https://tg-channel-bot-eu-u5rh.onrender.com/health`
  * Platega Webhook URL: `https://tg-channel-bot-eu-u5rh.onrender.com/webhook/platega`

---

## 2. Структура проекта
* `main.py` — точка входа: подключение пула PostgreSQL, автопроверка таблиц, настройка команд `/start` и `/admin`, запуск HTTP `/health` и self-ping `RENDER_EXTERNAL_URL`.
* `app/config.py` — чтение `.env` (`BOT_TOKEN`, `ADMIN_IDS`, `DATABASE_URL`, `CHANNEL_ID`, `CHANNEL_URL`).
* `app/product_types.py` — единый реестр типов товаров (`keys`, `accounts`, `links`, `digital`, `unlimited`), хелперы склонений, демо-выдачи и разбора склада (по строкам или разделителю `---`).
* `app/database.py` — слой PostgreSQL (`asyncpg`) для настроек, юзеров, категорий (с иконками, сортировкой, видимостью, шаблоном ИИ-категорий и авторазбором), материалов (с `activation_url`/`guide_url`, дублированием, поиском и пагинацией), склада, доступов и заказов.
* `app/keyboards.py` — инлайн-клавиатуры с `ButtonStyle` (`primary`, `success`, `danger`), `CopyTextButton` и `DisabledButton`.
* `app/services/subscription.py` — проверка подписки на канал (`get_chat_member`).
* `app/services/delivery.py` — универсальная выдача заказов (коды, аккаунты, уникальные ссылки, цифровые файлы/тексты, нейтральный статус «в обработке» при пустом складе, персональные ссылки активации/инструкции).
* `app/handlers/user.py` — пользовательская витрина, каталог с баннерами и пагинацией, поиск по каталогу, deep-links вида `?start=item_X`, раздел «Мои покупки и материалы» и тикеты поддержки.
* `app/handlers/payments.py` — автооплата `Telegram Stars (XTR)`, CryptoBot, Binance/USDT, баланс, бонусы и полуавтомат по реквизитам со сбором чеков.
* `app/handlers/admin.py` — полная админ-панель `/admin`: пошаговый мастер выкладки с категорией, обложкой и предпросмотром, управление категориями (шаблон ИИ, авторазбор, иконки, порядок, видимость), поиск/пагинация/дублирование товаров, склад, чеки, настройки, баннеры и рассылка.
* `supabase_schema.sql` — SQL-схема всех таблиц, индексов и политик безопасности.

---

## 3. Важные нюансы
1. **Не запускать локально одновременно с Render:** пока сервис работает на Render, локальный запуск `start.bat` вызовет `TelegramConflictError` (два процесса читают один `BOT_TOKEN`).
2. **Деплой обновлений:** достаточно закоммитить изменения и сделать `git push origin main` — Render автоматически пересоберет контейнер.
