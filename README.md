# VoxGlass — Neural TTS Gateway & Liquid Glass Studio (Wispbyte Ready)

Высокопроизводительный защищённый TTS-шлюз и студия на Python (FastAPI + Uvicorn + SQLite WAL) с 4 движками, Google-уровнем безопасности, живой консолью Wispbyte и интерфейсом в стиле Apple Liquid Glass.

## Быстрый запуск на Wispbyte.com
1. Создайте Python-сервер на [wispbyte.com](https://wispbyte.com/).
2. Загрузите архив `voxglass-wispbyte.zip` в раздел **Files** и нажмите **Unarchive**.
3. В разделе **Startup** укажите точку входа: `main.py` (зависимости из `requirements.txt` установятся автоматически, либо выполните `pip install -r requirements.txt`).
4. Запустите сервер и **в консоли Wispbyte** создайте Суперадминистратора (создать его можно ТОЛЬКО из консоли!):
   ```
   superadmin create admin ВАШ_НАДЁЖНЫЙ_ПАРОЛЬ
   ```
5. Откройте адрес вашего сервера в браузере и войдите в систему. При желании включите 2FA (Google Authenticator) в профиле безопасности.

## Управление из живой консоли Wispbyte
Вводите команды прямо во вкладке **Console** работающего сервера (или через `python cli.py ...`):
- `superadmin create <login> <password>` — создать суперадмина (только консоль!)
- `admin create <login> <password> [perm1,perm2|all]` — создать админа с гранулярными правами
- `web disable` / `web enable` / `web enable 5m` / `web enable 90s` — выключить или включить веб-интерфейс (в том числе по таймеру; из веба обратно включить нельзя!)
- `api disable` / `api enable` / `api enable 10m` — выключить или включить API по таймеру
- `access public` / `access auth` — сделать веб-TTS доступным всем или только по логину/паролю
- `engine install <edge|piper|silero|sherpa>` — выборочно установить ТОЛЬКО нужный движок (экономия диска!)
- `engine download <piper|silero|sherpa> <model_id>` — скачать конкретную голосовую модель
- `status` — статус сервера, активные таймеры, RAM-кэш и диски

## Подключённые TTS движки
1. **Edge TTS** (`edge`) — [rany2/edge-tts](https://github.com/rany2/edge-tts), 300+ нейросетевых голосов, ~2 МБ на диске.
2. **Piper1-GPL** (`piper`) — [OHF-Voice/piper1-gpl](https://github.com/OHF-Voice/piper1-gpl), быстрый локальный ONNX TTS.
3. **Silero TTS ONNX** (`silero`) — [some1-in-here/silero-tts-onnx](https://github.com/some1-in-here/silero-tts-onnx), русский 48 kHz TTS без PyTorch (~25x realtime).
4. **Sherpa-ONNX** (`sherpa`) — [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), сверхлёгкий C++/ONNX TTS.

## Примеры API запросов
Стандартный префикс (`/api/v1`, редактируется в Админке):
```bash
# С API ключом (и паролем через заголовок или формат key:password)
curl -G "https://YOUR_HOST/api/v1/tts" \
  -H "Authorization: Bearer vg_YOUR_KEY:YOUR_KEY_PASSWORD" \
  --data-urlencode "text=Привет из VoxGlass!" \
  --data-urlencode "engine=edge" \
  --data-urlencode "voice=ru-RU-SvetlanaNeural" \
  --data-urlencode "speed=1.35" \
  --data-urlencode "pitch=2" \
  --data-urlencode "format=mp3" \
  --output speech.mp3
```
Поддерживается **любая скорость от `0.01` до `10.0`**, тональность от `-24` до `+24` полутонов, громкость `0.0`–`3.0` и форматы `mp3`, `wav`, `ogg`, `flac`.
Кастомные редактируемые ссылки (например `/say`, `/bot/voice`) создаются в **Админке -> Ссылки** — с авторизацией `без ключа`, `по паролю`, `по ключу` или `ключ + пароль`.
