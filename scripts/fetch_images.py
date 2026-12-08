#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RCMT 신사 재고 현황 - 상품 이미지 자동 수집 스크립트
- inventory.csv에서 신사/해운대 보유 재고가 있는 품번(SKU)을 추출합니다.
- 기존 images.json에 이미 수집된 품번은 건너뛰어(증분 수집) 빠르게 실행됩니다.
- Bing 이미지 검색(1차) 및 DuckDuckGo 이미지 검색(2차)을 통해 첫 번째 상품 이미지 URL을 수집합니다.
"""

import csv
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
INVENTORY_CANDIDATES = ["inventory.csv", "Inventory.csv"]
IMAGES_JSON_PATH = ROOT_DIR / "images.json"

# 한 번의 GitHub Actions 실행에서 새로 수집할 최대 품번 수 (타임아웃 및 차단 방지)
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "120"))
REQUEST_DELAY_SEC = float(os.environ.get("REQUEST_DELAY_SEC", "1.0"))

# 상품 이미지로 부적합한 도메인/확장자 필터
BLOCKED_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "facebook.com",
    "instagram.com",
    "pinterest.com",
    "wikimedia.org",
    "wikipedia.org",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}


def clean_val(v: str) -> str:
    s = str(v or "").strip()
    return "" if s == "-" else s


def restore_corrupted_sku(sku: str) -> str:
    """지수형 표기로 깨진 브룩스 품번 등을 원본 형태로 복원합니다."""
    if not sku:
        return ""
    s = str(sku).strip().upper()

    m_sci = re.match(r"^(\d+)\.?(\d*)E\+?(\d+)$", s, re.IGNORECASE)
    if m_sci:
        digits = m_sci.group(1) + m_sci.group(2)
        exp = int(m_sci.group(3)) - len(m_sci.group(2))
        if len(digits) >= 7:
            return f"{digits[:6]}{digits[6:7]}E{str(exp).zfill(3)}"

    m_short = re.match(r"^(\d{6})([124]E)(\d{1,2})$", s, re.IGNORECASE)
    if m_short:
        return f"{m_short.group(1)}{m_short.group(2)}{m_short.group(3).zfill(3)}"

    return s


def format_sku(raw_sku: str) -> str:
    """HTML의 formatSku()와 동일한 규칙으로 품번을 정규화합니다."""
    trimmed = restore_corrupted_sku(clean_val(raw_sku))
    if not trimmed:
        return ""
    if "-" in trimmed:
        return trimmed
    if re.match(r"^[A-Z0-9]{6}[0-9]{3}$", trimmed):
        return f"{trimmed[:6]}-{trimmed[6:]}"
    return trimmed


def extract_brand(sub_cat: str) -> str:
    if not sub_cat:
        return ""
    m = re.search(r"\(([^)]+)\)", sub_cat)
    if m:
        return m.group(1).strip()
    return re.sub(r"신발|의류|용품|잡화|[()]", "", sub_cat).strip()


def find_inventory_csv() -> Path | None:
    for name in INVENTORY_CANDIDATES:
        p = ROOT_DIR / name
        if p.exists():
            return p
    return None


def read_csv_rows(csv_path: Path) -> list[dict]:
    """UTF-8(BOM 포함) 및 EUC-KR/CP949 인코딩을 자동 감지해 CSV를 읽습니다."""
    raw_bytes = csv_path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("utf-8", errors="ignore")

    lines = text.splitlines()
    reader = list(csv.reader(lines))
    if not reader:
        return []

    # 헤더 행 탐색 (HTML의 parseExcelUniversal과 동일 로직)
    header_idx = 0
    for i, row in enumerate(reader[:30]):
        joined = " ".join(str(c).lower() for c in row)
        score = sum(
            1
            for kw in ("품번", "sku", "품명", "상품명", "성별", "카테고리", "브랜드", "규격")
            if kw in joined
        )
        if score >= 2:
            header_idx = i
            break

    headers = [clean_val(h) for h in reader[header_idx]]
    rows = []
    for row in reader[header_idx + 1 :]:
        if not row:
            continue
        row_text = " ".join(row).upper()
        if "TOTAL" in row_text or "합계" in row_text:
            continue
        obj = {}
        for idx, h in enumerate(headers):
            if h:
                obj[h] = row[idx] if idx < len(row) else ""
        if obj:
            rows.append(obj)
    return rows


def extract_active_skus(rows: list[dict]) -> dict[str, dict]:
    """신사/해운대 재고가 1개 이상 있는 고유 품번(SKU) 정보를 추출합니다."""
    if not rows:
        return {}
    keys = list(rows[0].keys())

    sku_key = (
        next((k for k in keys if k == "품번"), None)
        or next((k for k in keys if "품번" in k or "sku" in k.lower()), None)
        or keys[0]
    )
    name_key = (
        next((k for k in keys if k == "품명"), None)
        or next((k for k in keys if "품명" in k or "상품명" in k), "")
    )
    sub_cat_key = next(
        (k for k in keys if "품목소분류" in k or "소분류" in k or "브랜드" in k), ""
    )
    stock_key = (
        next((k for k in keys if "신사동" in k or "매장(신사동)" in k), None)
        or next((k for k in keys if "신사" in k and "매장" in k), None)
        or next((k for k in keys if "매장" in k), "")
    )
    busan_key = (
        next((k for k in keys if "부산" in k and "매장" in k), None)
        or next((k for k in keys if "해운대" in k and "매장" in k), None)
        or next((k for k in keys if "부산" in k and "대기" not in k), "")
    )
    img_key = next((k for k in keys if "이미지" in k or "image" in k.lower()), "")

    sku_info: dict[str, dict] = {}
    for row in rows:
        sku = format_sku(row.get(sku_key, ""))
        if not sku:
            continue
        try:
            sinsa = int(clean_val(row.get(stock_key, "0")).replace(",", "") or 0)
        except ValueError:
            sinsa = 0
        try:
            busan = int(clean_val(row.get(busan_key, "0")).replace(",", "") or 0)
        except ValueError:
            busan = 0

        if sku not in sku_info:
            sku_info[sku] = {
                "sku": sku,
                "name": clean_val(row.get(name_key, "")),
                "brand": extract_brand(clean_val(row.get(sub_cat_key, ""))),
                "csv_img": clean_val(row.get(img_key, "")) if img_key else "",
                "total_stock": 0,
            }
        sku_info[sku]["total_stock"] += sinsa + busan
        if img_key and not sku_info[sku]["csv_img"]:
            sku_info[sku]["csv_img"] = clean_val(row.get(img_key, ""))

    # 신사 또는 해운대 실재고가 1개 이상 있고, CSV에 이미 이미지가 없는 품목만 반환
    return {
        sku: info
        for sku, info in sku_info.items()
        if info["total_stock"] > 0 and not info["csv_img"]
    }


def is_valid_image_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    lower = url.lower()
    if any(dom in lower for dom in BLOCKED_DOMAINS):
        return False
    if lower.endswith((".svg", ".gif", ".ico")):
        return False
    return True


def search_image_bing(query: str) -> str:
    """Bing 이미지 검색 결과에서 첫 번째 유효한 이미지 URL(murl)을 추출합니다."""
    encoded = urllib.parse.quote_plus(query)
    url = f"https://www.bing.com/images/search?q={encoded}&form=HDRSC2&first=1"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        # Bing 이미지 카드의 원본 URL(murl) 정규식 추출
        candidates = re.findall(r'murl&quot;:&quot;(https?://[^&]+?)&quot;', html)
        if not candidates:
            candidates = re.findall(r'"murl":"(https?://[^"]+)"', html)
        for cand in candidates[:10]:
            cleaned = urllib.parse.unquote(cand).replace("\\/", "/")
            if is_valid_image_url(cleaned):
                return cleaned
    except Exception as e:
        print(f"  [Bing 오류] {query}: {e}")
    return ""


def search_image_ddg(query: str) -> str:
    """duckduckgo_search 패키지가 설치된 경우 폴백 검색을 수행합니다."""
    try:
        from duckduckgo_search import DDGS  # type: ignore

        with DDGS() as ddgs:
            results = ddgs.images(query, max_results=5)
            for r in results:
                img_url = r.get("image") or r.get("thumbnail") or ""
                if is_valid_image_url(img_url):
                    return img_url
    except Exception:
        pass
    return ""


def fetch_first_image(sku: str, brand: str, name: str) -> str:
    # 1차: 품번(SKU) 단독 검색 (나이키/아디다스/살로몬 등은 품번 단독이 가장 정확)
    img = search_image_bing(sku)
    if img:
        return img

    # 2차: 브랜드 + 품번 검색
    if brand:
        img = search_image_bing(f"{brand} {sku}")
        if img:
            return img

    # 3차: DuckDuckGo 폴백
    img = search_image_ddg(sku)
    if img:
        return img

    return ""


def save_images_json(images_map: dict[str, str]) -> None:
    sorted_map = dict(sorted(images_map.items()))
    IMAGES_JSON_PATH.write_text(
        json.dumps(sorted_map, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main() -> None:
    csv_path = find_inventory_csv()
    if not csv_path:
        print("❌ inventory.csv 파일을 찾을 수 없습니다.")
        return

    existing_images: dict[str, str] = {}
    if IMAGES_JSON_PATH.exists():
        try:
            existing_images = json.loads(IMAGES_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing_images = {}

    rows = read_csv_rows(csv_path)
    active_skus = extract_active_skus(rows)
    missing_skus = [sku for sku in sorted(active_skus.keys()) if sku not in existing_images]

    print(
        f"📦 활성 품번: {len(active_skus)}개 | "
        f"기존 수집 완료: {len(existing_images)}개 | "
        f"신규 수집 대상: {len(missing_skus)}개"
    )

    if not missing_skus:
        print("✅ 모든 품번의 이미지가 이미 수집되어 있습니다.")
        return

    target_batch = missing_skus[:MAX_NEW_PER_RUN]
    found_count = 0

    for idx, sku in enumerate(target_batch, start=1):
        info = active_skus[sku]
        print(f"[{idx}/{len(target_batch)}] 검색 중: {sku} ({info['brand']} / {info['name']})")
        img_url = fetch_first_image(sku, info["brand"], info["name"])
        if img_url:
            existing_images[sku] = img_url
            found_count += 1
            print(f"  -> ✅ 확보: {img_url[:80]}")
        else:
            # 검색 실패 시 빈 문자열로 기록하지 않아 다음 실행 때 재시도 가능
            print("  -> ⚠️ 이미지 미발견")

        # 20건마다 중간 저장
        if idx % 20 == 0:
            save_images_json(existing_images)

        time.sleep(REQUEST_DELAY_SEC)

    save_images_json(existing_images)
    print(f"🎉 완료! 이번에 {found_count}개 이미지 추가 (총 {len(existing_images)}개 저장됨)")


if __name__ == "__main__":
    main()
