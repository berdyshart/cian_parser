import glob
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from playwright.sync_api import Page, sync_playwright


@dataclass(frozen=True)
class ParserConfig:
    raw_dir: str = "cian_data_raw"
    full_dir: str = "cian_data_full"
    viewport_width: int = 1366
    viewport_height: int = 768
    goto_timeout_ms: int = 25000
    warmup_timeout_ms: int = 30000
    selector_timeout_ms: int = 8000
    captcha_wait_sec: int = 60
    batch_size: int = 10
    min_delay_sec: float = 2.5
    max_delay_sec: float = 4.5
    locale: str = "ru-RU"


    field_mapping: dict[str, str] = field(default_factory=lambda: {
        "Общая площадь": "total_area_detail",
        "Жилая площадь": "living_area",
        "Площадь кухни": "kitchen_area",
        "Высота потолков": "ceiling_height",
        "Санузел": "bathroom",
        "Балкон/лоджия": "balcony",
        "Вид из окон": "window_view",
        "Ремонт": "renovation",
        "Тип дома": "house_type",
        "Тип перекрытий": "floor_type",
        "Год постройки": "build_year",
        "Строительная серия": "building_series",
        "Подъезды": "entrances",
        "Лифты": "elevators",
        "Парковка": "parking",
        "Отопление": "heating",
        "Аварийность": "is_emergency",
        "Газоснабжение": "gas",
        "Мусоропровод": "garbage_chute",
        "Оплата ЖКХ": "utilities",
        "Залог": "deposit",
        "Комиссия с арендатора": "commission_tenant",
        "Предоплата": "prepayment",
        "Срок аренды": "rent_term",
        "Условия проживания": "living_conditions",
        "Тип жилья": "housing_type",
        "Планировка": "layout",
        "Способ продажи": "sale_method",
        "Вид сделки": "transaction_type",
    })


class CianOfferDetailsParser:
    """Парсер детальных характеристик со страницы отдельного объявления ЦИАН."""

    def __init__(self, config: ParserConfig) -> None:
        self.config = config

    def _init_empty_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {
            "exact_address": None,
            "latitude": None,
            "longitude": None,
            "metro_stations": None,
            "description": None,
            "amenities": None,
            "all_raw_specs": None,
        }
        for col in self.config.field_mapping.values():
            details[col] = None
        return details


    def _has_captcha(self, page: Page) -> bool:
        try:
            url = page.url.lower()
            title = page.title().lower()
            if "cian-captcha" in url or "captcha" in url or "captcha" in title:
                return True

            if page.locator(
                    'iframe[src*="smartcaptcha"], iframe[src*="captcha"]').count() > 0:
                return True

            body_text = page.locator("body").inner_text().lower()
            markers = ("i'm not a robot", "press to continue", "smartcaptcha",
                       "не робот", "вы робот")
            return any(m in body_text for m in markers)
        except Exception:
            return False


    def _extract_coordinates(self, html: str) -> tuple[float | None, float | None]:
        lat_match = re.search(r'"lat"\s*:\s*(5\d\.\d+|4\d\.\d+|6\d\.\d+)', html)
        lng_match = re.search(r'"lng"\s*:\s*(\d{2,3}\.\d+)', html)
        if not (lat_match and lng_match):
            return None, None
        return float(lat_match.group(1)), float(lng_match.group(1))

    def _extract_address(self, page: Page) -> str | None:
        geo_el = page.locator('div[data-name="Geo"], address').first
        if geo_el.count() == 0:
            return None
        raw_geo = geo_el.inner_text().replace("На карте", "").strip()
        lines = [line.strip() for line in raw_geo.split("\n") if line.strip()]
        return ", ".join(lines) if lines else None

    def _extract_metro(self, page: Page) -> str | None:
        metro_els = page.locator(
            'li[data-name="UndergroundItem"], a[href*="/metro-"]'
        ).all()
        if not metro_els:
            return None
        metros = [m.inner_text().replace("\n", " ").strip() for m in metro_els]
        unique_metros = [m for m in dict.fromkeys(metros) if m]
        return " | ".join(unique_metros) if unique_metros else None

    def _extract_specs(self, page: Page, details: dict[str, Any]) -> None:
        raw_specs: dict[str, str] = {}
        fact_items = page.locator(
            'div[data-name="ObjectFactoidsItem"], div[data-name="OfferSummaryInfoItem"]'
        ).all()

        for item in fact_items:
            lines = [line.strip() for line in item.inner_text().split("\n") if line.strip()]
            if len(lines) >= 2:
                key, val = lines[0], lines[1]
                raw_specs[key] = val
                if key in self.config.field_mapping:
                    details[self.config.field_mapping[key]] = val

        if not raw_specs:
            spans = page.locator("span").all()
            texts = [s.inner_text().strip() for s in spans if s.inner_text().strip()]
            for i in range(len(texts) - 1):
                key, val = texts[i], texts[i + 1]
                if key in self.config.field_mapping:
                    raw_specs[key] = val
                    details[self.config.field_mapping[key]] = val

        if raw_specs:
            details["all_raw_specs"] = str(raw_specs)

    def _extract_amenities(self, page: Page) -> str | None:
        features_els = page.locator(
            'div[data-name="FeaturesItem"], li[data-name="FeatureItem"]'
        ).all()
        if not features_els:
            return None
        amenities = [f.inner_text().strip() for f in features_els if f.inner_text().strip()]
        unique_amenities = list(dict.fromkeys(amenities))
        return ", ".join(unique_amenities) if unique_amenities else None

    def _extract_description(self, page: Page) -> str | None:
        desc_el = page.locator('div[data-name="Description"]').first
        if desc_el.count() == 0:
            return None
        text = desc_el.inner_text().replace("\n", " ").strip()
        return text or None

    def parse_offer(self, page: Page, url: str) -> dict[str, Any] | str:
        details = self._init_empty_details()
        try:
            page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.config.goto_timeout_ms,
            )
            time.sleep(1.2)
            if self._has_captcha(page):
                return "CAPTCHA"

            try:
                page.wait_for_selector("h1",
                                       timeout=self.config.selector_timeout_ms)
            except Exception:
                return "CAPTCHA" if self._has_captcha(page) else details

            if self._has_captcha(page):
                return "CAPTCHA"

            html = page.content()

            lat, lng = self._extract_coordinates(html)
            details["latitude"] = lat
            details["longitude"] = lng
            details["exact_address"] = self._extract_address(page)
            details["metro_stations"] = self._extract_metro(page)
            self._extract_specs(page, details)
            details["amenities"] = self._extract_amenities(page)
            details["description"] = self._extract_description(page)
        except Exception as exc:
            print(f"    ⚠️ Ошибка при чтении карточки: {exc}")

        return details


class CianDetailsEnricher:
    """Оркестратор дообогащения CSV-файлов детальными данными объявлений."""

    def __init__(self, config: ParserConfig | None = None) -> None:
        self.config = config or ParserConfig()
        self.offer_parser = CianOfferDetailsParser(self.config)
        os.makedirs(self.config.full_dir, exist_ok=True)

    def _get_raw_files(self) -> list[str]:
        pattern = os.path.join(self.config.raw_dir, "*.csv")
        return sorted(glob.glob(pattern))

    def _load_processed_ids(self, full_file_path: str) -> set[str]:
        if not os.path.exists(full_file_path):
            return set()
        df_existing = pd.read_csv(full_file_path)
        if "cian_id" not in df_existing.columns:
            return set()
        return set(df_existing["cian_id"].astype(str))

    def _append_batch(self, rows: list[dict[str, Any]], full_file_path: str) -> None:
        if not rows:
            return
        df_batch = pd.DataFrame(rows)
        write_header = not os.path.exists(full_file_path)
        df_batch.to_csv(
            full_file_path,
            mode="a",
            header=write_header,
            index=False,
            encoding="utf-8-sig",
        )

    def _handle_captcha(self, page: Page, url: str) -> dict[str, Any] | None:
        print(
            f"  ⚠️ Поймали Yandex SmartCaptcha! Пройдите её в окне браузера "
            f"(ждем до {self.config.captcha_wait_sec} сек)..."
        )
        solved = False
        for _ in range(self.config.captcha_wait_sec):
            time.sleep(1)
            if not self.offer_parser._has_captcha(page) and page.locator("h1").count() > 0:
                print("  ✅ Капча пройдена! Продолжаем сбор...")
                solved = True
                break

        if not solved:
            print("  ❌ Время ожидания капчи истекло. Сохраняем прогресс и останавливаемся.")
            return None

        retry_data = self.offer_parser.parse_offer(page, url)
        return None if retry_data == "CAPTCHA" else retry_data


    def _is_empty_offer(self, details: dict[str, Any]) -> bool:
        return not any([
            details.get("exact_address"),
            details.get("all_raw_specs"),
            details.get("description"),
        ])


    def _process_file(self, page: Page, raw_file_path: str) -> bool:
        """Возвращает True, если файл обработан штатно, и False — если прерван из-за капчи."""
        base_name = os.path.basename(raw_file_path)
        full_file_path = os.path.join(self.config.full_dir, base_name)

        df_raw = pd.read_csv(raw_file_path)
        if df_raw.empty or "url" not in df_raw.columns or "cian_id" not in df_raw.columns:
            return True

        df_raw = df_raw.drop_duplicates(subset=["cian_id"]).reset_index(drop=True)
        processed_ids = self._load_processed_ids(full_file_path)

        print(
            f"\n📂 Файл: {base_name} "
            f"(Всего: {len(df_raw)}, уже скачано: {len(processed_ids)})"
        )

        batch_rows: list[dict[str, Any]] = []
        total = len(df_raw)
        interrupted_by_captcha = False

        for idx, row in df_raw.iterrows():
            cian_id = str(row["cian_id"])
            url = str(row["url"])
            if cian_id in processed_ids or not url.startswith("http"):
                continue

            print(f"  [{idx + 1}/{total}] Парсим ID {cian_id}...")
            extra_data = self.offer_parser.parse_offer(page, url)

            if extra_data == "CAPTCHA":
                resolved_data = self._handle_captcha(page, url)
                if resolved_data is None:
                    interrupted_by_captcha = True
                    break
                extra_data = resolved_data

            if self._is_empty_offer(extra_data):
                print(f"  ⚠️ Пустая карточка ID {cian_id} (объявление снято или скрыто). Пропускаем.")
                continue

            full_row = row.to_dict()
            full_row.update(extra_data)
            batch_rows.append(full_row)

            if len(batch_rows) >= self.config.batch_size:
                self._append_batch(batch_rows, full_file_path)
                batch_rows = []
                print(
                    f"    💾 Промежуточное сохранение ({self.config.batch_size} шт.) выполнено."
                )

            time.sleep(random.uniform(self.config.min_delay_sec, self.config.max_delay_sec))

        if batch_rows:
            self._append_batch(batch_rows, full_file_path)
            print(f"    💾 Сохранен остаток ({len(batch_rows)} шт.).")

        if not interrupted_by_captcha:
            print(
                f"  ✅ Файл {base_name} полностью обогащен и сохранен в {self.config.full_dir}!"
            )
        return not interrupted_by_captcha


    def run(self) -> None:
        raw_files = self._get_raw_files()
        if not raw_files:
            print(
                f"❌ В папке {self.config.raw_dir} нет файлов для обработки. "
                f"Сначала запустите main.py."
            )
            return

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                viewport={
                    "width": self.config.viewport_width,
                    "height": self.config.viewport_height,
                },
                locale=self.config.locale,
            )
            page = context.new_page()

            print("🌐 Открываем ЦИАН для прогрева сессии...")
            page.goto(
                "https://cian.ru",
                wait_until="domcontentloaded",
                timeout=self.config.warmup_timeout_ms,
            )
            time.sleep(3)

            for raw_file in raw_files:
                if not self._process_file(page, raw_file):
                    print("\n🛑 Сбор прерван из-за капчи. При следующем запуске скрипт продолжит с места остановки.")
                    break
            else:
                print("\n🎉 Глубокий сбор всех характеристик завершен!")

            browser.close()


def run_details_enrichment() -> None:
    """Точка входа для обратной совместимости с main.py."""
    CianDetailsEnricher().run()


if __name__ == "__main__":
    run_details_enrichment()