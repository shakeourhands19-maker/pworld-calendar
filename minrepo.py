import os
import re
import json
import time
from urllib.parse import quote_plus
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


# ============================================================
# 設定
# ============================================================

TAG_URL = (
    "https://min-repo.com/tag/"
    "%E3%83%97%E3%83%AC%E3%82%A4%E3%83%A9%E3%83%B3%E3%83%89"
    "%E3%83%8F%E3%83%83%E3%83%94%E3%83%BC"
    "%E6%89%8B%E7%A8%B2%E5%89%8D%E7%94%B0%E5%BA%97/"
)

STORE_NAME = "プレイランドハッピー手稲前田店"

DATA_DIR = "minrepo_data"
EXCLUDED_FILE = "excluded_urls.json"

# 0 = 全履歴
MAX_NEW_DAYS = 3

# 10/3の誤取得を修復するため、確認済みURLから再取得
FORCE_REPORTS = {"2026-10-03": "https://min-repo.com/3389466/"}

# 島図の全台一覧。改装（2026/11/27）で台番号が変わったため、それ以降だけ集める
ALL_START_DATE = "2026-11-27"
ALL_MIN_COUNT = 300
# 1回の実行で補う日数（相手のサイトに負担をかけないよう分けて取る）
MAX_FILL_DAYS = 8

# 設定推測に使う BB・RB の回数を集める機種（site/index.html の SM_SPEC と対応）
BONUS_MACHINES = ("ジャグラー", "ニューキングハナハナ")
# 回数の数え方をデータランプと照合するまで、集めるだけにする機種（画面では使わない）
CHECK_MACHINES = ("スマスロ北斗の拳", "東京喰種", "海門決戦")
CHECK_EXCLUDE = ("転生の章",)
CHECK_START_DATE = "2026-12-26"
# 1回の実行で開く機種別ページの上限（9ページ目前後で空のページが返るようになる）
MAX_BONUS_PAGES = 8

# 待機時間
PAGE_WAIT = 5
REPORT_WAIT = 5


# ============================================================
# ヘッダー
# ============================================================

MACHINE_HEADER = [
    "機種",
    "平均差枚",
    "平均G数",
    "勝率",
    "出率",
]

NUMBER_HEADER = [
    "機種",
    "台番",
    "差枚",
    "G数",
    "出率",
]

TAIL_HEADER = [
    "末尾",
    "平均差枚",
    "平均G数",
    "勝率",
    "出率",
]


# ============================================================
# 共通
# ============================================================

def get_row_values(row):
    return [
        cell.get_text(" ", strip=True)
        for cell in row.find_all(["th", "td"])
    ]


def find_table_by_header(tables, target_header):

    for table in tables:

        for row in table.find_all("tr"):

            cells = get_row_values(row)

            if cells[:5] == target_header:
                return table

    return None


def find_rows_by_columns(soup, columns):
    """見出しに columns がすべてある表を探し、その列だけを順番どおりに返す。

    みんレポは表に列を足すことがある（2026-12-25 に「評価」が追加された）。
    左から何列目かではなく、見出しの名前で読むことで影響を受けないようにする。
    """
    for table in soup.find_all("table"):

        index = None
        rows = []

        for tr in table.find_all("tr"):

            cells = get_row_values(tr)

            if all(c in cells for c in columns):
                index = [cells.index(c) for c in columns]
                continue

            if index and len(cells) > max(index):
                rows.append([cells[i].strip() for i in index])

        if index:
            return rows

    return []


def clean_number(value):

    if value is None:
        return None

    value = value.strip()

    if value in ("", "-"):
        return None

    value = value.replace(",", "")
    value = value.replace("+", "")

    try:
        return int(value)

    except ValueError:
        return value


# ============================================================
# 対象店舗判定
# ============================================================

def is_target_store(soup):

    # ページ全体の本文には関連記事・リンクなど別店舗名も混在するため、
    # 本文内に店舗名があるだけでは対象店舗と判定しない。
    title = soup.title.get_text(" ", strip=True) if soup.title else ""

    if STORE_NAME in title:
        return True

    # タイトルに店舗名がないページは、記事の見出しだけを確認する。
    # 任意の本文やサイドバーに店舗名が含まれるだけのページは除外する。
    for selector in ("h1", ".entry-title", "article h2"):
        heading = soup.select_one(selector)
        if heading and STORE_NAME in heading.get_text(" ", strip=True):
            return True

    return False


# ============================================================
# レポートURL収集
# ============================================================

DATE_ONLY_PATTERN = re.compile(
    r"^(?:\d{4}/)?\d{1,2}/\d{1,2}"
    r"\([月火水木金土日]\)$"
)


def collect_report_urls(page):

    urls = {}

    page_no = 1

    while True:

        if page_no == 1:
            url = TAG_URL
        else:
            url = TAG_URL.rstrip("/") + f"/page/{page_no}/"

        print(f"タグページ {page_no} を確認中...")

        try:

            page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=30000,
            )

            time.sleep(PAGE_WAIT)

        except Exception as e:

            print(f"  タグページ取得失敗: {e}")
            break

        soup = BeautifulSoup(page.content(), "html.parser")

        found_this_page = 0
        total_this_page = 0
        excluded_store_links = 0

        for a in soup.find_all("a", href=True):

            href = a["href"].strip()

            if not re.match(
                r"^https://min-repo\.com/\d+/$",
                href,
            ):
                continue

            text = a.get_text(" ", strip=True)

            if not text:
                continue

            total_this_page += 1

            # ------------------------------------------------
            # 「10/3(土)」のように日付だけのリンクだけ採用
            #
            # 「10/3(土) アミューズイチゴ」
            # のような店舗名付きリンクは別店舗なので除外
            # ------------------------------------------------

            if not DATE_ONLY_PATTERN.match(text):

                excluded_store_links += 1
                continue

            if href not in urls:

                urls[href] = {
                    "date_text": text,
                }

                found_this_page += 1

        print(
            f"  レポート {total_this_page}件 / "
            f"対象 {found_this_page}件 / "
            f"店舗名付き除外 {excluded_store_links}件"
        )

        # 新しいURLがなくなったら終了
        if found_this_page == 0:

            print("  新規対象URLがなくなったため終了")
            break

        page_no += 1

        if page_no > 200:

            print("  ページ数上限に到達")
            break

    return urls


# ============================================================
# 日付
# ============================================================

def parse_date(text):

    text = text.strip()

    # 2026/10/3(土)
    m = re.match(
        r"(\d{4})/(\d{1,2})/(\d{1,2})",
        text,
    )

    if m:

        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
        ).date()

    # 10/3(土)
    m = re.match(
        r"(\d{1,2})/(\d{1,2})",
        text,
    )

    if m:

        month = int(m.group(1))
        day = int(m.group(2))

        today = datetime.now().date()

        year = today.year

        # 年をまたぐ場合
        candidate = datetime(
            year,
            month,
            day,
        ).date()

        # 未来の日付になった場合は前年
        if candidate > today + timedelta(days=7):
            year -= 1

        return datetime(
            year,
            month,
            day,
        ).date()

    return None


# ============================================================
# 既存JSON
# ============================================================

def load_existing_dates():

    os.makedirs(DATA_DIR, exist_ok=True)

    dates = set()

    for filename in os.listdir(DATA_DIR):

        if not filename.endswith(".json"):
            continue

        if filename == "index.json":
            continue

        if re.match(
            r"^\d{4}-\d{2}-\d{2}\.json$",
            filename,
        ):

            dates.add(
                filename[:-5]
            )

    return dates


# ============================================================
# index.json生成
# ============================================================

def save_index():

    os.makedirs(DATA_DIR, exist_ok=True)

    dates = []

    for filename in os.listdir(DATA_DIR):

        if not filename.endswith(".json"):
            continue

        if filename == "index.json":
            continue

        if not re.match(
            r"^\d{4}-\d{2}-\d{2}\.json$",
            filename,
        ):
            continue

        dates.append(filename[:-5])

    dates.sort()

    index_path = os.path.join(
        DATA_DIR,
        "index.json",
    )

    with open(
        index_path,
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            dates,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print(
        f"index.json 更新: {len(dates)}日分"
    )


# ============================================================
# 除外URL
# ============================================================

def load_excluded_urls():

    if not os.path.exists(EXCLUDED_FILE):
        return set()

    try:

        with open(
            EXCLUDED_FILE,
            "r",
            encoding="utf-8",
        ) as f:

            data = json.load(f)

        if isinstance(data, list):
            return set(data)

        if isinstance(data, dict):
            return set(data.keys())

    except Exception:
        pass

    return set()


def save_excluded_urls(urls):

    with open(
        EXCLUDED_FILE,
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            sorted(urls),
            f,
            ensure_ascii=False,
            indent=2,
        )


# ============================================================
# 全体データ
# ============================================================

def extract_overall(soup):

    text = soup.get_text(" ", strip=True)

    result = {
        "総差枚": None,
        "平均差枚": None,
        "平均G数": None,
        "勝率": None,
    }

    patterns = {
        "総差枚": r"総差枚\s*([+\-]?\d[\d,]*)",
        "平均差枚": r"平均差枚\s*([+\-]?\d[\d,]*)",
        "平均G数": r"平均G数\s*([\d,]+)",
        "勝率": r"勝率\s*(\d+\s*/\s*\d+)",
    }

    for key, pattern in patterns.items():

        m = re.search(pattern, text)

        if m:
            result[key] = clean_number(
                m.group(1)
            )

    return result


# ============================================================
# 機種別
# ============================================================

def extract_machine_data(soup):

    rows = []

    for cells in find_rows_by_columns(soup, MACHINE_HEADER):

        machine = cells[0]

        if not machine:
            continue

        if "バラエティ" in machine or "1台設置" in machine:
            continue

        rows.append({
            "機種": machine,
            "平均差枚": clean_number(cells[1]),
            "平均G数": clean_number(cells[2]),
            "勝率": cells[3],
            "出率": cells[4],
        })

    # 平均G数の降順
    rows.sort(
        key=lambda x:
        x["平均G数"]
        if isinstance(x["平均G数"], int)
        else -1,
        reverse=True,
    )

    return rows


# ============================================================
# 台番号別
# ============================================================

def extract_number_data(soup):

    rows = []

    for cells in find_rows_by_columns(soup, NUMBER_HEADER):

        # 台番は「521」のほかに「521 グラフ」のような表記もありうる
        m = re.match(r"\d+", cells[1])

        if not cells[0] or not m:
            continue

        rows.append({
            "機種": cells[0],
            "台番": int(m.group()),
            "差枚": clean_number(cells[2]),
            "G数": clean_number(cells[3]),
            "出率": cells[4],
        })

    return rows


# ============================================================
# 末尾
# ============================================================

def extract_tail_data(soup):

    tables = soup.find_all("table")

    table = find_table_by_header(
        tables,
        TAIL_HEADER,
    )

    if table is None:
        return []

    rows = []

    for tr in table.find_all("tr"):

        cells = get_row_values(tr)

        if cells[:5] == TAIL_HEADER:
            continue

        if len(cells) < 5:
            continue

        tail = cells[0].strip()

        if not tail:
            continue

        rows.append({
            "末尾": tail,
            "平均差枚": clean_number(cells[1]),
            "平均G数": clean_number(cells[2]),
            "勝率": cells[3].strip(),
            "出率": cells[4].strip(),
        })

    return rows


# ============================================================
# レポート取得
# ============================================================

def fetch_report(page, url):

    try:

        page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=60000,
        )

        time.sleep(REPORT_WAIT)

        soup = BeautifulSoup(
            page.content(),
            "html.parser",
        )

        # 店舗確認
        if not is_target_store(soup):

            print("  → 別店舗判定")
            print(
                "  title:",
                soup.title.get_text(" ", strip=True)
                if soup.title
                else "(なし)"
            )
            print(
                "  店舗名あり:",
                STORE_NAME in soup.get_text(
                    " ",
                    strip=True,
                )
            )

            return {
                "status": "other_store"
            }

        # データ抽出
        overall = extract_overall(soup)
        machine_data = extract_machine_data(soup)
        number_data = extract_number_data(soup)
        tail_data = extract_tail_data(soup)

        # データなし
        if (
            not machine_data
            and not number_data
            and not tail_data
        ):

            return {
                "status": "no_data"
            }

        return {
            "status": "success",
            "overall": overall,
            "machine_data": machine_data,
            "number_data": number_data,
            "tail_data": tail_data,
        }

    except Exception as e:

        return {
            "status": "error",
            "error": str(e),
        }


# ============================================================
# 全台一覧（島図用）
# ============================================================

def fetch_all_machines(page, url):
    """レポートの「全台一覧」から [台番, 機種, 差枚, G数, 出率] を台番順に返す。"""

    page.goto(
        url.split("?")[0] + "?kishu=all",
        wait_until="domcontentloaded",
        timeout=60000,
    )

    time.sleep(REPORT_WAIT)

    soup = BeautifulSoup(page.content(), "html.parser")

    # 続けて開くと空のページが返ることがある（2026-12-27 に確認）
    if soup.title is None:
        raise ValueError("空のページが返りました（アクセス制限の可能性）")

    if not is_target_store(soup):
        raise ValueError("別店舗のページです")

    found = {
        row["台番"]: [
            row["台番"],
            row["機種"],
            row["差枚"],
            row["G数"],
            row["出率"],
        ]
        for row in extract_number_data(soup)
    }

    # 1台設置の表だけを拾ったときなど、少なすぎる結果は使わない
    if len(found) < ALL_MIN_COUNT:
        title = soup.title.get_text(" ", strip=True) if soup.title else "なし"
        raise ValueError(f"台数が少なすぎます（{len(found)}台 / ページ名: {title}）")

    return [found[n] for n in sorted(found)]


def fetch_bonus_counts(page, url, machine):
    """機種別ページから {台番: [BB, RB, G数, ART]} を返す。"""

    page.goto(
        url.split("?")[0] + "?kishu=" + quote_plus(machine),
        wait_until="domcontentloaded",
        timeout=60000,
    )

    time.sleep(REPORT_WAIT)

    soup = BeautifulSoup(page.content(), "html.parser")

    if soup.title is None:
        raise ValueError("空のページが返りました（アクセス制限の可能性）")

    if not is_target_store(soup):
        raise ValueError("別店舗のページです")

    found = {}

    for cells in find_rows_by_columns(soup, ["台番", "BB", "RB", "G数", "ART"]):

        m = re.match(r"\d+", cells[0])
        values = [clean_number(c) for c in cells[1:]]

        if m and all(isinstance(v, int) for v in values):
            found[int(m.group())] = values

    return found


def fill_bonus_counts(page):
    """全台一覧がある日について、BB・RB の回数を新しい日から順に補う。"""

    opened = 0

    print()
    print(f"BB・RB回数の取得（今回は最大{MAX_BONUS_PAGES}ページ）")

    for name in sorted(os.listdir(DATA_DIR), reverse=True):

        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", name):
            continue

        if name[:-5] < ALL_START_DATE:
            break

        path = os.path.join(DATA_DIR, name)

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        bonus = data.get("bonus_data") or {}
        check = data.get("check_data") or {}
        skipped = data.get("bonus_skipped") or []
        machines = {}

        for number, machine, *_ in data.get("all_data") or []:
            if any(k in machine for k in BONUS_MACHINES) or (
                name[:-5] >= CHECK_START_DATE
                and any(k in machine for k in CHECK_MACHINES)
                and not any(k in machine for k in CHECK_EXCLUDE)
            ):
                machines.setdefault(machine, []).append(number)

        for machine, numbers in machines.items():

            if machine in skipped or any(
                str(n) in bonus or str(n) in check for n in numbers
            ):
                continue

            if opened >= MAX_BONUS_PAGES:
                print("  残りは次回の実行で補います")
                return False

            opened += 1

            try:
                found = fetch_bonus_counts(page, data["url"], machine)
            except Exception as e:
                # 続けて開かず、残りは次回の実行に回す
                print(f"  {name[:-5]} {machine} 取得失敗: {e}")
                return False

            hit = {str(n): found[n] for n in numbers if n in found}

            if hit and any(k in machine for k in BONUS_MACHINES):
                # 設定推測に使う機種は [BB, RB, G数]
                bonus.update({n: v[:3] for n, v in hit.items()})
                data["bonus_data"] = bonus
            elif hit:
                # 照合用は [BB, RB, G数, ART]
                check.update(hit)
                data["check_data"] = check
            else:
                # 表がない機種を毎回開き直さないよう覚えておく
                skipped.append(machine)
                data["bonus_skipped"] = skipped

            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

            print(f"  {name[:-5]} {machine} {len(hit)}/{len(numbers)}台")

    return True


def fill_missing_details(page, limit=MAX_FILL_DAYS):
    """島図の改装日以降で、全台一覧や機種別データが欠けている日を新しい順に補う。"""

    targets = []

    for name in sorted(os.listdir(DATA_DIR), reverse=True):

        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", name):
            continue

        if name[:-5] < ALL_START_DATE:
            break

        path = os.path.join(DATA_DIR, name)

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        if data.get("url") and not (
            data.get("all_data") and data.get("machine_data")
        ):
            targets.append((path, data))

    print()
    print(f"全台一覧などを補う日: {len(targets)}日（今回は最大{limit}日）")

    failures = 0

    for path, data in targets[:limit]:

        label = data["date"]
        changed = failed = False

        if not data.get("machine_data"):
            result = fetch_report(page, data["url"])
            if result.get("machine_data"):
                data["machine_data"] = result["machine_data"]
                changed = True

        if not data.get("all_data"):
            try:
                data["all_data"] = fetch_all_machines(page, data["url"])
                changed = True
            except Exception as e:
                print(f"  {label} 全台一覧の取得失敗: {e}")
                failed = True

        if changed:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

        print(
            f"  {label} 機種 {len(data.get('machine_data') or [])}件 / "
            f"全台 {len(data.get('all_data') or [])}台"
        )

        # 1日だけの失敗は飛ばし、2回失敗したら制限とみなして次回に回す
        failures += failed

        if failures >= 2:
            print("  残りは次回の実行で補います")
            return False

    return failures == 0


# ============================================================
# メイン
# ============================================================

def main():

    os.makedirs(DATA_DIR, exist_ok=True)

    print("=" * 50)
    print("みんレポ収集開始")
    print("=" * 50)

    existing_dates = load_existing_dates()
    excluded_urls = load_excluded_urls()

    with sync_playwright() as p:

        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )

        page = browser.new_page(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36",
            viewport={"width": 1920, "height": 1080},
            locale="ja-JP",
        )

        # ----------------------------------------------------
        # URL収集
        # ----------------------------------------------------

        report_urls = collect_report_urls(page)

        print()
        print("=" * 50)
        print("URL収集完了")
        print("=" * 50)

        print(
            f"対象レポート : {len(report_urls)}"
        )

        print(
            f"既存データ   : {len(existing_dates)}"
        )

        # ----------------------------------------------------
        # 新規候補
        # ----------------------------------------------------

        candidates = []

        for url, info in report_urls.items():

            if url in excluded_urls:
                continue

            report_date = parse_date(
                info["date_text"]
            )

            if report_date is None:
                continue

            date_str = report_date.isoformat()

            if date_str in existing_dates:
                continue

            candidates.append({
                "url": url,
                "date": report_date,
            })

        # 日付順
        candidates.sort(key=lambda x: x["date"])

        if MAX_NEW_DAYS > 0:
            candidates = candidates[-MAX_NEW_DAYS:]

        # 修復対象は既存データがあっても指定URLから再取得する
        for forced_date, forced_url in FORCE_REPORTS.items():
            forced_day = datetime.strptime(forced_date, "%Y-%m-%d").date()
            candidates = [x for x in candidates if x["date"].isoformat() != forced_date]
            candidates.append({"url": forced_url, "date": forced_day})

        candidates.sort(key=lambda x: x["date"])

        print(
            f"新規取得候補 : {len(candidates)}"
        )

        print()

        # ----------------------------------------------------
        # 統計
        # ----------------------------------------------------

        success = 0
        skipped = len(report_urls) - len(candidates)
        other_store = 0
        errors = 0
        no_data = 0

        retry_candidates = []

        # ----------------------------------------------------
        # 取得
        # ----------------------------------------------------

        try:

            for i, item in enumerate(
                candidates,
                1,
            ):

                url = item["url"]
                report_date = item["date"]
                date_str = report_date.isoformat()

                print(
                    f"[{i}/{len(candidates)}] "
                    f"{date_str} "
                    f"{url}"
                )

                result = fetch_report(
                    page,
                    url,
                )

                status = result["status"]

                # --------------------------------------------
                # 成功
                # --------------------------------------------

                if status == "success":

                    data = {
                        "date": date_str,
                        "store": STORE_NAME,
                        "url": url,
                        "overall": result["overall"],
                        "machine_data": result["machine_data"],
                        "number_data": result["number_data"],
                        "tail_data": result["tail_data"],
                    }

                    filepath = os.path.join(
                        DATA_DIR,
                        f"{date_str}.json",
                    )

                    with open(
                        filepath,
                        "w",
                        encoding="utf-8",
                    ) as f:

                        json.dump(
                            data,
                            f,
                            ensure_ascii=False,
                            indent=2,
                        )

                    success += 1
                    existing_dates.add(date_str)

                    print(
                        f"  → 成功 "
                        f"(機種 {len(result['machine_data'])}件 / "
                        f"台番号 {len(result['number_data'])}件 / "
                        f"末尾 {len(result['tail_data'])}件)"
                    )

                # --------------------------------------------
                # 別店舗
                # --------------------------------------------

                elif status == "other_store":

                    other_store += 1
                    excluded_urls.add(url)

                    print(
                        "  → 別店舗"
                    )

                # --------------------------------------------
                # データなし
                # --------------------------------------------

                elif status == "no_data":

                    no_data += 1

                    retry_candidates.append({
                        "date": date_str,
                        "url": url,
                    })

                    print(
                        "  → データなし"
                    )

                # --------------------------------------------
                # 取得失敗
                # --------------------------------------------

                else:

                    errors += 1

                    retry_candidates.append({
                        "date": date_str,
                        "url": url,
                    })

                    print(
                        f"  → 取得失敗: "
                        f"{result.get('error', '')}"
                    )

            # 最新日の全台一覧 → BB・RB回数 → 過去日の補完、の順に取る。
            # 開くページ数を抑えるため、過去日の補完は BB・RB を取り終えた回だけ行う
            fill_missing_details(page, limit=1)

            if fill_bonus_counts(page):
                fill_missing_details(page)

        except KeyboardInterrupt:

            print()
            print(
                "Ctrl+C が押されたため中断しました。"
            )

        finally:

            save_excluded_urls(
                excluded_urls
            )

            browser.close()

    # ========================================================
    # index.json更新
    # ========================================================

    save_index()

    # ========================================================
    # 結果
    # ========================================================

    print()
    print("=" * 50)
    print("取得結果")
    print("=" * 50)

    print(
        f"対象レポート : {len(report_urls)}"
    )

    print(
        f"成功         : {success}"
    )

    print(
        f"既存スキップ : {skipped}"
    )

    print(
        f"別店舗       : {other_store}"
    )

    print(
        f"取得失敗     : {errors}"
    )

    print(
        f"データなし   : {no_data}"
    )

    # ========================================================
    # 再取得候補
    # ========================================================

    if retry_candidates:

        print()
        print("=" * 50)
        print("再取得候補")
        print("=" * 50)

        for item in retry_candidates:

            print(
                f"{item['date']} | "
                f"{item['url']}"
            )

    print()
    print("処理終了")


if __name__ == "__main__":
    main()
