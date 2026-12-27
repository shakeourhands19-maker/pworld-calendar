"""P-WORLD の告知ポスターを収集し、日付別に保存して基本レイアウトを判定する。

2026-12 改訂:
- 告知画像の判定は、P-WORLD が画像に付けている alt の日付（例: "1204"）を第一にする。
  文字読み取り（OCR）はデザイン文字をほとんど読めないため、alt に日付がない画像の補助判定だけに使う。
- 画像は alt の日付のフォルダに保存する（実行日ではない）。掲載中の数日分をまとめて拾えるので、
  実行されなかった日のポスターも次の実行で取得できる。
- 一度判定した画像は site/pworld_seen.json に記録し、二重保存と再OCRを防ぐ。
- レイアウトは、グループ内のすべての画像と比べて最も近い距離で判定する（代表画像1枚だけと比べない）。
  距離が閾値以内のグループ同士も統合する。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlparse, parse_qs
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageEnhance, ImageFilter


# ============================================================
# 設定
# ============================================================

PAGE_URL = os.environ.get(
    "PWORLD_PAGE_URL",
    "https://www.p-world.co.jp/hokkaido/playland-happy-t.htm",
)

DATA_DIR = "data"
LAYOUT_DIR = os.path.join(DATA_DIR, "layouts")
LAYOUT_INDEX_PATH = os.path.join(DATA_DIR, "layout_index.json")
# data/ は Git 管理外なので、判定済みURLの記録は site/ に置く
SEEN_PATH = os.environ.get("PWORLD_SEEN_PATH", os.path.join("site", "pworld_seen.json"))

TESSERACT = "tesseract"

# alt に日付がない画像を OCR で採用するときのキーワード
KEYWORDS = ["開店", "OPEN", "時差開放"]
HARD_EXCLUDE_KEYWORDS = ["抽選入場のご案内"]

# alt の日付として受け付ける範囲（今日から何日前〜何日後まで）
DATE_WINDOW_PAST = 10
DATE_WINDOW_FUTURE = 10

LAYOUT_THRESHOLD = 14

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/154.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.google.com/",
}

JST = ZoneInfo("Asia/Tokyo")


# ============================================================
# 共通
# ============================================================

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def http_get(url, retries=3):
    last = None
    for attempt in range(retries):
        try:
            response = requests.get(url, headers=HEADERS, timeout=30)
            response.raise_for_status()
            return response
        except Exception as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


# ============================================================
# alt から日付を読む
# ============================================================

def parse_alt_date(alt, today):
    """alt が日付だけ（"1204" "12/4" "12月4日" "12/4(金)" など）なら date を返す。

    "12/1入替" のように日付以外の文字を含むものは告知ポスター扱いにしない。
    年は今日に近い方（年またぎ対応）を選ぶ。
    """
    if not alt:
        return None
    s = alt.strip().translate(str.maketrans("０１２３４５６７８９／", "0123456789/"))
    s = re.sub(r"[（(][月火水木金土日祝・]+[)）]$", "", s).strip()

    m = (
        re.fullmatch(r"(\d{1,2})(\d{2})", s)
        or re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})", s)
        or re.fullmatch(r"(\d{1,2})月(\d{1,2})日?", s)
    )
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))

    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            pass
    if not candidates:
        return None
    best = min(candidates, key=lambda d: abs((d - today).days))
    if -DATE_WINDOW_PAST <= (best - today).days <= DATE_WINDOW_FUTURE:
        return best
    return OUT_OF_RANGE


# alt は日付だが、今日から離れすぎている（古いポスターなど）
OUT_OF_RANGE = "out_of_range"

# 日付の後ろにこの言葉が付いた alt（"1217時差" "12/5開店"）は開店告知とみなす
OPENING_WORDS = ("時差", "開店", "開放", "解放", "OPEN")


def parse_alt_date_with_text(alt, today):
    """"12/1入替" "12.12時差" "122011時差"（12/20 11時）のような「日付＋文字」の alt を読む。

    (日付, 後ろの文字) を返す。該当しなければ (None, "")。
    """
    s = (alt or "").strip().translate(str.maketrans("０１２３４５６７８９／．", "0123456789/."))
    m = (
        re.match(r"(\d{1,2})[/.](\d{1,2})(?!\d)\s*(\D.*)$", s)
        or re.match(r"(\d{1,2})月(\d{1,2})日?(?!\d)\s*(\D.*)$", s)
        or re.match(r"(\d{2})(\d{2})(?:\d{2})?(?!\d)\s*(\D.*)$", s)
    )
    if not m:
        return None, ""
    found = parse_alt_date(f"{m.group(1)}/{m.group(2)}", today)
    if found is None or found == OUT_OF_RANGE:
        return None, ""
    return found, m.group(3)


def decode_page(content):
    """P-WORLD は EUC-JP。自動判定に任せると alt が文字化けすることがあるため順に試す。"""
    for encoding in ("utf-8", "euc_jp", "euc_jis_2004", "cp932"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            pass
    return content.decode("euc_jp", errors="replace")


# ============================================================
# 画像の一覧
# ============================================================

def find_warehouse_images(html, page_url):
    """ホールがアップロードした画像（img_warehouse）だけを出現順に返す。"""
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original")
        if not src:
            continue
        url = urljoin(page_url, src)
        if "img_warehouse" not in url or url in seen:
            continue
        seen.add(url)
        items.append({"url": url, "alt": (img.get("alt") or "").strip()})
    return items


def image_file_name(url, content):
    """URLの位置（basic/1/8）と更新番号（?1796296362）から、毎回同じになるファイル名を作る。"""
    parsed = urlparse(url)
    ext = os.path.splitext(parsed.path)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
        ext = ".jpg"
    parts = parsed.path.rstrip("/").split("/")
    slot = "-".join(p for p in parts[-2:] if p).replace(ext, "")
    slot = re.sub(r"[^0-9A-Za-z\-]", "", slot) or "img"
    version = re.sub(r"\D", "", parsed.query or "")
    if not version:
        version = hashlib.sha1(content).hexdigest()[:10]
    return f"pw{version}_{slot}{ext}"


def upload_time(url):
    """P-WORLDの画像URLの末尾（?1796296362）はアップロード時刻（UNIX秒）。読めなければ None。"""
    digits = re.sub(r"\D", "", urlparse(url).query or "")
    if len(digits) != 10:
        return None
    try:
        return datetime.fromtimestamp(int(digits), JST)
    except (OverflowError, OSError, ValueError):
        return None


def file_sha1(path):
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


# ============================================================
# OCR（alt に日付がない画像の補助判定）
# ============================================================

def run_ocr(image_path):
    texts, temp_files = [], []
    try:
        with Image.open(image_path) as source:
            image = source.convert("L")
        width, height = image.size
        image = image.resize((width * 3, height * 3), Image.Resampling.LANCZOS)
        variants = [
            ImageEnhance.Contrast(image).enhance(2.0).filter(ImageFilter.SHARPEN),
            image.point(lambda p: 255 if p > 180 else 0),
        ]
        base = os.path.splitext(image_path)[0]
        for i, variant in enumerate(variants):
            path = f"{base}_ocr{i}.png"
            variant.save(path)
            temp_files.append(path)
            result = subprocess.run(
                [TESSERACT, path, "stdout", "-l", "jpn+eng", "--psm", "6"],
                capture_output=True, text=True, encoding="utf-8",
                errors="ignore", timeout=30,
            )
            texts.append(result.stdout or "")
    except Exception as e:
        print(f"  OCRエラー: {e}")
    finally:
        for path in temp_files:
            if os.path.exists(path):
                os.remove(path)
    return re.sub(r"\s", "", "\n".join(texts)).lower()


# ============================================================
# レイアウト判定
# ============================================================

def trim_frame(image):
    """スクリーンショットの黒枠・白枠など、ほぼ単色の外周を切り落とす。"""
    gray = image.convert("L")
    w, h = gray.size
    pixels = gray.load()

    def flat_row(y):
        row = [pixels[x, y] for x in range(0, w, max(1, w // 60))]
        return max(row) - min(row) < 18

    def flat_col(x):
        col = [pixels[x, y] for y in range(0, h, max(1, h // 60))]
        return max(col) - min(col) < 18

    top, bottom, left, right = 0, h - 1, 0, w - 1
    while top < h // 4 and flat_row(top):
        top += 1
    while bottom > h * 3 // 4 and flat_row(bottom):
        bottom -= 1
    while left < w // 4 and flat_col(left):
        left += 1
    while right > w * 3 // 4 and flat_col(right):
        right -= 1
    return image.crop((left, top, right + 1, bottom + 1))


def create_layout_signature(image_path):
    """dHash（配置）70% + ぼかし縮小画像（全体の明暗）30% の署名。"""
    try:
        with Image.open(image_path) as source:
            image = trim_frame(source.convert("RGB")).convert("L")
        blurred = image.filter(ImageFilter.GaussianBlur(radius=2.0))
        hash_pixels = list(blurred.resize((17, 16), Image.Resampling.LANCZOS).tobytes())
        dhash = [
            1 if hash_pixels[y * 17 + x] > hash_pixels[y * 17 + x + 1] else 0
            for y in range(16) for x in range(16)
        ]
        pixels = list(blurred.resize((32, 32), Image.Resampling.LANCZOS).tobytes())
        average = sum(pixels) / len(pixels)
        gray = [(p - average) / 255.0 for p in pixels]
        return {"dhash": dhash, "gray": gray}
    except Exception as e:
        print(f"  レイアウト署名作成エラー: {image_path} / {e}")
        return None


def calculate_layout_distance(a, b):
    if not a or not b:
        return 999999
    hash_percent = sum(x != y for x, y in zip(a["dhash"], b["dhash"])) / len(a["dhash"]) * 100.0
    gray_percent = sum(abs(x - y) for x, y in zip(a["gray"], b["gray"])) / len(a["gray"]) * 100.0
    return hash_percent * 0.7 + gray_percent * 0.3


def image_path_for(entry):
    if not isinstance(entry, dict):
        candidate = os.path.join(DATA_DIR, str(entry))
        return candidate if os.path.isfile(candidate) else None
    for candidate in (
        os.path.join(DATA_DIR, entry.get("date", ""), entry.get("filename", "")),
        os.path.join(DATA_DIR, entry.get("filename", "")),
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def layout_number(layout_id):
    m = re.search(r"(\d+)", layout_id)
    return int(m.group(1)) if m else 0


def classify_layouts(new_images):
    """new_images: [(date_str, filename)] をレイアウトに登録し、近いグループ同士を統合する。"""
    layout_data = load_json(LAYOUT_INDEX_PATH, {})
    signature_cache = {}

    def signature_of(entry):
        key = json.dumps(entry, sort_keys=True, ensure_ascii=False)
        if key not in signature_cache:
            path = image_path_for(entry)
            signature_cache[key] = create_layout_signature(path) if path else None
        return signature_cache[key]

    groups = []
    for layout_id, info in layout_data.items():
        images = [x for x in info.get("images", []) if x]
        if images:
            groups.append({"id": layout_id, "images": images})

    def group_distance(signature, group):
        best = None
        for entry in group["images"]:
            other = signature_of(entry)
            if other is None:
                continue
            d = calculate_layout_distance(signature, other)
            if best is None or d < best:
                best = d
        return best

    # ---- 新しい画像を登録 ----
    registered = {
        (x.get("date"), x.get("filename"))
        for g in groups for x in g["images"] if isinstance(x, dict)
    }
    max_number = max([layout_number(g["id"]) for g in groups] or [0])

    for date_str, filename in new_images:
        if (date_str, filename) in registered:
            continue
        entry = {"date": date_str, "filename": filename}
        signature = signature_of(entry)
        if signature is None:
            continue
        scored = [(group_distance(signature, g), g) for g in groups]
        scored = [(d, g) for d, g in scored if d is not None]
        scored.sort(key=lambda x: x[0])
        if scored and scored[0][0] <= LAYOUT_THRESHOLD:
            distance, group = scored[0]
            group["images"].append(entry)
            print(f"既存レイアウト: {date_str}/{filename} → {group['id']} (距離 {distance:.1f})")
        else:
            max_number += 1
            group = {"id": f"layout_{max_number:03d}", "images": [entry]}
            groups.append(group)
            near = ", ".join(f"{g['id']}:{d:.1f}" for d, g in scored[:3])
            print(f"新規レイアウト: {date_str}/{filename} → {group['id']}（近い順 {near or 'なし'}）")
        registered.add((date_str, filename))

    # ---- 近いグループ同士を統合（番号の小さい方に寄せる） ----
    groups.sort(key=lambda g: layout_number(g["id"]))
    merged = True
    while merged:
        merged = False
        for i, a in enumerate(groups):
            for b in groups[i + 1:]:
                best = None
                for entry in b["images"]:
                    signature = signature_of(entry)
                    if signature is None:
                        continue
                    d = group_distance(signature, a)
                    if d is not None and (best is None or d < best):
                        best = d
                if best is not None and best <= LAYOUT_THRESHOLD:
                    for entry in b["images"]:
                        if entry not in a["images"]:
                            a["images"].append(entry)
                    groups.remove(b)
                    stale = os.path.join(LAYOUT_DIR, b["id"] + ".jpg")
                    if os.path.exists(stale):
                        os.remove(stale)
                    print(f"レイアウト統合: {b['id']} → {a['id']} (距離 {best:.1f})")
                    merged = True
                    break
            if merged:
                break

    # ---- 保存（各グループの画像は日付順。代表画像も用意） ----
    os.makedirs(LAYOUT_DIR, exist_ok=True)
    output = {}
    for group in groups:
        group["images"].sort(
            key=lambda x: (x.get("date", ""), x.get("filename", "")) if isinstance(x, dict) else ("", str(x))
        )
        output[group["id"]] = {"images": group["images"]}
        representative = os.path.join(LAYOUT_DIR, group["id"] + ".jpg")
        if not os.path.exists(representative):
            for entry in group["images"]:
                path = image_path_for(entry)
                if path:
                    shutil.copy2(path, representative)
                    break
    save_json(LAYOUT_INDEX_PATH, output)
    print(f"レイアウト数: {len(output)}")


# ============================================================
# メイン
# ============================================================

# ============================================================
# 景品・取材などの告知画像
# ============================================================

EVENT_PATH = os.environ.get("PWORLD_EVENT_PATH", os.path.join("site", "events_auto.json"))
EVENT_IMAGE_DIR = os.environ.get("PWORLD_EVENT_IMAGE_DIR", os.path.join("site", "event_images"))
EVENT_MAX_AGE = 14

# ずっと掲載されている案内など、景品・取材ではない画像
EVENT_IGNORE_ALTS = ("マップ", "求人", "抽選", "最大", "最下部", "サイトセブン", "来店ポイント", "延長", "周年")
PRIZE_WORDS = ("賞品", "景品", "入荷")
MEDIA_WORDS = ("取材", "来店イベント", "収録")

# (alt・OCRに出る言葉, 表示名, みんレポの機種名と照合する正規表現)
EVENT_MACHINES = [
    (("沖ドキ", "オキドキ"), "沖ドキ", "沖ドキ"),
    (("カバネリ", "カバ"), "カバネリ", "カバネリ"),
    (("東京喰種", "グール"), "東京喰種", "東京喰種"),
    (("サンブレイク", "sunbreak", "モンハンライズ"), "サンブレイク", "サンブレイク"),
    (("戦国乙女", "乙女5"), "戦国乙女5", "戦国乙女"),
    (("バジリスク", "バジ"), "バジリスクIV", "甲賀忍法帖[~〜～]?IV"),
    (("sao", "ソードアート"), "SAOII", "オンラインII"),
    (("北斗",), "北斗", "北斗"),
    (("ジャグラー",), "ジャグラー", "ジャグラー"),
    (("ハナハナ",), "ハナハナ", "ハナハナ"),
]


def event_machine(text):
    """文字の中から機種を1つに決められるときだけ (表示名, 正規表現) を返す。"""
    s = (text or "").lower()
    hits = [(label, match) for words, label, match in EVENT_MACHINES if any(w in s for w in words)]
    return hits[0] if len(hits) == 1 else (None, None)


def event_date(alt, today):
    """alt から日付を読む。"1225-1231" のような期間は初日とする。"""
    found = parse_alt_date(alt, today)
    if found is None:
        found = parse_alt_date_with_text(alt, today)[0]
    if found is None:
        m = re.match(r"(\d{4})\s*[-~〜～]\s*\d{4}$", alt or "")
        found = parse_alt_date(m.group(1), today) if m else None
    return None if found == OUT_OF_RANGE else found


def is_event_candidate(alt, record, extra_poster, uploaded, now):
    """景品・取材・新台の告知かもしれない画像か。開店告知として採用した1枚目は含めない。"""
    if any(w in alt for w in EVENT_IGNORE_ALTS) or alt == "時差開放":
        return False
    if not uploaded or (now - uploaded).days > EVENT_MAX_AGE:
        return False
    if record.get("saved"):
        return extra_poster
    return not record.get("decision", "").startswith(("除外", "保留"))


def collect_event_images(items, seen, adopted, now):
    """景品・取材の可能性がある画像を開店告知とは別に保存する。

    日付・機種・「賞品入荷」の文字がすべて読めたときだけ自動で登録し、
    それ以外は「要確認」として残す。人が確認した内容は site/events.json に書く。
    """
    events = load_json(EVENT_PATH, {"days": {}, "review": []})
    known = {r["sha1"] for r in events["review"]}
    first = {}
    for date_str, filename in adopted:
        first.setdefault(date_str, filename)
    extra = {f"{d}/{f}" for d, f in adopted if first[d] != f}

    for item in items:
        url, alt = item["url"], item["alt"]
        record = seen.get(url)
        if not record or record.get("event_checked"):
            continue
        uploaded = upload_time(url)
        if not is_event_candidate(alt, record, record.get("saved") in extra, uploaded, now):
            record["event_checked"] = True
            continue
        try:
            content = http_get(url).content
        except Exception as e:
            print(f"- 景品・取材画像の取得失敗: {url} / {e}")
            continue  # 次回もう一度試す
        record["event_checked"] = True
        digest = hashlib.sha1(content).hexdigest()
        if digest in known:
            continue
        known.add(digest)

        os.makedirs(EVENT_IMAGE_DIR, exist_ok=True)
        filename = image_file_name(url, content)
        path = os.path.join(EVENT_IMAGE_DIR, filename)
        with open(path, "wb") as f:
            f.write(content)

        text = run_ocr(path)
        day = event_date(alt, now.date())
        label, match = event_machine(alt)
        if not label:
            label, match = event_machine(text)
        joined = alt + text
        kind = "取材" if any(w in joined for w in MEDIA_WORDS) else "景品" if any(w in joined for w in PRIZE_WORDS) else None

        status = "要確認"
        if day and label and kind == "景品":
            status = "自動登録"
            prizes = events["days"].setdefault(day.isoformat(), {}).setdefault("prizes", [])
            if not any(p["match"] == match for p in prizes):
                prizes.append({"label": label, "match": match})
        events["review"].append({
            "url": f"event_images/{filename}", "alt": alt, "sha1": digest, "status": status,
            "date": day.isoformat() if day else None,
            "uploaded": uploaded.strftime("%Y-%m-%d"),
            "guess": "・".join(x for x in (label, kind) if x) or None,
        })
        print(f"- 景品・取材の候補（{status}）: alt「{alt}」 {day or '日付不明'} {label or '機種不明'} {kind or '種類不明'}")

    save_json(EVENT_PATH, events)


def main():
    now = datetime.now(JST)
    today = now.date()
    print(f"実行時刻: {now:%Y-%m-%d %H:%M} (JST)")

    os.makedirs(DATA_DIR, exist_ok=True)
    seen = load_json(SEEN_PATH, {})

    try:
        response = http_get(PAGE_URL)
    except Exception as e:
        print(f"ページ取得失敗: {e}")
        raise SystemExit(1)

    items = find_warehouse_images(decode_page(response.content), PAGE_URL)
    print(f"ホールの掲載画像: {len(items)}枚")

    adopted = []  # (date_str, filename)
    tmp_dir = "downloaded_images"
    os.makedirs(tmp_dir, exist_ok=True)

    for item in items:
        url, alt = item["url"], item["alt"]
        poster_date = parse_alt_date(alt, today)
        text_date, alt_text = (None, "") if poster_date else parse_alt_date_with_text(alt, today)
        record = seen.get(url)

        # 判定済みの画像は、日付付きでまだファイルが無い場合だけ取り直す
        # （alt が書き換えられていたら判定し直す）
        if record and record.get("alt") == alt:
            saved = record.get("saved")
            if not saved or os.path.isfile(os.path.join(DATA_DIR, saved)):
                print(f"- 判定済み: alt「{alt}」 {record.get('decision')}")
                continue

        try:
            content = http_get(url).content
        except Exception as e:
            print(f"- ダウンロード失敗: alt「{alt}」 {url} / {e}")
            continue

        filename = image_file_name(url, content)
        temp_path = os.path.join(tmp_dir, filename)
        with open(temp_path, "wb") as f:
            f.write(content)

        decision, target_date = None, None
        uploaded = upload_time(url)
        if poster_date == OUT_OF_RANGE:
            decision = "対象外（alt日付が今日から離れている）"
        elif poster_date and uploaded and uploaded.date() > poster_date:
            # ホールが画像だけ差し替えて alt を前のまま残すことがある（2026-12-04 に発生）。
            # その日を過ぎてから上げた画像がその日のポスターであるはずはないので採用しない。
            decision = f"保留（alt「{alt}」より後の {uploaded:%m/%d %H:%M} に掲載。altが古いまま画像だけ差し替えられた可能性）"
        elif poster_date:
            decision, target_date = "採用（alt日付）", poster_date
        elif text_date and uploaded and uploaded.date() > text_date:
            decision = f"保留（alt「{alt}」より後の {uploaded:%m/%d %H:%M} に掲載）"
        elif text_date and any(w in alt_text.upper() for w in OPENING_WORDS):
            decision, target_date = "採用（alt日付＋開店・時差）", text_date
        elif text_date and "入替" not in alt_text:
            # "1206沖ドキ" などは賞品入荷・取材の画像
            decision = "対象外（日付付きだが開店告知ではない）"
        else:
            text = run_ocr(temp_path)
            if any(k.lower() in text for k in (x.lower() for x in HARD_EXCLUDE_KEYWORDS)):
                decision = "除外（抽選案内）"
            elif any(k.lower() in text for k in KEYWORDS):
                if text_date:
                    decision, target_date = "採用（alt日付＋OCR）", text_date
                else:
                    # いつのポスターか分からないまま実行日で登録すると日付を間違える
                    decision = "要確認（開店の文字はあるが alt に日付なし）"
            else:
                decision = "対象外"

        saved = None
        if target_date:
            date_str = target_date.isoformat()
            date_dir = os.path.join(DATA_DIR, date_str)
            os.makedirs(date_dir, exist_ok=True)
            digest = hashlib.sha1(content).hexdigest()
            duplicate = next(
                (n for n in sorted(os.listdir(date_dir))
                 if os.path.isfile(os.path.join(date_dir, n)) and file_sha1(os.path.join(date_dir, n)) == digest),
                None,
            )
            if duplicate:
                decision += f"・同じ画像あり（{duplicate}）"
                saved = f"{date_str}/{duplicate}"
            else:
                shutil.copy2(temp_path, os.path.join(date_dir, filename))
                saved = f"{date_str}/{filename}"
                adopted.append((date_str, filename))
        print(f"- {decision}: alt「{alt}」 → {saved or '-'}")

        seen[url] = {
            "alt": alt,
            "decision": decision,
            "saved": saved,
            "checked": now.strftime("%Y-%m-%d %H:%M"),
        }

    print()
    print("景品・取材の画像")
    try:
        collect_event_images(items, seen, adopted, now)
    except Exception as e:
        # 開店告知の保存は、こちらの失敗に巻き込まない
        print(f"景品・取材の画像の処理に失敗: {e}")

    save_json(SEEN_PATH, seen)

    print()
    print(f"今回保存した告知画像: {len(adopted)}枚")
    for date_str, filename in adopted:
        print(f"  {date_str}/{filename}")

    print()
    print("基本レイアウト判定")
    classify_layouts(adopted)
    print("完了しました")


if __name__ == "__main__":
    main()
