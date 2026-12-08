#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RCMT 신사 재고 현황 - 구글 이미지 기반 자동 수집 스크립트
- inventory.csv에서 신사/해운대 보유 재고가 있는 품번(SKU)을 추출합니다.
- 100% 구글 이미지 검색(Serper Google API 우선, 미설정 시 Google 이미지 직접 검색)으로
  첫 번째 상품 이미지를 수집해 images.json에 저장합니다.
- FORCE_REFETCH=true 설정 시 이미 수집된 품번도 구글 기준으로 재수집하여 덮어씁니다.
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

# 실행 옵션 (GitHub Actions workflow_dispatch 입력값 연동)
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "150"))
REQUEST_DELAY_SEC = float(os.environ.get("REQUEST_DELAY_SEC", "1.5"))
FORCE_REFETCH = os.environ.get("FORCE_REFETCH", "false").strip().lower() in ("true", "1", "yes", "y")
START_OFFSET = int(os.environ.get("START_OFFSET", "0"))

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
    "gstatic.com/images/branding",
    "google.com/images/branding",
)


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


def search_google_serper(query: str) -> str:
    """SERPER_API_KEY가 설정된 경우 Google Images 공식급 JSON API로 첫 이미지를 조회합니다."""
    api_key = os.environ.get("SERPER_API_KEY", "").strip()
    if not api_key:
        return ""
    url = "https://google.serper.dev/images"
    payload = json.dumps({"q": query, "gl": "kr", "hl": "ko", "num": 5}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "X-API-KEY": api_key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for item in data.get("images", [])[:5]:
            img_url = item.get("imageUrl") or item.get("thumbnailUrl") or ""
            if is_valid_image_url(img_url):
                return img_url
    except Exception as e:
        print(f"  [Google Serper API 오류] {query}: {e}", flush=True)
    return ""


def search_google_direct(query: str) -> str:
    """구글 이미지 검색 HTML에서 첫 번째 상품 이미지(원본 또는 tbn 썸네일)를 직접 추출합니다."""
    encoded = urllib.parse.quote_plus(query)
    endpoints = [
        (
            f"https://www.google.com/search?q={encoded}&tbm=isch&hl=ko&gl=kr",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        ),
        (
            f"https://www.google.com/search?q={encoded}&tbm=isch&udm=2&hl=ko&gl=kr",
            "Mozilla/5.0 (Linux; Android 11; Pixel 5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
        ),
    ]

    for url, ua in endpoints:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                "Cookie": "CONSENT=YES+cb.20210720-07-p0.ko+FX+410",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                html = resp.read().decode("utf-8", errors="ignore")

            # 1) 구글 이미지 페이지 내 원본 고화질 URL 패턴 추출 (["https://...", 높이, 너비])
            hi_res = re.findall(r'\["(https?://[^"\\]+?\.(?:jpg|jpeg|png|webp)[^"\\]*)",\s*\d+,\s*\d+\]', html, re.IGNORECASE)
            for cand in hi_res[:10]:
                cleaned = cand.replace("\\u003d", "=").replace("\\u0026", "&").replace("\\/", "/")
                if "encrypted-tbn0.gstatic.com" not in cleaned and is_valid_image_url(cleaned):
                    return cleaned

            # 2) 구글 이미지 썸네일 (encrypted-tbn0.gstatic.com) 추출
            thumbs = re.findall(r'https://encrypted-tbn0\.gstatic\.com/images\?q=tbn:[^"\'\s<>\\]+', html)
            for cand in thumbs[:10]:
                cleaned = cand.replace("&amp;", "&").replace("\\u003d", "=").replace("\\u0026", "&")
                if is_valid_image_url(cleaned):
                    return cleaned
        except Exception as e:
            print(f"  [Google 직접 검색 오류] {query}: {e}", flush=True)
    return ""


def fetch_google_first_image(sku: str, brand: str) -> str:
    """오직 구글 이미지 검색만 사용하여 품번(SKU) 기준 첫 번째 상품 이미지를 가져옵니다."""
    has_serper = bool(os.environ.get("SERPER_API_KEY", "").strip())

    # Serper API 키가 설정된 경우: 차단 없는 Google API만 사용 (직접 크롤링 429 방지)
    if has_serper:
        img = search_google_serper(sku)
        if img:
            return img
        if brand:
            img = search_google_serper(f"{brand} {sku}")
            if img:
                return img
        return ""

    # API 키 미설정 시: Google 직접 검색 시도
    img = search_google_direct(sku)
    if img:
        return img

    if brand:
        img = search_google_direct(f"{brand} {sku}")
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
        print("❌ inventory.csv 파일을 찾을 수 없습니다.", flush=True)
        return

    existing_images: dict[str, str] = {}
    if IMAGES_JSON_PATH.exists():
        try:
            existing_images = json.loads(IMAGES_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing_images = {}

    rows = read_csv_rows(csv_path)
    active_skus = extract_active_skus(rows)
    all_sorted_skus = sorted(active_skus.keys())

    if FORCE_REFETCH:
        target_pool = all_sorted_skus[START_OFFSET:]
        mode_text = f"🔄 전체 구글 재수집 모드 (시작 순번: {START_OFFSET})"
    else:
        target_pool = [sku for sku in all_sorted_skus if sku not in existing_images]
        mode_text = "➕ 신규 미수집 품번만 구글 수집 모드"

    has_serper = bool(os.environ.get("SERPER_API_KEY", "").strip())
    engine_text = "Google Serper API (차단 없음·고속)" if has_serper else "Google 이미지 직접 검색"
    delay_sec = 0.25 if has_serper else REQUEST_DELAY_SEC

    print(
        f"🔍 엔진: {engine_text} | {mode_text}\n"
        f"📦 활성 품번: {len(all_sorted_skus)}개 | "
        f"기존 저장: {len(existing_images)}개 | "
        f"이번 대상 풀: {len(target_pool)}개",
        flush=True,
    )

    if not target_pool:
        print("✅ 수집할 품번이 없습니다.", flush=True)
        return

    target_batch = target_pool[:MAX_NEW_PER_RUN]
    updated_count = 0

    for idx, sku in enumerate(target_batch, start=1):
        info = active_skus[sku]
        print(f"[{idx}/{len(target_batch)}] 구글 검색 중: {sku} ({info['brand']} / {info['name']})", flush=True)
        img_url = fetch_google_first_image(sku, info["brand"])
        if img_url:
            existing_images[sku] = img_url
            updated_count += 1
            print(f"  -> ✅ 구글 확보: {img_url[:85]}", flush=True)
        else:
            print("  -> ⚠️ 구글 이미지 미발견", flush=True)

        # 20건마다 중간 저장
        if idx % 20 == 0:
            save_images_json(existing_images)

        time.sleep(delay_sec)

    save_images_json(existing_images)
    print(f"🎉 완료! 이번에 {updated_count}개 구글 이미지 반영 (총 {len(existing_images)}개 저장됨)", flush=True)


if __name__ == "__main__":
    main()
