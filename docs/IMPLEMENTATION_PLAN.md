# IMPLEMENTATION_PLAN — статус и порядок работ

## Покупка курса и уведомления · 26 декабря 2026

[Новая серия](paid-course.md) показывает пользу программы, срок старта и часовой пояс.
Проверить отправку гранта после предложения, сохранение паузы Telegram, отказ от
повторной продажи при неизвестном результате и [возврат с кассы](course-shop.md).
Для [пилота](course-launch.md) отдельно нужны подтверждения продавца, инфраструктуры
и реального расчёта. Изменения исходников не включают продажи.

## Диагностика потребления памяти · 26 декабря 2026

В [отчёт контроллера](CLOUD_SERVER_CONTROL.md#reading-the-memory-snapshot)
добавлены группы процессов по сервисам production и staging, память в начале
и конце интервала и задержки из-за нехватки памяти при поддержке ядром.
Для показаний с сервера нужна отдельная активация проверенной версии.
Порог восстановления и правила очистки сохранены.

## Ресурсы перед проверкой восстановления · 22 декабря 2026

В [отчёт контроллера](CLOUD_SERVER_CONTROL.md#reading-the-memory-snapshot)
добавлена разбивка памяти по сервисам production и staging. Обновление клиентского
кода совместимо с прежними отчётами. Для показаний с сервера нужны проверка
коммита, активация комплекта и новый замер. Порог восстановления сохранён.

## Аудит готовности к продажам · PR #515

Кандидат включает [рублёвую кассу](course-shop.md) в отдельном профиле Compose,
ограничение аудитории, паузу продаж, сверку сумм и защиту от повторного заказа.
После замера можно подключить один план с двух устройств и продолжить из бота.
Сценарии обновления проверяют обе новые ревизии без повторения старого переноса.
Для восстановления проверяются остановка магазина и сохранность платных данных.
[Порядок допуска к продажам](course-launch.md) разделяет проверку кода, интеграцию
с провайдером и готовность сервера. Выпуск и перевод аккаунтов не выполнялись.

### Проверки перед пилотом · 22 декабря 2026

В веб-процессе загрузка Telegram SDK отложена до запроса счёта Stars.
В боте Excel загружается при разрешённом экспорте. После первого использования
модули остаются в памяти. Снижение потребления при старте нельзя учитывать
как постоянный запас для восстановления. Добавлена проверка совпадения настроек
трёх сервисов перед открытием магазина. Условия отдельного запуска сохраняются.

## Платный старт · 14 декабря 2026

Ветка разработки объединяет исправления выдачи доступа, факультативов и новый сценарий
[покупки до замера](paid-course.md). Миграция `c9d4e5f6a712` расширяет `b5d8e1f3a6c9`.
Следующая аддитивная ревизия `df7a9c5b3201` хранит решение о доступе прежних аккаунтов.
Обе миграции сами не присваивают группы. [Разовый переход](course-return.md) требует отдельного допуска.
Флаг по умолчанию выключен. Для включения потребуются совместимые версии бота, API
и Mini App, одинаковые настройки флага, публичное имя бота для ссылок и администратор
для рассмотрения заявок. Сохранять возможность принять уже оплаченные счета при остановке продаж.

Перед выпуском проверить в изоляции миграцию и восстановление, совместимость проверок
версии схемы, условия продажи в Stars и подтверждение сумм старого карточного потока
в песочнице провайдера. Деплой и изменение рабочей БД требуют отдельного допуска.
Откат миграции удаляет сведения о новых доступах и заявках. После начала продаж
не применять его для выключения предложений.

## Проверенная навигация по интеграциям — 2026-11-17

Сводка сверена с `main` `fbce51b6d89a0ea36ab492852b251bc74f1248ba`
и состояниями соответствующих PR/issues. Перед продолжением проверить свежие
heads, checks/review и [безопасный checkpoint #377](https://github.com/bimoool/pullup-trainer-bot/issues/377#issuecomment-6897382093).
Эта сводка описывает интеграцию исходников, а не текущие bytes или health сервера.

| Работа | Проверенное состояние исходников | Что остаётся отдельно |
|---|---|---|
| #360, staging runner attestation | [PR424](https://github.com/bimoool/pullup-trainer-bot/pull/424) merged; итоговое дерево `d41e0af25d80388d20484ec366c9049f16b81176` совпало с проверенным кандидатом | Установка helper и фактическая installed staging-runner аттестация; #360 открыта |
| #359, узкая 1RM-вёрстка | [PR419](https://github.com/bimoool/pullup-trainer-bot/pull/419) merged | Остальной feedback #359 и native Telegram/device acceptance не закрыты |
| #353/#298, частичные ошибки Home | [PR419](https://github.com/bimoool/pullup-trainer-bot/pull/419) merged; обе issues закрыты | Не повторять source fix или его завершённые проверки |
| #367, frontend toolchain | [PR390](https://github.com/bimoool/pullup-trainer-bot/pull/390) и [PR418](https://github.com/bimoool/pullup-trainer-bot/pull/418) merged; #367 закрыта | Не считать обновление dev-toolchain отдельным production deploy |
| #313, docstring | [PR420](https://github.com/bimoool/pullup-trainer-bot/pull/420) merged | Вопрос политики past manual-history остаётся в #313; never-materialised weeks сохраняют документированный контракт |
| #421, двойной тап «Готово» | [PR422](https://github.com/bimoool/pullup-trainer-bot/pull/422) merged; #421 закрыта | Source integration не означает выкладку этого исправления |
| #405/#406, backup/controller | [PR408](https://github.com/bimoool/pullup-trainer-bot/pull/408) merged | Административный bootstrap, provisioning и runtime acceptance не выполнены; source не заменяет эти доказательства |
| #295, Functional Audit Wave 1 | Документы присутствуют в main; выделенные #296–#300 и сама audit-задача закрыты | Исторические ограничения аудита сохраняются; полная текущая приёмка #309/#358 и оставшиеся предложения этим не закрыты |

### Кандидат машинной проверки области редактирования #354

Новый API-сценарий `test_v2_builder_edit_scope.py` проверяет уже принятый контракт:
правка Builder через публичные endpoints во время активной сессии engine v2
сохраняет её выданные snapshots/engine plan, а следующий старт получает новое
название, упражнение, число подходов/повторений и отдых. Это закрывает пробел между
существующими отдельными проверками версий шаблона и замороженной истории.
Продуктовый код не меняется; новый дефект или исправление не заявлены. До интеграции
нужны собственные текущие CI и ревью. Общая UX-задача #354 и согласование путей #347
остаются открытыми; сценарий не задаёт новой семантики правки прошлого или курса.

Наличие разрешённой независимой задачи проверять по свежему backlog и решениям,
а не выводить отсутствие работы из завершённого release. Блокер административной
установки или native UI не запрещает независимую облачную разработку. Новое
изменение продукта, install/deploy/rollback и операции с данными допускаются только
в их действующем scope; эта сверка не выдаёт новых разрешений.

## Исторические checkpoints разработки

### Кандидат сохранённой громкости живого таймера #429 — 2026-11-18

Реальный Chromium со сборкой React/API/PostgreSQL воспроизводит: после сохранения 0%
и reload live v2 всё равно планирует Web Audio gain 0,3. Обе live-версии теперь читают
свою настройку перед звуком; 0% молчит, 50% даёт прежний сигнал с gain 0,15.
Чтение не блокирует часы/вибрацию, поздний ответ после ухода игнорируется.
Пять browser-регрессий включают Save/Cancel, reload, отложенное чтение и его завершение
в фоне; фон остаётся без сигнала, возвращение использует текущий дедлайн.
Это узкое исправление принятого контракта настроек, без новых сигналов/UX и без
доказательства физической слышимости на iPhone. Полные CI и независимое ревью обязательны;
общая #359 и native Telegram/device acceptance остаются открытыми.

### Кандидат сохранения существующего итога 1RM #352 — 2026-11-18

Реальные собранный React, API, PostgreSQL и Chromium воспроизводят исчезновение
существующего текста после успешного сохранения 1RM и обновления готовности.
Пред-экран удерживает прежнюю строку форматтера только для своего контекста и инклюзии;
навигация и правила подтверждения/нагрузки прежние. Четыре E2E проверяют подтверждённый,
остановленный и неподтверждённый результат, отказ записи, ошибку readiness/повтор и уход.
Общий UX #351/#352 и draft #426 не реализованы и не приняты. Полные текущие CI,
независимое ревью и native Telegram acceptance остаются отдельными требованиями.

Ниже сохранены датированные снимки кандидатов. Слова «pending», «candidate»,
старые baseline SHA и описанные тогда следующие шаги отражают момент записи,
а не текущую очередь. Сначала использовать сводку выше и свежие первичные факты;
не повторять merge, prepare, adoption, deploy или тесты по старому checkpoint.

## Candidate staging runner attestation #360 — 2026-11-17

Readiness adds a separate fixed-path staging installed/candidate hash fact because
its existing three root `runner_hashes` cannot attest the staging dispatcher’s
deploy-owned executable. Synthetic real Git/filesystem regressions reproduce the
missing fact before the change and cover byte differences, absent/untrusted files,
bounded reads, concurrent drift and strict anonymous receipt validation. Contract
and limits: [CLOUD_SERVER_CONTROL.md](CLOUD_SERVER_CONTROL.md#separate-staging-runner-evidence-360).
The existing startup health waits, runner bytes, admission, claims, locks and
deployment behavior are unchanged. Full current CI and independent review remain
integration gates. Source integration is not controller activation, an installed
staging hash, runtime acceptance or completion of #360; no server action ran.

## Candidate narrow 1RM speed layout #359 — 2026-11-17

Real built React/API/PostgreSQL reproduction confirms overlapping speed labels at
320/390 px in light/dark themes. A selector-specific responsive grid keeps the
three complete labels inside separate targets. Four fresh-onboarding regressions
fail on the original layout, pass with the fix, and fail again on exact source
rollback; all three speed payloads retain the expected API ladder responses.
Evidence and scope: [ONE_RM_LAYOUT_QA.md](ONE_RM_LAYOUT_QA.md). Combine with the
reviewed Home #353/#298 checkpoint after PR #389 integration; final-head full CI
and independent review remain pending. Other #359 feedback remains open.

## Candidate Home partial failures #353/#298 — 2026-11-17

Continue from `main` f92654b with the reviewed PR #389 prerequisite 6915e3e.
Home now keeps successfully loaded courses browsable while plan membership is
loading/unavailable, blocks plan-dependent actions until a valid response, and
offers a plan retry. A known empty plan retains its direct create fallback when
the catalog fails. Real built React/API/PostgreSQL regressions reproduced three
failures before the fix; the explicit empty-Plans catalog-error CTA already passed.
Focused recovery/loading/stale-response/401 coverage is added with independent
synthetic fixtures. Full CI, independent review and trusted-main integration remain
pending; publish the final PR after the frozen PR #389 integration. No release,
schema, progression or server operation belongs to this change.

## Кандидат frontend toolchain #367 — 2026-11-17

От актуального `main` `869cd0d`: Vite 6.4.6, Vitest 4.1.12 и адресное обновление
`source-map-js` 1.2.2. Полный npm audit: 9 → 0; production-only: 0 → 0.
Чистая установка, production build, 56 unit-файлов, 34 общих вектора,
functional/staging typecheck и коллекция Playwright, staging 14 platform
contracts проходят. Продукт, схема и production-зависимости не меняются.
Подробности совместимости и первичные advisory —
[ENGINEERING_NOTES.md](ENGINEERING_NOTES.md#frontend-toolchain-audit-367-2026-11-17-candidate).
Docker web собирается с Node 20 и проверкой TLS. Ветка обычным merge включает
prerequisite PR #390 (семь прежних ошибок functional E2E typecheck).
До приёмки нужны merge #390, полный CI с реальным API/PostgreSQL
на итоговом SHA и независимое ревью.
Релиз и серверные операции в эту задачу не входят.

## Draft server-side Drive backup #405 — 2026-11-15

Изолированный кандидат от `main` `226c505`: root-only утилита `deploy/drive-backup.py`,
systemd service/timer и [план установки/приёмки](SERVER_DRIVE_BACKUP.md). Согласованный
dump шифруется до записи на диск; загрузка проверяется фактическим скачиванием
шифротекста и SHA-256/размером. Общие deployment locks, приватные fsync-квитанции,
неповторяемые UNKNOWN/FAILED, отсутствие remote deletion. Offline-тесты только на
синтетических байтах/credentials; код не меняет приложения, схему или release gates.
Остаются owner OAuth/public recipient provisioning, серверная установка,
живой upload/readback и независимое восстановление. Не merge/release до завершения
текущего production recovery; наличие кода/таймера не означает runtime acceptance.

PR408 now combines reviewed PR407 `bf68d0e`, PR410 `6f95f236`, PR413 `2d961a8`
and PR412 `63a0262` by normal branch merges, without advancing main or changing
the critical-release branches. The fixed optional
backup code belongs to the atomic controller bundle; a stable local-root-only
launcher resolves one complete bundle. Bootstrap installs exact units disabled
only and refuses active/enabled/unknown units. Routine reviewed backup code updates
use cloud adoption. OAuth/configuration, timer activation and actual recovery proof
remain separate unperformed acceptance steps. The initial active bundle includes
the reviewed atomic rollback source; installed rollback `6286544a…` remains only
the preserved bootstrap baseline, never the selected patched bundle artifact.

The combined candidate also carries reviewed PR414 `1dc9f00`, PR416
`a78cf3a` and PR417 `5014be8` by normal merge. Its primary app/scripts/SQL,
calendar fixtures, workflows, production guard and rehearsal pin retain exact
PR417 bytes. Feature controls remain unchanged except the installer's expected
post-NEWLIVE production guard hash `e0773bd7…`; currently installed `986…`,
earlier `785…` and old `c97…` are not bootstrap baselines. Source integration
is not installation or runtime proof. Primary NEWLIVE, fresh combined gates and both provenance
reviews remain prerequisites; the prepared #406 job stays NOT STARTED/window CLOSED.

## Candidate R3 rename transaction #411 — 2026-11-15

Explicit `BEGIN`/`COMMIT` fixes the two database renames in the repository rollback
script. Synthetic PostgreSQL 16 regressions first reproduced the absent live name
on second-rename failure and backend interruption; the fix passes those cases,
first-rename failure and successful retention of failed history. Existing shell
guard regressions remain. Draft review and full required CI precede integration.
The installed runner remains unchanged. The reviewed component is included in
PR408's initial bundle; its combined CI/review and exact-SHA bootstrap remain
required before runtime acceptance. No server or R3 action ran.

## Кандидат совместимости истории без плана — 2026-11-15

Обычные записи Журнала/активности и холодные архивы могут существовать без `TrainingPlan`.
Синтетические реальные PostgreSQL/API journeys доказывают сохранение истории, архивов,
подписки, владения и всех хэшей при чтении; правка меняет только выбранный факт.
Кандидат сужает отказ проверки до текущей/активной/недоказанной истории, сохраняет все
общие ownership/copy/history/RO проверки и не запускает repair/backfill/migration.
Фиксированный preflight показывает только анонимные пересекающиеся source-count агрегаты
текущих planless-аккаунтов; это диагностика, не допуск к релизу. Историческая диагностика
не меняется. Production-подтип ещё неизвестен, новая версия приложения не выкачена.
Следом: полный CI и независимое ревью, защищённый merge владельцем, staging и оба QA
точного финального SHA, принятие нового guard с receipt, свежие readiness и единственный
после-QA production-preflight; только затем отдельное решение о guarded apply.

## Кандидат isolated browser smoke #383 — 2026-11-10

Отдельный aggregate QA-кандидат включает reviewed #384 (явный launch platform) и
#386 (account-invariance регрессии), плюс изолированный browser smoke. Workflow
предлагает cron `*/15` на trusted default `main`, ручной запуск только с `main` и
PR-валидацию без внешних secrets. До merge расписание не активно; это не release QA.
Контракт, ограничения и точные локальные результаты —
[ISOLATED_BROWSER_SMOKE.md](ISOLATED_BROWSER_SMOKE.md). Локальный реальный Chromium
дошёл до provider-check после успешных auth-границ API, но Telegram script заблокирован
cloud proxy (CONNECT 403). Нужны успешный GHA smoke и все прежние full CI gates;
production/staging не изменяются.

## Кандидат PR #372 — 2026-11-05

В отдельном worktree реализованы минимальная анкета, отключение нового сбора роста,
явный выбор timezone и ограничение диагностики bot/web/worker. Старые профили и дневник
сохранены. Контракт, примеры и оставшиеся решения: [PRIVACY_MINIMIZATION.md](PRIVACY_MINIMIZATION.md).
Вопрос о добровольном дневнике веса/WSF вне курса остаётся открытым. Production запрещён
до завершения пересмотра сбора данных и успешных release-проверок. Только после полных
Linux gates — проверка точного SHA на `@fittest111_bot`; production не обновлять.

## Перезапуск Codex — 2026-11-04

Текущий maintenance baseline — `origin/main` `e3dd6400`; проверяемые исправления —
[PR #365](https://github.com/bimoool/pullup-trainer-bot/pull/365). Новая точка входа — `AGENTS.md`.
Ниже сохранена история фаз; ссылки на `develop/current`, старые batch и числа тестов
не являются текущей очередью. Старую Claude-оркестрацию автоматически не возобновлять.
Актуальная проверка кандидата — его GitHub checks, а не исторические результаты таблиц.

В PR: запуск без optional localStorage, защита диагностики БД, ожидание startup health,
гонка сохранения редактора, date-boundary регрессии и ограниченный manual Codex workflow.
Миграций схемы, переноса infrastructure и production-релиза эта работа не выполняет.
Следующие независимые задачи после green baseline: воспроизводимые Python-зависимости,
совместимое обновление dev-toolchain, реальные Telegram WebView journeys и известный v2-долг.
Серверная синхронизация остаётся обязательной; изменения privacy/infrastructure согласуются
отдельно по безопасному плану, без production-данных в публичных задачах/артефактах.

Продуктовое поведение — `docs/PROJECT_SPEC.md` (приоритетнее этого файла). Здесь — что сделано,
что дальше и как работать. Репозиторий — источник истины; каждый принятый чекпойнт сразу
коммитится **и пушится** (push ≠ merge, push ≠ deploy).

## Сделанные фазы (Workout Builder, issue #188 и связанные)

| Фаза | Что |
|---|---|
| A1 | Workout Protocol v1: `reps_sets`/`time_sets`/`max_effort`/`interval`, снимок Workout (ADR `docs/adr/WORKOUT_PROTOCOL_V1.md`) |
| B1/B2 | Interval-исполнение: серверный таймер, lazy-финализация, Live/Summary/Journal для interval |
| C1–C3 | Владение Exercise/Workout (`source_type`/`owner_user_id`), Workout core API, CRUD пунктов |
| C4a/C4b | «Мои тренировки» UI, Builder-форма пункта (все протоколы, отдых у max) |
| C5a/C5b | «Добавить Workout в план», фикс `POST /plan-items` для `complex_id` |
| D1–D4 | Управление PlanItem: перенос, удаление, UI |
| — | База реконструкции: `830f205` (`origin/feature/multi-program`) |

## REBUILD-1 — реконструкция принятого post-Phase-D состояния

Локальная работа после D4 была потеряна до пуша; восстановлено **поведение**, а не идентичные
коммиты. Ветка `rebuild/post-phase-d` (от `830f205`), каждый чекпойнт запушен сразу.

| Чекпойнт | Коммит | Содержание |
|---|---|---|
| R1 | `d51c8ae` (+ `879d94c` — чистка артефактов) | Смешанное исполнение: цели из prescription, замороженный снимок, `SessionBlock.started_at`, блок за блоком, ручной «Начать», серверный interval по блокам, адресация подходов блоком, сброс локального состояния, Summary по блокам |
| R2 | `297d4e9` | Journal v2: карточки, детали, безопасное удаление (`can_delete`, 404/409), пагинация |
| R3 | `ccac3e7` | Analytics v2: отдельный конвейер, активность 30 дней/12 недель, метрики по протоколам, UI «Тренировки \| Программа» |
| R4 | `0eb1272` | G2: валидация видимости в `POST /plan-items`; «Мои тренировки» с items без N+1 |
| R5 | см. `git log` ветки | Каноническая документация (`CLAUDE.md`, `docs/PROJECT_SPEC.md`, этот файл, `docs/ENGINEERING_NOTES.md`) |

Проверка: см. раздел «Отчёт о проверке» ниже.

## После REBUILD-1 (сделано, канонические ветки → `develop/current`)

| Что | Коммит |
|---|---|
| PRE-G3 стабилизация: порядок альбома, современные E2E-сиды, идемпотентные seed-ы, карантин устаревших specs | `cde9a6f`, `791daff` |
| Гонка `sets:batch` (reconnect + Complete) исправлена, `complete` идемпотентен | `9ac0dc7` |
| Референс Crimpd 8.5.3 (`android-ref-lab`, санитизированный `CRIMPD_PRODUCT_REFERENCE.md`), аудит архитектуры/тестов (#217, #218) | — |
| DOCS-3: `AGENT_EXECUTION_MODEL.md`, конституция v1.1 (безопасное удаление Builder-сессии), `CLAUDE.md` — короткая точка входа | `cfa2d41` |

Каноническая линия разработки — **`develop/current`** (не `feature/multi-program`).

## Phase G (develop/current)

| Что | Коммит |
|---|---|
| G3 Главная / «Мои тренировки» | `91086c9` |
| G4 QA + P1 (Tabbar на 320px) | `3979dd0` |
| Golden Journey E2E + сиды CI (`scripts/e2e_seed_all.sh`) | `07beb74` |

Проверка: pytest 1420 passed; ruff чисто; `tsc -b` + vite build; E2E на чистой БД в режиме CI —
23 passed, 4 skipped (карантин), 0 failed.

## ORCH-1 — кросс-девайсная оркестрация (#229)

Состояние задач — GitHub Issues (`status:*`), вид — `docs/PROJECT_STATUS.md` + закреплённый #230;
planner → worker → planner в Actions (`orch-*.yml`, `scripts/orch.py`), лимит 5 задач на пакет,
первый живой пакет запускает только владелец. Правила — `docs/AGENT_EXECUTION_MODEL.md` § Orchestration.

## FIX-WAVE-1 / #296 — системный контент «из коробки» (сделано в ветке воркера A, интегрирует директор)

Data-миграция `a4c8e1f7b2d9` (программа «Подтягивания», публичная библиотека D1, готовые тренировки D2,
подборка), скрытие служебных упражнений (D3), `GET /api/v2/workouts/catalog` + секция «Готовые тренировки» на
Главной, фикс `scripts/seed_exercise_library.py`, e2e-сиды берут поставленную программу. Контракт —
`docs/SYSTEM_CONTENT_CONTRACT.md`; ловушки — `docs/ENGINEERING_NOTES.md` («Системный контент…»). Открыто: точная
«W-лесенка» (нужен протокол с повторениями по подходам — решение владельца).

## ACCESS-1 — бесплатная «Подтягивания» + 7-дневный триал (решение владельца 2026-10-07)

`programs.access_level` (`free`|`premium`, миграция `c3f7a9e2d5b1`, «Подтягивания» = free), единый путь
`ProgramAccessService` для всех гейтов курса (live-старт, `POST /api/v2/sessions`, legacy-каскад бота/веба),
`access_level` в ответах программ/инклюзий + предэкран Mini App; `TRIAL_DAYS = 7`, онбординг — гарантия минимума
(без понижения ACTIVE, без сокращения, без строки истории на no-op). Спека — `PROJECT_SPEC.md` «Подписка и доступ
к курсам» (там же «Открыто для владельца»: итоговая матрица Free/Premium не решена). Следом — Phase C (аудит на
локальном Mac), не начата.

## ACCESS-2 — матрица Free/Premium (решение владельца 2026-10-17)

Бесплатна только «Подтягивания»; факультатив, доп./свои тренировки, другие программы, свой контент и добавление в
план — по подписке, на сервере (402) и в UI (лист «Нужна подписка» поверх экрана, без потери введённого), бот — вход
в факультатив/свободные подтягивания. Тот же `ProgramAccessService` (доп. часть = `EXTRA_TRAINING_ACCESS_LEVEL`),
без миграций. Спека — `PROJECT_SPEC.md` «Подписка и доступ к курсам»; решения — `ENGINEERING_NOTES.md`
(«Матрица Free/Premium…»). Ветка `claude/sub-gating-1c9df9`; интеграция с V5.6-отдыхом и staging — координирующая
сессия.
Уточнение того же дня: факультативы программы «Подтягивания» — бесплатно; экспорт истории (CSV, бот .xlsx) — по
подписке, просмотр истории — нет. **Бэклог:** разделение аналитики по уровням Free/Premium (сейчас аналитика
целиком бесплатна, не менялась).

## DOMAIN-V2 Wave 0 — доменный контракт (2026-10-08, только документация)

Ветка `architecture/wave0-domain-contract` (от `4298f8b`). Phase D-находки сведены в один контракт
`docs/domain/` (Workout/Live/Program+Plan/TrainingSession/Migration/Acceptance J1–J12) вместо точечных
фиксов. Принятые решения владельца сохранены (триал 7 дней, «Подтягивания» бесплатно навсегда, ACTIVE не
понижается, `access_level` ≠ статус подписки, 2 дня отдыха между основными тренировками). Открыто: OD-1
(стартовая прескрипция из теста на максимум: сейчас max=8 → 10×3 на собственном весе, базовая линия не
читается), OD-2 (арифметика «2 дня отдыха»), OD-3 (подход на максимум в блоках курса), OD-4 (матрица
Free/Premium). Порядок реализации: Wave 1 (Program+Plan foundation) → Wave 2 (Live Engine) ∥ Wave 3a
(TrainingSession) → Wave 3b (Journal/Analytics) → Wave 4 (интеграция + iPhone) —
`docs/domain/MIGRATION_V2.md` §9; issues — umbrella-issue кампании.

## DOMAIN-V2 Wave 1 (2026-10-08)

Линия интеграции `integration/domain-v2` = Wave 0 (`18ecb48`) + #303 (`6290bf0`, принят, PR #311 — draft как
CI-свидетельство) + #304 (`3983108`, принят 2026-10-09, fast-forward; PR #312 — draft как CI-свидетельство). Не
мержится в `main`/`develop/current`; база следующих волн.

- **W1a #303 WorkoutDefinition v2** — принят (второе независимое ревью APPROVED), `6290bf0`.
- **W1b #304 Program + Plan foundation** — ветка `wave1/program-plan-v2`: одна строка `PlanItem` = одно
  занятие, явный кредит `training_sessions.plan_item_id`, OD-2 решён (два полных дня отдыха →
  `min_days_between_starts = 3`, Пн → Чт) и применяется сервером на всех путях старта, будущие недели
  стартуемы, свой план с объёмом по неделям (0 допустим), перенос занятий, единственная идемпотентная
  `converge_user_plan`, аддитивная миграция `d8a3c6f1e2b4`. Спека — `PROJECT_SPEC.md` «Планы v2…»;
  решения реализации — `docs/domain/PROGRAM_PLAN_V2.md` §10. Независимое ревью №1 — CHANGES REQUIRED (B1 удаление
  засчитанного занятия, B2 тест от реальной даты, B3 остановка своего плана — решение владельца: входит в #304,
  C1 строки убранного курса); исправлено. Второе независимое ревью — CHANGES REQUIRED (блокер F: свой план
  материализовал удалённую тренировку; решения владельца — без пересчёта ротации, автоостановка плана без живых
  тренировок, прошлые недели не трогаются); исправлено, ждёт финального фокусного ревью.
- **W1b #304** — финальное фокусное ревью APPROVED WITH NON-BLOCKING FINDINGS; принят (`3983108`) и влит в
  линию интеграции.
- **W1c #305 Course prescription** — ветка `wave1/course-prescription`, перебазирована на принятый #307
  (`2ab2b19`); миграция `e3b9c5d7a2f1` идёт за `f4c1a7e9b3d2` (одна голова). Блок Б несёт `work_sets = 4`
  (absent/null → 4), единственный резолвер `resolve_progression_block` (рабочих = `work_sets` обеих ролей + один
  явный подход на максимум — OD-3 решён), `is_max_set` сохраняется от цели до TrainingSession V2 и прогрессии;
  оболочка `InitialPrescriptionRule` с провенансом, `awaiting_assessment`. Прежнее «прогрессию двигает ТОЛЬКО подход
  на максимум» (`advance_step_progression`) **заменено решением владельца V5.6** (11.10.2026): новые инклюзии —
  программа `pullups_v5_6` (`docs/domain/PULLUPS_V5_6.md`, правило `pullups_v5_6@1`), у каждого блока свой сигнал;
  устаревшие инклюзии — прежняя формула бот-эпохи (`pullups_legacy_step`), без перевода. Реализация —
  `docs/domain/PROGRAM_PLAN_V2.md` §11. Миграция V5.6 `b5d8e1f3a6c9` (за `e3b9c5d7a2f1`).
  Решение владельца 17.10.2026: отдых объёма B — 60 с вместо 30 с (все уровни, будущие живые старты; начатые
  занятия — из своего снимка; без миграции, `B_VOLUME_REST_SECONDS`), `PULLUPS_V5_6.md` §1.
- Дальше: интеграция #306/#308, затем перебазирование #305 (переподвесить миграции после #306/#308); исполнение
  рецепта V5.6 движком #306; UX входов V5.6.

## DOMAIN-V2 Wave 3a — TrainingSession v2 (#307, 2026-10-09)

Ветка `wave2/training-session-v2` от `integration/domain-v2` @ `3983108` (#303 + #304), независимо от #305;
draft PR #315. Одна аддитивная миграция колонок сессии `f4c1a7e9b3d2` (на неё опирается #306), чистый домен
`app/domain/training_session_v2.py`, канонический слой записи (`TrainingSessionV2Service`,
`ManualSessionService`, длительность в `mark_completed`), ED1, R3/R4, идентичность «Тренировку из моих» (D9),
копия без кредита (D10), скрипт `scripts/backfill_training_session_v2.py`. Интерфейс завершения для #306 и
контракт чтения для #308 — `docs/domain/TRAINING_SESSION_V2.md` §8–§9; шов с #305 — §10. Статус: на
принят 2026-10-10 (`integration/domain-v2` → `2ab2b19`). Follow-ups N1–N4, N7, N8, N9 (legacy
`progression/{preview,apply}` может переиграть ручные копии) — открыты, не в #306.

## DOMAIN-V2 Wave 2 — Live Engine v2 (#306, 2026-10-10)

Ветка `wave2/live-engine-v2` от `integration/domain-v2` @ `2ab2b19` (#307 принят), draft PR #316. Живые роуты
вынесены в `app/web/routes_v2_live.py` (механически, OpenAPI байт-в-байт). Чистый движок
`app/domain/live_engine.py` + TS-зеркало `webapp-frontend/src/liveEngine.ts` на общих векторах
`contracts/live_engine_vectors.json` (pytest + vitest). Миграция `a9e6c3d1f5b7`: `engine_plan/engine_state/
engine_status` + `session_events`. Завершение — через `complete_session` #307. Решения — LIVE_ENGINE_V2 §9.
Статус: на независимом ревью. Дальше: #308 (Journal/Analytics), #305 (прескрипция курса); снятие экрана v1 — W4.

## Дальше

1. ~~Draft PR `develop/current` → `main` и CI (#222)~~ — PR #226 (draft), CI зелёный.
2. ~~Staging (#223)~~ — `4610cb6` выкачен на staging 2026-09-29, миграция до `c3d4e5f6a7b8`, health/статика/auth-границы
   проверены; аутентифицированный E2E против staging недоступен (нужен staging BOT_TOKEN + сид БД).
   → QA на реальном iPhone (#224, чек-лист `docs/IPHONE_QA_CHECKLIST.md`) → P0/P1 → production.

Известный долг: монеты/ачивки v2 (#225; см. `PROJECT_SPEC.md §6`); сходимость legacy/v2
прогрессии и истории; скорость pytest; намеренно закарантиненные устаревшие E2E
(`plans-manual-session`, `plans-start-session`, `journal-combined`, `plans-grouping`).

## CRIMPD-PARITY — полный функциональный паритет с Crimpd 8.5.x (с 2026-10-02)

Решение владельца: Crimpd 8.5.x is the full functional UX reference. Replicate user-visible
capabilities where technically possible, adapted to our training domain. Differences require an
explicit documented domain/platform reason. Матрица и issues — `docs/CRIMPD_FULL_PARITY_8_5.md`;
кампания идёт через оркестратор (issues `CRIMPD P0/P1/P2/QA`), каждая задача добавляет свою
проверку в `webapp-frontend/e2e/scenarios/crimpd-parity.spec.ts`. Приоритет — видимая
пользователю поверхность (Главная → Избранное → Детали тренировки → …), не инфраструктура.

## Как вести работу

1. Перед кодом — гейт из `CLAUDE.md` (ветка/HEAD/дерево, `PROJECT_SPEC`, этот файл, нужные
   skills, реальный код, конфликты → стоп на нерешённом продуктовом вопросе).
2. Нетривиальная схема/прогрессия — план с числами до кода (конституция, Принцип II).
3. Миграции только аддитивные (`.claude/skills/migrations-safe`), проверка на непустых таблицах.
4. Чекпойнты небольшие: сфокусированные тесты → коммит → **push**. Полный набор — на
   значимых интеграционных точках, не после каждой правки.
5. Тест, ловящий баг, доказывается откатом исправления (Принцип IV).
6. Поведение изменилось → обновить `PROJECT_SPEC.md` в том же PR; неочевидное/ловушки →
   `docs/ENGINEERING_NOTES.md`.

## Отчёт о проверке (R1–R4)

- Бэкенд: полный набор на R3 — 1403 passed, 1 failed (`test_admin_broadcast` album — флейк базы,
  падает и на `830f205`); `ruff check app tests scripts` чисто.
- Фронтенд: `tsc -b` + `vite build` чисто.
- Браузерный QA (реальные FastAPI + Postgres + Chromium/Playwright): `builder-execution` (6 сценариев:
  reps/time/max/interval/смешанный/дубли), `journal-v2`, `analytics-v2` (4, включая 320/390 px).

## ORCH-2 — GitHub owner UI

Owner-comment dispatcher on main → existing planner/worker on develop/current.
Controls, safety boundaries and sandbox proof: [ORCH_OWNER_UI.md](ORCH_OWNER_UI.md).

## Cloud release control continuity (2026-11-15)

Follow-up #406 implements stable-supervisor complete bundle adoption and independent
recorded controller recovery, including subprocess SIGKILL and bootstrap-preservation
tests. Candidate only: no new bootstrap/install or production operation performed.
Finish the frozen release first; then require full CI/independent security review,
reviewed exact-SHA administrative conversion, and actual cloud adopt/status/recover
acceptance. Reviewed Drive backup #405 and fixed R3 recovery #409 are combined on
PR408 only; main and the critical-release branch remain unchanged.

Candidate controller upgrade adds fixed runner adoption and owner/provenance-bound
R1 apply to the existing bridge. Product runner, compatibility repair and rehearsal
pin are unchanged. Offline synthetic admission/filesystem regressions cover the
new routes; full GitHub checks and independent review remain integration gates.
The new controller is **not installed** and no production action was performed.
Next: reviewed merge, one existing administrative no-key bootstrap, then cloud
readiness/prepare/adoption and separate guarded release/recovery decisions.

## Fixed R3 delivery recovery (#409, 2026-11-15)

A separate once-only owner approval can recover delivery after the exact original
child failed admission before SSH. Both admissions pin original evidence,
immutable approvals and latest first-attempt run/job identities; dedicated dispatch
and global execution reservations prevent cloud replay. Safe diagnostics expose
only enum stage/guard and numeric HTTP status. Historical cause remains UNKNOWN.
Server rollback code, schema, applications and existing claims are unchanged.
Next: independent review and all mandatory CI gates, trusted-main integration,
then a separate owner decision. Implementation/testing does not execute recovery.

## Fixed R3 execution-claim write follow-up (2026-11-15)

Recovery child 43730752868/job 132862408612 failed before SSH with HTTP 403 at
CLAIM_WRITE and no global execution reservation. Align rollback's explicit PR
write permission with the existing comment-writing adapters and add bounded 403
classification plus owner manual-reservation exclusion. The exact 403 reason is
UNKNOWN; the first historical failure also remains UNKNOWN. All existing claims
stay preserved. A second and final fixed failed-before-SSH delivery binds the
entire original plus first-recovery chain and exact latest failed job. It adds
one dedicated dispatch claim while retaining the same global execution marker;
old routes deny that new claim. No log-derived privileges or generic retry are
introduced. Next: independent/native review and mandatory CI, trusted-main
integration, then a separate owner decision. No operation was performed.

## Completed native saved-workout release admission (2026-11-15)

Add synthetic real PostgreSQL/API proof for manual saved definitions, direct live
v1/v2 and repeats, and admit only completed unplanned ownership/snapshot-consistent
history without STEP or plan/program links. A canonical fixed SQL classification
now feeds CLI and the guard's hash-pinned aggregate preflight; same-schema blocked
or unavailable classification refuses before build/STOP. Existing initial migration,
legacy reconciliation, global compatibility, hash and stopped-writer guards remain.
No schema, account/history repair, production action or controller change occurs.
Next: mandatory full CI, native and independent review, then trusted-main integration
and controlled guard adoption before precise production preflight; no diagnostic apply.

Calendar follow-up in the same primary PR addresses the twelve canonical CI
fixture failures without changing production calendar rules. Opt-in pytest plan
fixtures and the finite-identity synthetic E2E harness share explicit calendar
inputs; all other identities and live timers retain ordinary behavior. Focused
backend/guard/rollover/isolation checks: 180 passed. Local browser setup is blocked
by the provider's pinned Chromium download denial, so final hosted visual/full
E2E proof remains mandatory. No old workflow rerun substitutes for final-head CI.

Registry integrity follow-up replaces line-based shell rewriting with the explicit
`e2e_seed_all.sh --list` contract. Inspection expands the original registry without
Python or seed execution; synthetic dispatch tests cover both calendar modes.
Scenario validity, unique identities and spec identity coverage remain required.

Plan-facing seed audit follow-up aligns all seven remaining UTC-day callers with
the API's user-local calendar, shares the existing correct Builder/stepper policy,
and aligns QA visited-week dates and snapshot reporting. Only the generated
`journal_plans_polish` current-week fact is clamped at Monday midnight; other
historical offsets remain intact. PostgreSQL/API regressions cover intended
workout identities/volumes, completed credits, local/UTC week/month/year
boundaries and live planned starts with real engine clocks. The finite visual
harness, registry, application code, SQL and production guard are unchanged.
Next: final-head mandatory GitHub CI and independent review in the same PR.

Residual E2E assertions now resolve the explicit current PlanWeek and navigate
relative future offsets while independently checking week/date/course mapping.
Profile D2 preserves its exact two-day/two-workout fixture through dates-only
signed edits of the same two owned synthetic facts immediately before reading;
the full-suite UTC-midnight drift is reproduced without changing application
semantics. Focused validation: 15 signed PostgreSQL/API, 14 new pure, 14 adjacent
unit and 10 registry cases passed; changed-spec TypeScript checks passed.
No application, seed, SQL, guard, workflow, registry or calendar harness changes.
Next: exact final-head hosted CI and independent review in the same PR.

## Functional E2E typecheck integration (#391, 2026-11-17)

Continue existing PR390 on current main, preserving its branch history.
The seven strict functional TypeScript errors reproduce on current main;
the reviewed DOM.Iterable and fixture-type repairs remove all seven. Add the
functional typecheck before browser execution while preserving the separate
peer-insights/main browser failure reporting. Product/runtime, subscription,
schema and release controls remain unchanged. Acceptance: exact combined-head
CI and review, then protected integration; no production operation.
