import os

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY", "")          # Fernet-ключ, см. README
DB_PATH = os.getenv("DB_PATH", "/data/bot.sqlite3")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0") or 0)  # необязательно: /stats

MAX_BROWSERS = int(os.getenv("MAX_BROWSERS", "2"))         # сколько проверок одновременно
MIN_INTERVAL_SEC = int(os.getenv("MIN_INTERVAL_SEC", "120"))
MAX_USERS = int(os.getenv("MAX_USERS", "50"))              # защита от перегрузки сервера
SCREENSHOT_GAP_SEC = 3600

# Подсказки для кнопок. Названия должны совпадать с теми, что показывает сайт:
# предмет ищется по ТОЧНОМУ тексту карточки, область/пункт/язык — по вхождению.
SUBJECTS = [
    "Русский язык", "Белорусский язык", "Математика", "Физика", "Химия", "Биология",
    "География", "История Беларуси", "Всемирная история", "Обществоведение",
    "Английский язык", "Немецкий язык", "Французский язык", "Испанский язык",
]
LANGS = ["русский", "белорусский"]
REGIONS = ["Брестская", "Витебская", "Гомельская", "Гродненская", "Минская", "Могилёвская", "Минск"]
INTERVALS_MIN = [2, 5, 10, 15]
STATUS_OPTIONS = [(0, "выкл"), (60, "раз в час"), (360, "раз в 6 ч"), (1440, "раз в сутки")]

POINTS_TTL_SEC = int(os.getenv("POINTS_TTL_SEC", str(24 * 3600)))  # как долго помнить список пунктов
POINTS_PAGE = 8                                                    # пунктов на странице в кнопках
