# tgdl-bot: ссылка → видео, фото или трек прямо в чате

Telegram-бот на своём сервере (проверен на Raspberry Pi 4): получает ссылку и присылает файл.
*A self-hosted Telegram bot: send a TikTok / YouTube / Pinterest / Spotify link, get the media back. Works in DM and as a Telegram Business bot. Docs below are in Russian.*

## Что умеет

| Сайт | Что приходит |
|---|---|
| TikTok | видео без водяного знака, со звуком, лучшее качество |
| YouTube | видео до 1080p, какое влезает в 50 МБ |
| Pinterest | фото, видео, галереи |
| Spotify (только треки) | m4a с обложкой и тегами |

- Статус загрузки в чате, можно со своим премиум-эмодзи (пришли его боту в личку).
- Повторная ссылка отправляется мгновенно (по `file_id`, без скачивания).
- Загрузки на диске не остаются.
- Сам перезапускается, если перестал достукиваться до Telegram.

Spotify-аудио защищено DRM, поэтому бот берёт название, артиста и длину со страницы трека и ищет эту песню на YouTube. Это может оказаться перезаливка, а не оригинал.

## Как реагирует

**В личке с ботом** (только владелец): кинь ссылку, получишь файл.

**Business-режим** (бот подключён в настройках Telegram: «Автоматизация чатов», в части клиентов «Telegram для бизнеса → Чат-боты»):

- `.d <ссылка>` от тебя в любом личном чате: бот присылает медиа от твоего имени и удаляет команду.
- Ссылка собеседника или твоя без `.d` (TikTok, Pinterest, Spotify): бот отвечает на неё медиа. YouTube так не скачивается.
- Чужие сообщения бот не изменяет и не удаляет.

> **Важно.** В Business-режиме Telegram присылает боту **все сообщения** подключённых чатов. Код смотрит только на ссылки и не сохраняет переписку, но учитывай это: держи сервер и токен в безопасности, а лишние чаты исключи в настройках. Автоответ на ссылки собеседников идёт от твоего имени.

## Установка (Debian / Ubuntu / Raspberry Pi OS)

Нужны Python 3.10+, `ffmpeg` и токен бота.

```bash
sudo apt install -y git python3-venv ffmpeg
sudo git clone https://github.com/velime/tgdl-bot.git /opt/tgdl
sudo useradd -r -s /usr/sbin/nologin -d /opt/tgdl -M tgdl
sudo chown -R tgdl:tgdl /opt/tgdl
sudo -u tgdl python3 -m venv /opt/tgdl/venv
sudo -u tgdl /opt/tgdl/venv/bin/pip install -r /opt/tgdl/requirements.txt
sudo -u tgdl cp /opt/tgdl/.env.example /opt/tgdl/.env
sudo chmod 600 /opt/tgdl/.env
sudo nano /opt/tgdl/.env
```

В `.env` впиши `BOT_TOKEN` (от [@BotFather](https://t.me/BotFather)) и `OWNER_ID` (свой числовой id).

```bash
sudo cp /opt/tgdl/tgdl.service /etc/systemd/system/
sudo systemctl enable --now tgdl
journalctl -u tgdl -f
```

Для Business-режима: в @BotFather включи **Bot Settings → Business Mode**, затем добавь бота в настройках Telegram и дай права на сообщения (чтобы удалять команду и править статус).

## Прокси (если что-то заблокировано)

- `PROXY` — HTTP-прокси (например, локальный xray). Через него идут Telegram и поддерживаемые сайты.
- `MEDIA_PROXY` — необязательный второй, более быстрый, для Telegram, TikTok и YouTube. Если загрузка через него не удалась, бот повторяет её через `PROXY`. Для Telegram такого отката в коде нет: держи `MEDIA_PROXY` надёжным или сделай откат на стороне прокси.

Зависшие соединения бот обрывает через 8 секунд и повторяет.

## Обслуживание

Сайты часто меняются, и `yt-dlp` перестаёт работать. Обновляй раз в неделю-две:

```bash
sudo -u tgdl /opt/tgdl/venv/bin/pip install -U "yt-dlp[default,curl-cffi]" gallery-dl && sudo systemctl restart tgdl
```

## Ограничения

- Telegram Bot API принимает файлы до 50 МБ.
- Видео с возрастным ограничением или «только после входа» не скачиваются (cookies не поддерживаются).
- Нет лимита частоты на чат, только 2 параллельные загрузки.
- На слабой машине YouTube обрабатывается 10–20 секунд.

## Тесты

```bash
python test_bot.py
```

Сеть и токен не нужны.

## Ответственность

Для личного использования. Соблюдай правила сайтов и авторские права: скачивай то, на что у тебя есть право.

## Лицензия

[MIT](LICENSE)
