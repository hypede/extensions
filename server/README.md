# Сервис каталога extensions.hypede.xyz

Аккаунты, публикация расширений GNOME Shell и тем HypeDE, проверка и
модерация. Сам сайт — статичные страницы в корне репозитория (`catalog/`,
`ru/catalog/`, `assets/store.js`), их раздаёт GitHub Pages; этот сервис —
API, к которому сайт ходит по адресу из `assets/config.js`
(`https://api.extensions.hypede.xyz`).

## Что умеет

- **Аккаунт**: почта и пароль (scrypt), ник, имя, фото (пересобирается в
  PNG 256×256 — метаданные и всё лишнее из файла пропадают), описание до
  500 символов. Вход — подписанный токен в заголовке `Authorization`
  (сайт и API на разных доменах, куки между ними браузеры блокируют);
  «Выйти» и смена пароля отзывают все выданные токены.
- **Публикация**: расширение — ZIP как от `gnome-extensions pack`
  (`metadata.json` и `extension.js` в корне, GNOME Shell 48–51); тема —
  JSON-файл темы HypeDE. Автор подтверждает, что имеет право публиковать
  файл. Новая версия ждёт проверки, а прошлая одобренная остаётся доступной.
- **Автоматическая проверка** (`hypede_store/checks.py`): ClamAV (на
  своём сервере — сразу, на Vercel — из GitHub Actions, см. ниже); разбор
  архива (выход за пределы архива, символьные ссылки, слишком много файлов,
  исполняемые файлы и библиотеки — отклоняются сразу); места кода, которые
  стоит посмотреть: запуск программ, `sudo`/`pkexec`, сеть, `eval`, запись
  в системные каталоги, обращение к паролям и ключам, сжатый или запутанный
  код. У тем — только известные ключи формата, без сетевых адресов,
  встроенные картинки и видео проверяются по сигнатуре, SVG — без скриптов
  и внешних ссылок.
- **Ручная проверка**: ничего не публикуется без модератора. На странице
  `#/moderate` модератор видит отчёт, скачивает версию, одобряет или
  отклоняет с пояснением автору. Блокировка автора —
  `POST /api/mod/users/{ник}/ban`.
- **Облачный помощник** (`hypede_store/cloudai.py`): чат через monorouter.xyz
  для вошедших с подтверждённой почтой, с дневными лимитами (см. ниже).
- **Отказ от ответственности** — на каждой странице каталога, у кнопки
  «Скачать» и в форме публикации: HypeDE не несёт ответственности за вашу
  систему.

## Где хранятся данные

`hypede_store/storage.py`: если задан `BLOB_READ_WRITE_TOKEN` — в приватном
хранилище Vercel Blob, иначе на диске в `HYPEDE_STORE_DATA`. Аккаунты,
работы и индексы — документы JSON (`hypede_store/repo.py`), каталог
читается одним документом и кэшируется на CDN, поэтому обращений к
хранилищу мало.

## Vercel

1. Проект с корнем `server/` (Root Directory), фреймворк FastAPI —
   `index.py` отдаёт приложение.
2. Storage → Create → Blob, доступ **Private**, подключить к проекту —
   появится `BLOB_READ_WRITE_TOKEN`.
3. Переменные окружения:

   | Переменная | Значение |
   |---|---|
   | `HYPEDE_STORE_SECRET` | длинная случайная строка (подпись входов) |
   | `HYPEDE_STORE_MODERATORS` | id вашего аккаунта (см. «Модераторы») |
   | `HYPEDE_STORE_PUBLIC_URL` | адрес API, например `https://api.extensions.hypede.xyz` |
   | `HYPEDE_STORE_ORIGINS` | `https://extensions.hypede.xyz` |
   | `HYPEDE_STORE_SCAN_TOKEN` | ещё одна случайная строка — для антивируса |

4. Домен `api.extensions.hypede.xyz`: Settings → Domains, у регистратора —
   запись CNAME `api.extensions` → `cname.vercel-dns.com`. Адрес API для
   сайта — в `assets/config.js`.
5. Антивирус: в репозитории сайта секрет `HYPEDE_SCAN_TOKEN` с тем же
   значением, что `HYPEDE_STORE_SCAN_TOKEN`. Workflow
   `.github/workflows/antivirus.yml` каждые полчаса сканирует новые
   загрузки ClamAV; заражённые отклоняются сами.

Ограничение Vercel: запрос и ответ функции — до 4,5 МБ, поэтому файлы
расширений, тем и картинки — до 4 МБ.

## Облачный помощник (monorouter.xyz)

Ключ monorouter хранится только в переменных окружения сервера: программа
HypeDE его не видит и ходит сюда с токеном входа. Без `MONOROUTER_API_KEY`
`/api/ai/chat` отвечает 503, а `/api/ai/limits` — `available: false`.

| Переменная | Значение |
|---|---|
| `MONOROUTER_API_KEY` | ключ `mr-…` со страницы monorouter.xyz/dashboard/key |
| `HYPEDE_AI_MODEL` | модель, по умолчанию `deepseek-flash`; список — `GET https://monorouter.xyz/v1/models` |
| `HYPEDE_AI_URL` | по умолчанию `https://monorouter.xyz/v1` |

У monorouter один ключ на всех, и у ключа свои пределы: 20 запросов в минуту
и 20 млн токенов в сутки. Когда они кончаются (429) или у модели нет мест
(503), сервер отвечает `{"error": …, "code": "overloaded"}`. Вопросы видят
monorouter и владелец модели (у `deepseek-flash` это DeepSeek), об этом
сказано в «Настройках» и в чате. Меняете модель — поправьте и эти тексты.

Лимиты на пользователя (день — по UTC), каждый меняется переменной
`HYPEDE_AI_<ИМЯ>`, например `HYPEDE_AI_MESSAGES_PER_DAY=100`:

| Лимит | По умолчанию | Что ограничивает |
|---|---|---|
| `MESSAGES_PER_DAY` | 50 | сообщений в день |
| `MESSAGES_PER_MINUTE` | 6 | сообщений в минуту |
| `INPUT_CHARS` | 4000 | символов в одном сообщении |
| `INPUT_CHARS_PER_DAY` | 300000 | символов, отправленных модели за день, вместе с историей разговора |
| `SERVER_MESSAGES_PER_DAY` | 1000 | сообщений в день от всех вместе |
| `CONTEXT_CHARS` | 24000 | символов всей переписки, что уходит модели (старое отрезается) |
| `OUTPUT_TOKENS` | 1500 | токенов в одном ответе |
| `OUTPUT_TOKENS_PER_DAY` | 60000 | токенов ответов в день |
| `HISTORY` | 20 | последних сообщений переписки |

Кроме того, один пользователь ждёт один ответ за раз. При отказе API
отвечает 429 (413 для длинного сообщения) с `detail.code` и `resetsAt`.
Ответ идёт потоком SSE: `{"delta": …}`, в конце `{"done": true, "usage": …,
"left": …}` или `{"error": …, "code": …}`; если модель не ответила, сообщение не
засчитывается. Вход с компьютера (`"device": true` в `/api/auth/login`)
действует год, с сайта — 30 дней.

## Подтверждение почты (Cloudflare)

Без подтверждённой почты нельзя публиковать. Письмо уходит через REST API
Cloudflare Email Service, Worker не нужен. Нужно:

1. Домен в Cloudflare DNS и тариф Workers Paid (на бесплатном письма уходят
   только на подтверждённые адреса аккаунта).
2. Compute → Email Service → Email Sending → Onboard Domain → `hypede.xyz`.
   Cloudflare сам добавит записи `cf-bounce` (MX, SPF, DKIM) и DMARC.
3. API-токен с правом Email Sending (Edit) и переменные:

   | Переменная | Значение |
   |---|---|
   | `HYPEDE_MAIL_CF_ACCOUNT` | ID аккаунта Cloudflare |
   | `HYPEDE_MAIL_CF_TOKEN` | токен с правом Email Sending |
   | `HYPEDE_MAIL_FROM` | `HypeDE <no-reply@hypede.xyz>` |
   | `HYPEDE_STORE_SITE` | `https://extensions.hypede.xyz` |

Без этих переменных почта не проверяется, и все аккаунты считаются
подтверждёнными. Аккаунты, созданные до включения почты, тоже подтверждены.

## bot-hosting.net

Python 3.12 или новее, репозиторий `hypede/extensions` с GitHub, файл запуска
`server/main.py` (порт он берёт из `SERVER_PORT`). Зависимости — в
`requirements.txt` в корне, он подключает `server/requirements.txt`.
Переменные — как в таблице выше, без `BLOB_READ_WRITE_TOKEN`, плюс
`HYPEDE_STORE_DATA=server/data`: тогда всё лежит на диске сервера.
ClamAV в 256 МБ памяти не помещается, поэтому загрузки проверяет тот же
workflow `antivirus.yml`. Домен `api.extensions.hypede.xyz` подключается в
панели (Custom domain): у регистратора — запись TXT для проверки и CNAME на
адрес приложения `*.apps.bot-hosting.cloud`.
В `FORWARDED_ALLOW_IPS` впишите адрес прокси хостинга, иначе лимиты входа
станут общими для всех. Этот адрес виден в журнале: пока сервер прокси не
доверяет, все запросы приходят с одного адреса и ненулевого порта.

## Свой сервер

```
pip install -r server/requirements.txt
cd server
HYPEDE_STORE_PUBLIC_URL=http://127.0.0.1:8080 HYPEDE_STORE_ORIGINS=http://127.0.0.1:8000 \
HYPEDE_STORE_SECRET=что-нибудь-длинное \
python -m uvicorn index:app --port 8080
```

Сайт рядом: `python3 -m http.server 8000` в корне репозитория, а в консоли
браузера — `localStorage.hypedeApi = 'http://127.0.0.1:8080'`.

Docker-образ с ClamAV — `server/Dockerfile`, за Caddy
(`server/Caddyfile.example`). Данные — в томе `/data`.

Адресу из `X-Forwarded-For` сервер верит, только если запрос пришёл из
частной сети, то есть от прокси рядом. Прокси с другим адресом
перечисляются в `FORWARDED_ALLOW_IPS`.

## Модераторы

`python -m hypede_store.admin moderator НИК` (там же `ban`, `unban`,
`queue`); команда работает с тем же хранилищем, что и сервис. Если на
хостинге нет командной строки, впишите id аккаунта в
`HYPEDE_STORE_MODERATORS`: он лежит в `index/handle/<ник>.json`. Ник или почта
не подойдут: их может занять кто угодно.

Правка карточки одобренной работы (название, описания, ссылка, картинка)
тоже ждёт модератора и до проверки никому не видна.

## Тесты

```
cd server && python -m pytest tests
```
