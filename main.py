import json
import os
import re
import hashlib
import time
from datetime import datetime, timedelta
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

CONFIG_PATH = "config.json"
SEEN_PATH = "seen.json"

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
HH_USER_AGENT = os.environ.get("HH_USER_AGENT", "JobBot/1.0 (jobbot@example.com)")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def make_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def is_excluded(title: str, config: dict) -> bool:
    title_lower = title.lower()
    for word in config["hh"]["exclude_title"]:
        if word in title_lower:
            return True
    return False


def is_excluded_by_description(description: str, config: dict) -> bool:
    if not config["hh"].get("exclude_by_description", False):
        return False
    desc_lower = description.lower()
    for phrase in config["hh"]["exclude_description_phrases"]:
        if phrase in desc_lower:
            return True
    return False


def fetch_hh_vacancies(config: dict) -> list:
    """Парсит HTML-страницу поиска hh.ru по региону и текстам поиска."""
    subdomain = config["hh"]["region_subdomain"]
    area = config["hh"]["area_id"]
    headers = {"User-Agent": HH_USER_AGENT}
    vacancies = []
    seen_links = set()

    for search_text in config["hh"]["search_texts"]:
        params = {
            "text": search_text,
            "area": area,
            "experience": "1,2",  # без опыта + 1–3 года
        }
        url = f"https://{subdomain}.hh.ru/search/vacancy"

        response = requests.get(url, params=params, headers=headers, timeout=30)
        response.raise_for_status()
        print(f"hh.ru: длина ответа для '{search_text}': {len(response.text)}")
        print(f"hh.ru: начало ответа: {response.text[:200]}")

        soup = BeautifulSoup(response.text, "html.parser")
        items = soup.find_all(attrs={"data-qa": re.compile(r"^vacancy-serp__vacancy( |$)")})
        print(f"hh.ru: найдено элементов для '{search_text}': {len(items)}")

        for item in items:
            title_el = item.find("a", attrs={"data-qa": "serp-item__title"})
            if not title_el:
                continue

            title = title_el.get_text(strip=True)
            allowed_keywords = ["python", "разработчик", "developer", "backend", "программист",]
            if not any(kw in title.lower() for kw in allowed_keywords):
                continue
            link = title_el.get("href", "")
            if not link or link in seen_links:
                continue
            seen_links.add(link)

            if is_excluded(title, config):
                continue

            # зарплата
            salary = None
            salary_el = item.find(attrs={"data-qa": "vacancy-serp__vacancy-compensation"})
            if salary_el:
                salary = extract_salary(salary_el.get_text(" ", strip=True))
                if salary is not None and salary < config["hh"]["min_salary"]:
                    continue

            # описание (короткое, если есть)
            snippet_el = item.find(attrs={"data-qa": "vacancy-serp__vacancy_snippet_responsibility"})
            description = snippet_el.get_text(" ", strip=True) if snippet_el else ""
            if is_excluded_by_description(description, config):
                continue

            vacancies.append({
                "id": make_id(link),
                "title": title,
                "link": link,
                "description": description,
                "salary": salary,
                "pub_date": "",
                "source": "hh.ru",
            })

    return vacancies


def extract_salary(text: str):
    """Пытается вытащить минимальную зарплату из текста."""
    if not text:
        return None
    match = re.search(r"от\s*([\d\s]+)\s*", text)
    if match:
        digits = re.sub(r"\s", "", match.group(1))
        if digits.isdigit():
            return int(digits)
    return None

def split_digest(text: str, channel: str, link: str) -> list:
    """Разбивает пост-подборку на отдельные вакансии, сохраняя подзаголовки."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []

    header = lines[0]
    current_subheader = ""
    items = []
    current = []

    for line in lines[1:]:
        # подзаголовок — строка, заканчивающаяся на ":" (например, "Junior Python:")
        if line.endswith(":") and not line.startswith(("-", "•", "*")):
            current_subheader = line
            continue

        if re.match(r"^[-•*]\s+", line) or re.match(r"^\d+\.\s+", line):
            if current:
                items.append((current_subheader, " ".join(current)))
            current = [re.sub(r"^[-•*\d.\s]+", "", line)]
        else:
            current.append(line)

    if current:
        items.append((current_subheader, " ".join(current)))

    if not items:
        return [{
            "id": make_id(link),
            "title": text[:100],
            "link": link,
            "description": text,
            "salary": extract_salary(text),
            "pub_date": "",
            "source": f"@{channel}",
        }]

    result = []
    for subheader, item in items:
        full_text = f"{header}\n{subheader}\n{item}".strip()
        result.append({
            "id": make_id(link + item[:50]),
            "title": item[:100],
            "link": link,
            "description": full_text,
            "salary": extract_salary(full_text),
            "pub_date": "",
            "source": f"@{channel}",
        })
    return result
def fetch_telegram_channel(channel: str) -> list:
    """Парсит публичную веб-версию канала t.me/s/<channel>."""
    url = f"https://t.me/s/{channel}"
    headers = {"User-Agent": "Mozilla/5.0"}
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    messages = soup.find_all("div", class_="tgme_widget_message")

    vacancies = []
    for msg in messages[-10:]:
        text_el = msg.find("div", class_="tgme_widget_message_text")
        if not text_el:
            continue
        text = text_el.get_text("\n", strip=True)
        msg_id = msg.get("data-post", "")
        link = f"https://t.me/{msg_id}" if msg_id else f"https://t.me/{channel}"
        vacancies.extend(split_digest(text, channel, link))
    return vacancies


def filter_channel_vacancy(v: dict, config: dict) -> bool:
    text = (v["title"] + " " + v["description"]).lower()
    title_only = v["title"].lower()

    if "python" not in text:
        return False

    junior_words = ["junior", "стажёр", "стажер", "джуниор", "intern", "начинающий", "без опыта"]
    if not any(kw in text for kw in junior_words):
        return False

    # исключения проверяем ТОЛЬКО по заголовку, а не по всему описанию
    for word in config["hh"]["exclude_title"]:
        if word in title_only:
            return False

    salary = v.get("salary")
    if salary is not None and salary < config["hh"]["min_salary"]:
        return False
   
    return True


def send_telegram_message(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    response = requests.post(url, json=payload, timeout=30)
    response.raise_for_status()


def format_vacancy(v: dict) -> str:
    salary = f"💰 от {v['salary']:,} ₽".replace(",", " ") if v.get("salary") else "💰 зарплата не указана"
    return (
        f"<b>{v['title']}</b>\n"
        f"{salary}\n"
        f"🔗 <a href=\"{v['link']}\">Открыть вакансию</a>\n"
        f"📡 {v['source']}"
    )


def main():
    config = load_json(CONFIG_PATH, {})
    seen = load_json(SEEN_PATH, {"ids": []})
    seen_ids = set(seen.get("ids", []))

    all_vacancies = []

    try:
        hh_vacancies = fetch_hh_vacancies(config)
        all_vacancies.extend(hh_vacancies)
    except Exception as e:
        print(f"Ошибка hh.ru: {e}")

    for channel in config.get("telegram_channels", []):
        try:
            channel_vacancies = fetch_telegram_channel(channel)
            for v in channel_vacancies:
                if filter_channel_vacancy(v, config):
                    all_vacancies.append(v)
                else:
                    print(f"Отсеяно канал {channel}: {v['title'][:80]}")
            time.sleep(1)
        except Exception as e:
            print(f"Ошибка канала {channel}: {e}")

    new_vacancies = [v for v in all_vacancies if v["id"] not in seen_ids]
    new_vacancies = new_vacancies[:config.get("max_vacancies_per_run", 10)]

    if not new_vacancies:
        send_telegram_message("🔍 Новых вакансий не найдено.")
        return

    for v in new_vacancies:
        try:
            send_telegram_message(format_vacancy(v))
            seen_ids.add(v["id"])
        except Exception as e:
            print(f"Ошибка отправки: {e}")

    seen["ids"] = list(seen_ids)
    save_json(SEEN_PATH, seen)
    print(f"Отправлено новых вакансий: {len(new_vacancies)}")


if __name__ == "__main__":
    main()
