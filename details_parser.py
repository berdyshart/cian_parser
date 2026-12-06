import glob
import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pandas as pd
from playwright.sync_api import Page, sync_playwright


@dataclass(frozen=True)
class ParserConfig:
    raw_dir: str = "cian_data_raw"
    full_dir: str = "cian_data_full"
    global_log_file: str = "processed_offers_log.csv"
    viewport_width: int = 1366
    viewport_height: int = 768
    goto_timeout_ms: int = 25000
    warmup_timeout_ms: int = 30000
    selector_timeout_ms: int = 8000
    captcha_wait_sec: int = 30
    batch_size: int = 10
    min_delay_sec: float = 2.5
    max_delay_sec: float = 4.5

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


class ProcessedOffersRegistry:
    """Общий лог всех объявлений, по которым уже проводился сбор деталей."""

    LOG_COLUMNS = ["cian_id", "deal_type", "city", "status", "source_file", "parsed_at"]

    def __init__(self, log_path: str) -> None:
        self.log_path = log_path
        self._pending_records: list[dict[str, str]] = []
        self._done_ids: set[str] = set()
        self._load_existing()

    def _load_existing(self) -> None:
        if not os.path.exists(self.log_path):
            return
        df_log = pd.read_csv(self.log_path, dtype={"cian_id": str})
        if df_log.empty or "cian_id" not in df_log.columns:
            return

        if "status" in df_log.columns:
            completed = df_log[df_log["status"].isin(["ok", "no_data"])]
            self._done_ids = set(completed["cian_id"].dropna().astype(str))
        else:
            self._done_ids = set(df_log["cian_id"].dropna().astype(str))

    def is_already_processed(self, cian_id: str) -> bool:
        return cian_id in self._done_ids

    def record(
        self,
        cian_id: str,
        status: str,
        source_file: str,
        deal_type: str = "",
        city: str = "",
        mark_as_done: bool = True,
    ) -> None:
        self._pending_records.append({
            "cian_id": cian_id,
            "deal_type": deal_type,
            "city": city,
            "status": status,
            "source_file": source_file,
            "parsed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        if mark_as_done:
            self._done_ids.add(cian_id)

    def flush(self) -> None:
        if not self._pending_records:
            return
        df_new = pd.DataFrame(self._pending_records, columns=self.LOG_COLUMNS)
        write_header = not os.path.exists(self.log_path)
        df_new.to_csv(
            self.log_path,
            mode="a",
            header=write_header,
            index=False,
            encoding="utf-8-sig",
        )
        self._pending_records.clear()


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
        return page.locator('form[action*="captcha"], #captcha').count() > 0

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
            try:
                page.wait_for_selector("h1", timeout=self.config.selector_timeout_ms)
            except Exception:
                return "CAPTCHA" if self._has_captcha(page) else details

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
    """Оркестратор дообогащения CSV-файлов с общим логом обработанных ID."""

    def __init__(self, config: ParserConfig | None = None) -> None:
        self.config = config or ParserConfig()
        self.offer_parser = CianOfferDetailsParser(self.config)
        os.makedirs(self.config.full_dir, exist_ok=True)
        log_path = os.path.join(self.config.full_dir, self.config.global_log_file)
        self.registry = ProcessedOffersRegistry(log_path)

    def _get_raw_files(self) -> list[str]:
        pattern = os.path.join(self.config.raw_dir, "*.csv")
        return sorted(glob.glob(pattern))

    def _append_batch(self, rows: list[dict[str, Any]], full_file_path: str) -> None:
        if rows:
            df_batch = pd.DataFrame(rows)
            write_header = not os.path.exists(full_file_path)
            df_batch.to_csv(
                full_file_path,
                mode="a",
                header=write_header,
                index=False,
                encoding="utf-8-sig",
            )
        self.registry.flush()

    def _handle_captcha(self, page: Page, url: str) -> dict[str, Any] | str | None:
        print(
            f"  ⚠️ Поймали капчу! Решите её в окне браузера "
            f"(ждем {self.config.captcha_wait_sec} сек)..."
        )
        time.sleep(self.config.captcha_wait_sec)
        retry_data = self.offer_parser.parse_offer(page, url)
        if retry_data == "CAPTCHA":
            print("  ❌ Капча не пройдена. Сохраняем прогресс и прерываемся.")
            return None
        return retry_data

    def _process_file(self, page: Page, raw_file_path: str) -> None:
        base_name = os.path.basename(raw_file_path)
        if base_name == self.config.global_log_file:
            return

        full_file_path = os.path.join(self.config.full_dir, base_name)
        df_raw = pd.read_csv(raw_file_path, dtype={"cian_id": str})
        if df_raw.empty or "url" not in df_raw.columns or "cian_id" not in df_raw.columns:
            return

        df_raw = df_raw.drop_duplicates(subset=["cian_id"]).reset_index(drop=True)
        pending_rows = [
            row for _, row in df_raw.iterrows()
            if not self.registry.is_already_processed(str(row["cian_id"]))
        ]

        print(
            f"\n📂 Файл: {base_name} "
            f"(Всего: {len(df_raw)}, уже в общем логе: {len(df_raw) - len(pending_rows)}, "
            f"к сбору: {len(pending_rows)})"
        )
        if not pending_rows:
            print("  ⏭️ Все объявления из файла уже собраны ранее, пропускаем.")
            return

        batch_rows: list[dict[str, Any]] = []
        total = len(pending_rows)
        stop_due_to_captcha = False

        for idx, row in enumerate(pending_rows, start=1):
            cian_id = str(row["cian_id"])
            url = str(row["url"])
            deal_type = str(row.get("deal_type", ""))
            city = str(row.get("city", ""))

            if not url.startswith("http"):
                self.registry.record(
                    cian_id=cian_id,
                    status="invalid_url",
                    source_file=base_name,
                    deal_type=deal_type,
                    city=city,
                )
                continue

            print(f"  [{idx}/{total}] Парсим ID {cian_id}...")
            extra_data = self.offer_parser.parse_offer(page, url)

            if extra_data == "CAPTCHA":
                resolved_data = self._handle_captcha(page, url)
                if resolved_data is None:
                    self.registry.record(
                        cian_id=cian_id,
                        status="captcha_skipped",
                        source_file=base_name,
                        deal_type=deal_type,
                        city=city,
                        mark_as_done=False,
                    )
                    stop_due_to_captcha = True
                    break
                extra_data = resolved_data

            full_row = row.to_dict()
            full_row.update(extra_data)
            batch_rows.append(full_row)

            has_details = any(v is not None for v in extra_data.values())
            self.registry.record(
                cian_id=cian_id,
                status="ok" if has_details else "no_data",
                source_file=base_name,
                deal_type=deal_type,
                city=city,
            )

            if len(batch_rows) >= self.config.batch_size:
                self._append_batch(batch_rows, full_file_path)
                batch_rows = []
                print(
                    f"    💾 Промежуточное сохранение ({self.config.batch_size} шт.) выполнено."
                )

            time.sleep(random.uniform(self.config.min_delay_sec, self.config.max_delay_sec))

        self._append_batch(batch_rows, full_file_path)

        if not stop_due_to_captcha:
            print(
                f"  ✅ Файл {base_name} обработан и сохранен в {self.config.full_dir}!"
            )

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
                }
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
                self._process_file(page, raw_file)

            browser.close()

        self.registry.flush()
        print("\n🎉 Глубокий сбор всех характеристик завершен!")


def run_details_enrichment() -> None:
    """Точка входа для обратной совместимости с main.py."""
    CianDetailsEnricher().run()


if __name__ == "__main__":
    run_details_enrichment()
