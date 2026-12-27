"""傾向タブ用に、みんレポの日別データを1つの軽いファイル（site/trend_index.json）にまとめる。

みんレポは、店全体や末尾の「平均差枚」がマイナスのとき値を載せない。そのまま平均すると
プラスの日だけの平均になるため、店全体は機種別の値から計算し、末尾はプラス台の割合を使う。
"""
import json
import os
import re
import unicodedata

SOURCE_DIR = os.path.join("site", "minrepo_data")
OUTPUT = os.path.join("site", "trend_index.json")
START_DATE = "2023-11-01"
CURRENT_DAYS = 14  # この日数以内にデータがある機種を「今ある機種」とする


def number(value):
    try:
        return float(str(value).replace(",", "").replace("+", ""))
    except ValueError:
        return None


def pick(row, *keys):
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def wins_total(row):
    value = pick(row, "win_rate", "勝率")
    if isinstance(value, dict):
        return value.get("wins"), value.get("total")
    found = re.findall(r"\d+", str(value or ""))
    return (int(found[0]), int(found[1])) if len(found) == 2 else (None, None)


def read_day(data):
    """保存時期によって項目名が違うので、同じ形にそろえる。"""
    machines = []
    for row in pick(data, "machine_data", "machines", "機種別") or []:
        name = unicodedata.normalize("NFKC", str(pick(row, "machine", "機種") or "")).strip()
        diff = number(pick(row, "average_diff", "平均差枚"))
        games = number(pick(row, "average_games", "平均G数")) or 0
        wins, total = wins_total(row)
        if name and diff is not None and total:
            machines.append((name, round(diff), round(games), wins, total))
    tails = {}
    for row in pick(data, "tail_data", "tails", "末尾別") or []:
        key = str(pick(row, "tail", "末尾") or "")
        key = "z" if key.startswith("ゾロ目") else key
        wins, total = wins_total(row)
        if re.fullmatch(r"\d|z", key) and total:
            tails[key] = [wins, total]
    return machines, tails


def main():
    days = {}
    for name in sorted(os.listdir(SOURCE_DIR)):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", name) or name[:-5] < START_DATE:
            continue
        with open(os.path.join(SOURCE_DIR, name), encoding="utf-8") as f:
            machines, tails = read_day(json.load(f))
        if sum(m[4] for m in machines) >= 100:
            days[name[:-5]] = (machines, tails)

    current = {m[0] for d in sorted(days)[-CURRENT_DAYS:] for m in days[d][0]}
    names = sorted(current)
    index = {n: i for i, n in enumerate(names)}

    def name_id(name):
        if name not in index:
            index[name] = len(names)
            names.append(name)
        return index[name]

    out = {}
    for date, (machines, tails) in days.items():
        units = sum(m[4] for m in machines)
        best = sorted((m for m in machines if m[4] >= 3), key=lambda m: -m[1])[:3]
        out[date] = {
            "s": [
                round(sum(m[1] * m[4] for m in machines) / units),
                round(sum(m[2] * m[4] for m in machines) / units),
                sum(m[3] for m in machines),
                units,
            ],
            "m": [[index[m[0]], *m[1:]] for m in machines if m[0] in current],
            "t": tails,
            "b": [[name_id(m[0]), m[1], m[3], m[4]] for m in best],
        }

    with open(OUTPUT, "w", encoding="utf-8") as f:
        json.dump({"names": names, "current": len(current), "days": out}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"傾向データ: {len(out)}日分 / 今ある機種 {len(current)}")


if __name__ == "__main__":
    main()
