# 🤖 Спорт Бот (Telegram Analytics Bot)

Телеграм-бот для анализа спортивных событий и подбора ставок с максимальной проходимостью.

## Особенности
- **Источники расписания и статистики:** 365Scores, LiveScore, ESPN.
- **Источники прогнозов экспертов:** LiveResult, LiveSport, Prognozist, 1vse-pro-sport, Sports.ru, SportAndBets, Betzona, Statarea, Vitibet, MightyTips.
- **ИИ-анализ (OpenRouter):** автопереключение при лимитах (`nvidia/nemotron-3.5-super-vl:free` ➔ `particle-ai/particle-1:free` ➔ `perplexity/pplx-decider-v1.3:free`).
- **Формат выдачи:**
  - Кнопки сбора событий через **20** и **50 минут**.
  - Выбор количества матчей от **4** до **10**.
  - Нажатие на название матча **копирует его в буфер обмена**.
  - До **6 наиболее вероятных событий** на каждый матч с рассчитанным **коэффициентом**, вероятностью и обоснованием.
  - Указание всех источников данных.

---

## 🚀 Инструкция по запуску на хостинге / сервере

### Вариант 1. Обычный запуск на Linux (Ubuntu / Debian)
```bash
# 1. Установите Python и Node.js (Node.js нужен для Betzona AES):
sudo apt update && sudo apt install -y python3 python3-venv python3-pip nodejs

# 2. Распакуйте архив:
unzip sport_bot.zip -d sport_bot
cd sport_bot

# 3. Запустите скрипт (он создаст venv и установит зависимости):
chmod +x run_bot.sh
./run_bot.sh
```

### Вариант 2. Запуск в фоновом режиме через Systemd (рекомендуется для VPS)
Создайте файл службы:
```bash
sudo nano /etc/systemd/system/sportbot.service
```
Вставьте:
```ini
[Unit]
Description=Telegram Sport Bot
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/sport_bot
ExecStart=/root/sport_bot/.venv/bin/python3 bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```
Запустите:
```bash
sudo systemctl daemon-reload
sudo systemctl enable sportbot
sudo systemctl start sportbot
sudo systemctl status sportbot
```

### Вариант 3. Запуск через Docker
```bash
docker compose up -d --build
```
Просмотр логов:
```bash
docker compose logs -f
```
