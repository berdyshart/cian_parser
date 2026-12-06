import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pandas as pd
from playwright.sync_api import Locator, Page, sync_playwright


@dataclass(frozen=True)
class ScraperConfig:
    output_dir: str = "cian_data_raw"
    max_pages: int = 30
    sale_weekday: int = 4  # 0=Пн, 1=Вт, 2=Ср, 3=Чт, 4=Пт, 5=Сб, 6=Вс
    viewport_width: int = 1366
    viewport_height: int = 768
    warmup_timeout_ms: int = 30000
    page_timeout_ms: int = 25000
    cards_selector_timeout_ms: int = 10000
    captcha_wait_sec: int = 25
    min_city_delay_sec: float = 2.0
    max_city_delay_sec: float = 4.0

    locations: dict[str, tuple[str, str]] = field(default_factory=lambda: {
        "Новосибирск": ("novosibirsk", ""),
        "Бердск": ("novosibirsk", "novosibirskaya-oblast-berdsk"),
        "Кольцово": ("novosibirsk", "novosibirskaya-oblast-kolcovo-01306058"),
        "Краснообск": (
            "novosibirsk",
            "novosibirskaya-oblast-novosibirskiy-rayon-krasnoobsk-01332373",
        ),
        "Омск": ("omsk", ""),
        "Калачинск": ("omsk", "omskaya-oblast-kalachinsk"),
        "Екатеринбург": ("ekb", ""),
        "Верхняя Пышма": ("ekb", "sverdlovskaya-oblast-verhnyaya-pyshma"),
        "Березовский": ("ekb", "sverdlovskaya-oblast-berezovskiy"),
        "Первоуральск": ("ekb", "sverdlovskaya-oblast-pervouralsk"),
        "Санкт-Петербург": ("spb", ""),
        "Мурино": (
            "spb",
            "leningradskaya-oblast-vsevolozhskiy-rayon-murino-01100288",
        ),
        "Кудрово": (
            "spb",
            "leningradskaya-oblast-vsevolozhskiy-rayon-kudrovo-01100260",
        ),
        "Всеволожск": ("spb", "leningradskaya-oblast-vsevolozhsk"),
        "Гатчина": ("spb", "leningradskaya-oblast-gatchina"),
        "Москва": ("www", ""),
        "Люберцы": ("lyubertsy", "moskovskaya-oblast-lyubercy"),
        "Химки": ("khimki", "moskovskaya-oblast-himki"),
        "Красногорск": ("krasnogorsk", "moskovskaya-oblast-krasnogorsk"),
        "Троицк": ("www", "moskva-troick"),
        "Королёв": ("korolev", "moskovskaya-oblast-korolev"),
    })


class OfferCardExtractor:
    """Извлекает базовые поля объявлений со страницы выдачи ЦИАН."""

    OFFER_LINK_SELECTOR = 'a[href*="/rent/flat/"], a[href*="/sale/flat/"]'

    def __init__(self, timeout_ms: int) -> None:
        self.timeout_ms = timeout_ms

    def _find_card_text(self, link: Locator) -> str:
        card = link
        for _ in range(8):
            parent = card.locator("..")
            if parent.count() == 0:
                break
            text = parent.inner_text()
            if "₽" in text and "м²" in text:
                return text
            card = parent
        return ""

    def _parse_price(self, lines: list[str]) -> int | None:
        for line in lines:
            if "₽" in line and (
                "/мес" in line
                or "млн" in line
                or "тыс" in line
                or re.search(r"\d\s*₽", line)
            ):
                price_match = re.search(r"([\d\s]+)\s*₽", line)
                if price_match:
                    digits = re.sub(r"\D", "", price_match.group(1))
                    if digits:
                        return int(digits)
        return None

    def _parse_title_metrics(
        self, title_line: str
    ) -> tuple[int | None, float | None, int | None, int | None]:
        rooms: int | None = None
        if "студия" in title_line.lower():
            rooms = 0
        else:
            room_match = re.search(r"(\d+)-комн", title_line.lower())
            if room_match:
                rooms = int(room_match.group(1))

        area_match = re.search(r"([\d,]+)\s*м²", title_line)
        total_area = float(area_match.group(1).replace(",", ".")) if area_match else None

        floor_match = re.search(r"(\d+)/(\d+)\s*этаж", title_line)
        floor = int(floor_match.group(1)) if floor_match else None
        floors_count = int(floor_match.group(2)) if floor_match else None

        return rooms, total_area, floor, floors_count

    def _parse_address(self, lines: list[str], city_name: str) -> str:
        markers = (city_name, "ул.", "просп.", "р-н", "ш.")
        return next((line for line in lines if any(m in line for m in markers)), "")

    def _build_clean_url(self, deal: str, cian_id: str) -> str:
        deal_part = "rent" if deal == "rent_long" else "sale"
        return f"https://www.cian.ru/{deal_part}/flat/{cian_id}/"

    def _parse_single_link(
        self,
        link: Locator,
        current_date_str: str,
        city_name: str,
        deal: str,
        global_seen_ids: set[str],
    ) -> dict[str, Any] | None:
        url = link.get_attribute("href")
        if not url:
            return None

        id_match = re.search(r"/(?:rent|sale)/flat/(\d+)", url)
        if not id_match:
            return None

        cian_id = id_match.group(1)
        if cian_id in global_seen_ids:
            return None

        card_text = self._find_card_text(link)
        if not card_text:
            return None

        global_seen_ids.add(cian_id)
        lines = [line.strip() for line in card_text.split("\n") if line.strip()]

        price = self._parse_price(lines)
        title_line = next((line for line in lines if "м²" in line), "")
        rooms, total_area, floor, floors_count = self._parse_title_metrics(title_line)
        address_line = self._parse_address(lines, city_name)

        return {
            "parsing_date": current_date_str,
            "city": city_name,
            "deal_type": deal,
            "cian_id": cian_id,
            "price": price,
            "rooms": rooms,
            "total_area": total_area,
            "floor": floor,
            "floors_count": floors_count,
            "address": address_line,
            "url": self._build_clean_url(deal, cian_id),
        }

    def extract_from_page(
        self,
        page: Page,
        current_date_str: str,
        city_name: str,
        deal: str,
        global_seen_ids: set[str],
    ) -> list[dict[str, Any]]:
        try:
            page.wait_for_selector(
                self.OFFER_LINK_SELECTOR, timeout=self.timeout_ms
            )
        except Exception:
            return []

        results: list[dict[str, Any]] = []
        for link in page.locator(self.OFFER_LINK_SELECTOR).all():
            try:
                offer = self._parse_single_link(
                    link, current_date_str, city_name, deal, global_seen_ids
                )
                if offer:
                    results.append(offer)
            except Exception:
                continue

        return results


class CianCatalogScraper:
    """Сборщик базовых списков объявлений по городам и типам сделок."""

    def __init__(self, config: ScraperConfig | None = None) -> None:
        self.config = config or ScraperConfig()
        self.extractor = OfferCardExtractor(self.config.cards_selector_timeout_ms)
        os.makedirs(self.config.output_dir, exist_ok=True)

    def _get_deal_types(self, current_date_str: str, weekday: int) -> list[str]:
        deal_types = ["rent_long"]
        if weekday == self.config.sale_weekday:
            print(
                f"🔥 Сегодня день расширенного сбора ({current_date_str}). "
                f"Собираем: АРЕНДА + ПОКУПКА."
            )
            deal_types.append("sale")
        else:
            print(f"📅 Обычный день ({current_date_str}). Собираем только АРЕНДУ.")
        return deal_types

    def _build_start_url(self, deal: str, subdomain: str, city_slug: str) -> str:
        action_slug = "snyat-kvartiru" if deal == "rent_long" else "kupit-kvartiru"
        suffix = f"-{city_slug}" if city_slug else ""
        return f"https://{subdomain}.cian.ru/{action_slug}{suffix}/"

    def _build_page_url(self, current_url: str, target_page: int) -> str:
        parts = urlsplit(current_url)
        query_params = dict(parse_qsl(parts.query, keep_blank_values=True))
        query_params["p"] = str(target_page)
        new_query = urlencode(query_params)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))

    def _has_captcha(self, page: Page) -> bool:
        return page.locator('form[action*="captcha"], #captcha').count() > 0

    def _get_first_offer_href(self, page: Page) -> str | None:
        links = page.locator(OfferCardExtractor.OFFER_LINK_SELECTOR)
        if links.count() == 0:
            return None
        return links.first.get_attribute("href")

    def _go_to_next_page(self, page: Page, current_page_num: int) -> bool:
        next_page_num = current_page_num + 1
        first_href_before = self._get_first_offer_href(page)
        url_before = page.url

        # 1. Приоритет: клик по кнопке/ссылке пагинации на самой странице
        next_btn = page.locator(
            f'a[data-mark="PaginationNext"], a:has-text("Дальше"), '
            f'button:has-text("Дальше"), a[href*="p={next_page_num}"], '
            f'nav a:has-text("{next_page_num}")'
        ).first

        if next_btn.count() > 0:
            try:
                next_btn.scroll_into_view_if_needed()
                time.sleep(random.uniform(1.0, 1.8))
                next_btn.click()

                for _ in range(20):
                    time.sleep(0.5)
                    current_first_href = self._get_first_offer_href(page)
                    if (
                        current_first_href
                        and current_first_href != first_href_before
                    ) or page.url != url_before:
                        page.wait_for_selector(
                            OfferCardExtractor.OFFER_LINK_SELECTOR,
                            timeout=self.config.cards_selector_timeout_ms,
                        )
                        return True
            except Exception:
                pass

        # 2. Запасной вариант: переход по URL с параметром p=N
        target_url = self._build_page_url(url_before, next_page_num)
        try:
            time.sleep(random.uniform(1.0, 1.8))
            page.goto(
                target_url,
                wait_until="domcontentloaded",
                timeout=self.config.page_timeout_ms,
            )
            page.wait_for_selector(
                OfferCardExtractor.OFFER_LINK_SELECTOR,
                timeout=self.config.cards_selector_timeout_ms,
            )
            return self._get_first_offer_href(page) != first_href_before
        except Exception:
            return False


    def _save_city_offers(
        self, offers: list[dict[str, Any]], city_name: str, filename: str
    ) -> None:
        if not offers:
            return
        file_path = os.path.join(self.config.output_dir, filename)
        df = pd.DataFrame(offers)
        df.to_csv(file_path, index=False, encoding="utf-8-sig")
        print(
            f"💾 Город {city_name} сохранен: {len(offers)} уникальных квартир в {filename}"
        )

    def _scrape_city(
        self,
        page: Page,
        current_date_str: str,
        city_name: str,
        subdomain: str,
        city_slug: str,
        deal: str,
    ) -> None:
        print(f"\n📍 Город: {city_name} [{deal.upper()}]")
        filename = f"{current_date_str}_{city_name.lower()}_{deal}.csv"
        start_url = self._build_start_url(deal, subdomain, city_slug)

        try:
            page.goto(
                start_url,
                wait_until="domcontentloaded",
                timeout=self.config.page_timeout_ms,
            )
        except Exception as exc:
            print(f"  ❌ Ошибка открытия {start_url}: {exc}")
            return

        global_seen_ids: set[str] = set()
        city_offers: list[dict[str, Any]] = []
        consecutive_empty_pages = 0

        for page_num in range(1, self.config.max_pages + 1):
            offers = self.extractor.extract_from_page(
                page, current_date_str, city_name, deal, global_seen_ids
            )

            if not offers and self._has_captcha(page):
                print(
                    f"  ⚠️ Капча! Решите её в браузере "
                    f"(ждем {self.config.captcha_wait_sec} сек)..."
                )
                time.sleep(self.config.captcha_wait_sec)
                offers = self.extractor.extract_from_page(
                    page, current_date_str, city_name, deal, global_seen_ids
                )

            if offers:
                consecutive_empty_pages = 0
                city_offers.extend(offers)
                print(
                    f"  ↳ Стр. {page_num}: +{len(offers)} уникальных шт. "
                    f"(Всего по городу: {len(city_offers)})"
                )
            else:
                consecutive_empty_pages += 1
                print(f"  ↳ Стр. {page_num}: новых объявлений нет.")
                if consecutive_empty_pages >= 3:
                    print("  ℹ️ Несколько страниц подряд без новых объявлений — завершаем город.")
                    break

            if page_num < self.config.max_pages:
                if not self._go_to_next_page(page, page_num):
                    print("  ℹ️ Следующая страница недоступна или достигнут конец выдачи.")
                    break

        self._save_city_offers(city_offers, city_name, filename)
        time.sleep(
            random.uniform(
                self.config.min_city_delay_sec, self.config.max_city_delay_sec
            )
        )

    def run(self) -> None:
        now = datetime.now()
        current_date_str = now.strftime("%Y-%m-%d")
        deal_types = self._get_deal_types(current_date_str, now.weekday())

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                viewport={
                    "width": self.config.viewport_width,
                    "height": self.config.viewport_height,
                }
            )
            page = context.new_page()

            print("🌐 Инициализация браузера и прогрев сессии...")
            page.goto(
                "https://cian.ru",
                wait_until="domcontentloaded",
                timeout=self.config.warmup_timeout_ms,
            )
            time.sleep(3)

            for deal in deal_types:
                for city_name, (subdomain, city_slug) in self.config.locations.items():
                    self._scrape_city(
                        page, current_date_str, city_name, subdomain, city_slug, deal
                    )

            browser.close()

        print("\n🎉 Сбор базовых списков полностью завершен!")


def run_parsing() -> None:
    CianCatalogScraper().run()


if __name__ == "__main__":
    run_parsing()