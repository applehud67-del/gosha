# Гоша АИ

Telegram-бот на aiogram 3. Работает с любым OpenAI-совместимым API: Groq, Google Gemini, DeepSeek, OpenRouter.

## Команды

- `/start` — приветствие
- `/profile` — аватарка, ник, юзернейм, ID и время с Гошей
- `/promt` — задать свой промт для Гоши
- `/cleaner` — Гоша забывает диалог, чат стирается у обоих, счётчик времени обнуляется

## Деплой на Railway

1. Залей эту папку в репозиторий на GitHub.
2. На railway.com: **New Project → Deploy from GitHub repo**, выбери репозиторий.
3. Во вкладке **Variables** добавь:
   - `BOT_TOKEN` — токен от @BotFather
   - `LLM_API_KEY` — ключ сервиса нейросети
   - `LLM_BASE_URL` — адрес API
   - `LLM_MODEL` — название модели

   Готовые значения для бесплатных сервисов смотри в `.env.example`.
4. Во вкладке **Settings → Volumes** (или правый клик по сервису → **Attach Volume**) создай Volume с путём монтирования `/data`.
   Без него история, промты и счётчик времени пропадут при каждом новом деплое.
5. Дождись деплоя и открой логи: должно появиться `Start polling`.

Домен и порт не нужны: бот работает через long polling как фоновый worker.

## Локальный запуск

```bash
pip install -r requirements.txt
export BOT_TOKEN=...
export LLM_API_KEY=...
export LLM_BASE_URL=https://api.groq.com/openai/v1
export LLM_MODEL=llama-3.1-8b-instant
python main.py
```
