from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# Меняется при каждом значимом релизе — проверка, что Render подтянул новый код.
BUILD_VERSION = "2027-01-01-enrich-guess-source-site"

ENRICH_STATUS_PREVIEW_COMPANIES_RUNNING = max(10, int(os.getenv("ENRICH_STATUS_PREVIEW_COMPANIES_RUNNING", "40")))
ENRICH_STATUS_PREVIEW_COMPANIES_DONE = max(20, int(os.getenv("ENRICH_STATUS_PREVIEW_COMPANIES_DONE", "80")))
ENRICH_STATUS_CONTACT_SCAN = max(500, int(os.getenv("ENRICH_STATUS_CONTACT_SCAN", "2500")))
ENRICH_STATUS_CONTACT_RETURN = max(50, int(os.getenv("ENRICH_STATUS_CONTACT_RETURN", "200")))

MAX_EXPORT_PHONES = 6

# Если на сайте больше N уникальных номеров — оставляем только мобильные, не более M штук.
PHONES_OVERFLOW_THRESHOLD = 10
PHONES_OVERFLOW_MOBILE_MAX = 10

XMLRIVER_USER = os.getenv("XMLRIVER_USER", "").strip()
XMLRIVER_KEY = os.getenv("XMLRIVER_KEY", "").strip()
YANDEX_XML_USER = os.getenv("YANDEX_XML_USER", "").strip()
YANDEX_XML_KEY = os.getenv("YANDEX_XML_KEY", "").strip()
SCRAPINGBEE_API_KEY = os.getenv("SCRAPINGBEE_API_KEY", "").strip()
SCRAPINGFISH_API_KEY = os.getenv("SCRAPINGFISH_API_KEY", "").strip()
ZENROWS_API_KEY = os.getenv("ZENROWS_API_KEY", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
DADATA_API_KEY = os.getenv("DADATA_API_KEY", "").strip()
PORT = int(os.getenv("PORT") or os.getenv("SIGNAL_SCOUT_PORT") or "8765")
ENRICH_MAX_INNS = max(1, min(5000, int(os.getenv("ENRICH_MAX_INNS", "5000"))))
ENRICH_CONCURRENCY = max(1, min(20, int(os.getenv("ENRICH_CONCURRENCY", "10"))))
# Платная проверка подобранных адресов. Без ключа не используется.
HUNTER_API_KEY = os.getenv("HUNTER_API_KEY", "").strip()
HUNTER_LIMIT = max(0, int(os.getenv("HUNTER_LIMIT", "100")))
# Платная проверка ящика, когда порт 25 закрыт. Пустой ключ — не используется.
# https://www.reoon.com/articles/api-documentation-of-reoon-email-verifier/
REOON_API_KEY = (os.getenv("VERIFIER_API_KEY") or os.getenv("REOON_API_KEY") or "").strip()
REOON_LIMIT = max(0, int(os.getenv("REOON_LIMIT", "200")))
# false — не ходить в Reoon, даже если ключ задан.
VERIFY_VIA_API = os.getenv("VERIFY_VIA_API", "true").strip().lower() not in {"0", "false", "no", "off"}
# Свой сервер проверки ящиков (verifier/) для случая, когда здесь порт 25 закрыт.
SMTP_VERIFIER_URL = os.getenv("SMTP_VERIFIER_URL", "").strip()
SMTP_VERIFIER_KEY = os.getenv("SMTP_VERIFIER_KEY", "").strip()
ENRICH_DIR = Path(os.getenv("ENRICH_DIR", str(ROOT / "data" / "enrich")))
CRAWL_CONCURRENCY = max(1, min(15, int(os.getenv("CRAWL_CONCURRENCY", "5"))))
FILTER_ALIVE_CONCURRENCY = max(4, min(20, int(os.getenv("FILTER_ALIVE_CONCURRENCY", "16"))))
FILTER_ALIVE_TIMEOUT = max(3, min(15, int(os.getenv("FILTER_ALIVE_TIMEOUT", "6"))))
# Сколько максимум секунд тратить на проверку «живой сайт» на шаге Фильтры.
FILTER_ALIVE_BUDGET_SEC = max(30, min(600, int(os.getenv("FILTER_ALIVE_BUDGET_SEC", "120"))))
HTTP_TIMEOUT = max(5, int(os.getenv("HTTP_TIMEOUT", "20")))
# Тяжёлые лендинги (1+ МБ) с Render часто не укладываются в 45 с.
SITE_TIMEOUT = max(10, int(os.getenv("SITE_TIMEOUT", "60")))
SITE_CRAWL_TIMEOUT = max(15, int(os.getenv("SITE_CRAWL_TIMEOUT", "150")))
SERP_TIMEOUT = max(30, int(os.getenv("SERP_TIMEOUT", "90")))
FETCH_RETRIES = max(1, min(5, int(os.getenv("FETCH_RETRIES", "3"))))
SERP_PAGES = max(1, min(10, int(os.getenv("SERP_PAGES", "4"))))
DEFAULT_MAX_SITES = 50
SERP_MAX_RESULTS_PER_QUERY = max(50, int(os.getenv("SERP_MAX_RESULTS_PER_QUERY", "100")))
DB_PATH = Path(os.getenv("SIGNAL_SCOUT_DB_PATH", str(ROOT / "data" / "signal_scout.db")))

# Проверенные конкуренты Опалубки — для быстрого теста обхода без XMLRiver
PILOT_SEED_DOMAINS = (
    "best-opalubka.ru",
    "avant-opalubka.ru",
    "arsipro.ru",
    "opalubka-trade.ru",
    "faneratorg.ru",
    "prosto-monolit.ru",
    "myopalubka.ru",
    "egds.ru",
    "opalubkaset.ru",
    "renta76.ru",
    "arendaopalubki52.ru",
    "gora-nn.ru",
)

DEFAULT_PILOT_QUERIES = (
    "аренда опалубки",
    "аренда крупнощитовой опалубки",
    "аренда мелкощитовой опалубки",
    "аренда опалубки Москва",
    "аренда опалубки Щелково",
    "аренда опалубки Ярославль",
    "аренда опалубки Владимир",
    "аренда опалубки Нижний Новгород",
)

AGGREGATOR_DOMAINS = frozenset({
    "avito.ru", "www.avito.ru", "m.avito.ru",
    "2gis.ru", "www.2gis.ru",
    "yell.ru", "www.yell.ru",
    "pulscen.ru", "www.pulscen.ru",
    "kudago.com", "www.kudago.com",
    "yandex.ru", "www.yandex.ru", "ya.ru",
    "google.com", "www.google.com",
    "google.ru", "www.google.ru",
    "wikipedia.org", "ru.wikipedia.org", "uk.wikipedia.org", "en.wikipedia.org",
    "youtube.com", "www.youtube.com", "youtu.be",
    "vk.com", "www.vk.com", "m.vk.com",
    "t.me", "telegram.me", "telegram.org",
    "zen.yandex.ru", "dzen.ru", "dzen.ru",
    "facebook.com", "instagram.com", "ok.ru", "mail.ru",
    "ozon.ru", "wildberries.ru", "market.yandex.ru",
})

# СМИ, банки, вузы, справочники, SaaS — не конкуренты в B2B-нише
JUNK_RESULT_DOMAINS = frozenset({
    "klerk.ru", "vc.ru", "habr.com", "dtf.ru", "cyberleninka.ru", "cossa.ru",
    "lifehacker.ru", "sberbank.ru", "tbank.ru", "banki.ru", "consultant.ru",
    "kontur.ru", "bitrix24.ru", "moedelo.org", "sbercrm.com", "envybox.io",
    "advantshop.net", "aspro.cloud", "aspro.ru", "vtiger.com", "jaycopilot.com",
    "allo.tochka.com", "kdelu.vtb.ru", "journal.sovcombank.ru", "zakonrf.info",
    "advgazeta.ru", "kp.ru", "business.ru", "upr.ru", "assistentus.ru",
    "audit-it.ru", "kpfu.ru", "kubsu.ru", "lib.rosdiplom.ru", "elib.utmn.ru",
    "imi-samara.ru", "advertisingforum.ru", "tjournal.ru", "pikabu.ru",
    "lenta.ru", "rbc.ru", "mk.ru", "ria.ru", "interfax.ru",
})

CATALOG_DOMAINS = frozenset({
    "kudagid.ru", "www.kudagid.ru",
    "2gis.ru", "www.2gis.ru",
})

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 SignalScout/1.0"
)
