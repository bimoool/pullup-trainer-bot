import re
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bot_token: str
    database_url: str
    redis_url: str = "redis://redis:6379/0"

    log_level: str = "INFO"
    admin_ids: str = ""
    paid_course_enabled: bool = False
    course_sales_paused: bool = False
    course_pilot_ids: str = ""
    course_seller: str = ""
    course_offer_url: str = ""
    course_privacy_url: str = ""
    course_shop_origin: str = ""  # Separate HTTPS shop, disabled unless explicitly configured.
    bot_username: str = ""
    admin_sheet_url: str = ""
    robokassa_merchant_login: str = ""
    robokassa_password_1: str = ""
    # Пароль №2 — отдельный от №1, нужен именно для OpStateExt (проверка
    # статуса платежа), см. app/services/robokassa.py. Без него ссылка на
    # оплату всё ещё создастся, но воркер никогда не подтвердит платёж
    # (неверная подпись у каждого запроса статуса).
    robokassa_password_2: str = ""

    # Выгрузка событий/пользователей в Google Sheets (ROADMAP Часть 6,
    # app/workers/sheets_sync.py) — оба поля пустые -> воркер тихо
    # ничего не делает (см. sync_sheets), фича опциональна. В релизе выгрузка
    # отключена в коде (app/services/sheets_export.py::SHEETS_EXPORT_ENABLED) —
    # заполненные поля её не включают.
    google_sheets_spreadsheet_id: str = ""
    google_sheets_credentials_path: str = ""

    # Автосбор для еженедельного дайджеста (app/workers/weekly_digest.py,
    # app/services/github.py) — "что раскатили"/"что в работе" читаются
    # живыми HTTP-запросами к api.github.com. Fine-grained PAT, Contents:
    # read + Issues:read на репозиторий bimoool/pullup-trainer-bot. Не
    # личный gh-доступ разработчика — процесс бота на сервере не имеет ни
    # .git, ни gh CLI (см. CLAUDE.md), только этот токен из .env. Пусто ->
    # обе секции дайджеста показывают "недоступно", остальной воркер
    # (напоминание, приём ответа, рассылка) работает как обычно.
    github_token: str = ""

    # Mini App (app/web/, Этап 0, issue #15) — HTTPS-адрес, на котором
    # отдаётся React-фронтенд (см. app/web/main.py, webapp-frontend/).
    # Telegram открывает WebAppInfo только по https:// — пусто -> menu
    # button остаётся дефолтной, не подменяется на WebApp (issue #30,
    # app/main.py::configure_menu_button), тот же принцип, что
    # ADMIN_SHEET_URL/ROBOKASSA_* выше: сервис можно выкатить в проде до
    # того, как для него готов реальный домен.
    mini_app_url: str = ""

    @property
    def robokassa_polling_configured(self) -> bool:
        # Existing orders still need OpStateExt when new invoice creation is disabled.
        return bool(self.robokassa_merchant_login.strip() and self.robokassa_password_2.strip())

    @property
    def robokassa_available(self) -> bool:
        return self.robokassa_polling_configured and bool(self.robokassa_password_1.strip())

    @property
    def shop_origin(self) -> str | None:
        origin = self.course_shop_origin.lower()
        if not re.fullmatch(r"https://[a-z0-9-]+(?:[.][a-z0-9-]+)*", origin):
            return None
        return origin

    @property
    def course_documents_ready(self) -> bool:
        # Approved public PDFs only. The store itself must never be a payment
        # destination reachable from a Telegram terms link.
        if not self.course_seller.strip() or len(self.course_seller) > 250:
            return False
        if self.course_shop_origin and not self.shop_origin:
            return False
        store = urlsplit(self.shop_origin or "").hostname
        documents = set()
        for link in (self.course_offer_url, self.course_privacy_url):
            if not re.fullmatch(r"https://[a-zA-Z0-9.-]+/[a-zA-Z0-9_./-]+[.]pdf", link):
                return False
            parsed = urlsplit(link)
            host = parsed.hostname
            if not host or host == store or not all(host.split(".")):
                return False
            if any(part in {"", ".", ".."} for part in parsed.path[1:].split("/")):
                return False
            documents.add((host, parsed.path))
        return len(documents) == 2

    @property
    def course_audience_configured(self) -> bool:
        return self.course_pilot_ids == "all" or all(
            re.fullmatch(r"[1-9][0-9]{0,18}", item) and int(item) < 2**63
            for item in self.course_pilot_ids.split(",")
        )

    def course_registration_enabled(self, telegram_id: int) -> bool:
        # Registration is durable. A pause in checkout must not turn a new
        # member of the paid cohort into a legacy free account.
        return self.paid_course_enabled and self.course_audience_configured and (
            self.course_pilot_ids == "all" or str(telegram_id) in self.course_pilot_ids.split(",")
        )

    def course_sales_allowed(self, telegram_id: int) -> bool:
        return (
            not self.course_sales_paused
            and self.course_registration_enabled(telegram_id)
            and self.course_documents_ready
        )

    @property
    def admin_id_list(self) -> list[int]:
        return [int(x) for x in self.admin_ids.split(",") if x.strip()]

    # OD-2 (issue #304, PROGRAM_PLAN_V2 §4): минимум календарных дней между ЛОКАЛЬНЫМИ датами стартов MAIN
    # — «два полных дня отдыха» (Пн → Чт = 3). Фолбэк, когда у программы нет programs.constraints.
    main_min_days_between_starts: int = 3

    def is_admin(self, telegram_id: int) -> bool:
        return telegram_id in self.admin_id_list


settings = Settings()
