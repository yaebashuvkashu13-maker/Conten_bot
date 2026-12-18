# Автоподбор PUBG для личного чата Telegram

Нужны Python 3.11+, FFmpeg с libx264, доступ к YouTube и Telegram. Для полной поддержки YouTube установите Deno и добавьте его в PATH. Используйте видео, которые разрешено скачивать и использовать в коммерческих целях. Бот права не проверяет.

Из корня проекта или распакованного архива в Bash выполните

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U numpy opencv-python-headless requests 'yt-dlp[default]'
python -m unittest discover -s tests -p test_pubg_auto.py
```

Отправьте /start своему боту. Нужен отдельный бот без webhook и других процессов getUpdates. Введите числовой ID своего личного аккаунта и токен от BotFather в терминале сервера.

```bash
read -rp 'Telegram ID: ' OWNER_ID
read -rsp 'Bot token: ' BOT_TOKEN
export OWNER_ID BOT_TOKEN
export PUBG_QUERY='PUBG Mobile Metro Royale gameplay no commentary'
python scripts/pubg_auto.py
```

Пока процесс запущен, каждый час он проверяет до четырёх записей из первых 30 результатов. Длина исходников от 30 секунд до 30 минут. За цикл отправляет максимум один клип. Повторно обработанные источники пропускает после успешной отправки или отсутствия подходящего боя. Исходники временные. Сохраняйте metro-visual.sqlite3 между запусками.

Локальная проверка без Telegram и YouTube

```bash
python scripts/pubg_auto.py --local match.mp4
```

При наличии кандидата появится match.highlight.mp4. Сохраняются пропорции исходника. Бот выбирает до 12 динамичных окон по 8 секунд и проверяет игровые уведомления. Отправляет один фрагмент на 12–18 секунд. Уведомление не гарантирует убийство игрока. Оценки меняют ранжирование, причины отказа сохраняются отдельно. Для нового набора признаков используется отдельная база.
